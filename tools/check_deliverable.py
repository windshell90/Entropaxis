#!/usr/bin/env python3
"""交付物质量与 dislop 门禁检查。

覆盖两层确定性检查：
1. 原生结构与占位符检查：Office (.docx/.pptx/.xlsx) 压缩包与 XML、PDF 结构与 FlateDecode 流、
   以及 `{{` / `待回填` 占位符残留。
2. 离线 dislop 门禁（--no-llm）：覆盖 Markdown/文本、网页原型 (.html/.css/.jsx/.tsx/.svg)、
   Office (.docx/.pptx)、PDF 与 PNG。启用 --fix 时对支持的文本格式先备份后执行
   `dislop fix --auto --no-llm`，改动后强制过 `dislop verify` 事实核验（失败自动回滚原文），
   再以 `--fail-on` 检查残留 Defect。

宿主机缺失 dislop / npx / uvx 时软降级回原生检查并留痕，不阻断交付。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path
from typing import Callable

OFFICE = {
    ".docx": "word/document.xml",
    ".pptx": "ppt/presentation.xml",
    ".xlsx": "xl/workbook.xml",
}
PDF_SUFFIX = ".pdf"
DISLOP_FIX_SUFFIXES = frozenset({
    ".md", ".mdx", ".txt", ".html", ".htm", ".css", ".jsx", ".tsx", ".svg",
})
DISLOP_CHECK_ONLY_SUFFIXES = frozenset({".docx", ".pptx", ".pdf", ".png"})
DISLOP_SUFFIXES = DISLOP_FIX_SUFFIXES | DISLOP_CHECK_ONLY_SUFFIXES
SUPPORTED_SUFFIXES = frozenset(OFFICE) | {PDF_SUFFIX} | DISLOP_SUFFIXES

MAX_XML_BYTES = 32 * 1024 * 1024
MAX_STREAM_BYTES = 8 * 1024 * 1024
PLACEHOLDERS = ("{{", "待回填")
DEFAULT_DISLOP_TIMEOUT_S = 45
MAX_ITEMS_REPORTED = 20

INSTALL_HINT = "安装 Node.js (>=20) 或执行 npm i -g dislop（或安装 uv 以使用 uvx dislop）"


class ToolError(Exception):
    """调用方式错误，不是单个文件的检查结论。"""


def _issue(reason: str, fix: str) -> str:
    return f"{reason}。👉 {fix}"


def _xml_text(raw: bytes) -> str:
    root = ET.fromstring(raw)
    return "".join(root.itertext())


def _placeholders(text: str) -> list[str]:
    return [token for token in PLACEHOLDERS if token in text]


def _check_office(path: Path, suffix: str) -> list[str]:
    required = OFFICE[suffix]
    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        return [_issue("不是有效的 Office 压缩包", "重新导出该文件，不要把损坏的半成品交付")]
    issues = []
    try:
        names = set(archive.namelist())
        if "[Content_Types].xml" not in names:
            issues.append(_issue("缺少 [Content_Types].xml", "用正源重新导出，不要手改压缩包"))
        if required not in names:
            issues.append(_issue(f"缺少正文部件 {required}", "确认导出的是该格式的完整文件，而不是空壳或改了后缀"))
        for name in sorted(names):
            if not name.endswith(".xml"):
                continue
            info = archive.getinfo(name)
            if info.file_size > MAX_XML_BYTES:
                issues.append(_issue(f"{name} 超过 {MAX_XML_BYTES // (1024 * 1024)}MB", "拆分或压缩后再检查占位符"))
                continue
            raw = archive.read(name)
            try:
                text = _xml_text(raw)
            except ET.ParseError as exc:
                issues.append(_issue(f"{name} 不是合法 XML（{exc}）", "重新导出，不要保留未闭合的部件"))
                continue
            found = _placeholders(text)
            if found:
                issues.append(_issue(f"{name} 残留占位符 {'、'.join(found)}", "替换为正式内容后再交付"))
    finally:
        archive.close()
    return issues


def _pdf_streams(data: bytes) -> list[bytes]:
    """取出 FlateDecode 流并解压。解压失败视为损坏。"""
    texts = []
    cursor = 0
    while True:
        start = data.find(b"stream", cursor)
        if start < 0:
            break
        dict_start = data.rfind(b"<<", max(0, start - 4096), start)
        header = data[dict_start:start] if dict_start >= 0 else b""
        payload_at = start + len(b"stream")
        if payload_at < len(data) and data[payload_at:payload_at + 1] in (b"\n", b"\r"):
            payload_at += 2 if data[payload_at:payload_at + 2] == b"\r\n" else 1
        end = data.find(b"endstream", payload_at)
        if end < 0:
            raise ValueError("PDF 流没有 endstream")
        blob = data[payload_at:end].rstrip(b"\r\n")
        cursor = end + len(b"endstream")
        if b"FlateDecode" not in header:
            texts.append(blob)
            continue
        if len(blob) > MAX_STREAM_BYTES:
            raise ValueError("PDF 流超过检查上限")
        try:
            texts.append(zlib.decompress(blob))
        except zlib.error as exc:
            raise ValueError(f"PDF 流无法解压（{exc}）") from exc
    return texts


def _check_pdf(path: Path) -> list[str]:
    data = path.read_bytes()
    if not data.startswith(b"%PDF-"):
        return [_issue("文件头不是 %PDF-", "重新导出 PDF，不要改后缀冒充")]
    if b"%%EOF" not in data[-2048:] and b"%%EOF" not in data:
        return [_issue("缺少 %%EOF，文件可能被截断", "重新导出完整 PDF")]
    if b"startxref" not in data:
        return [_issue("缺少 startxref", "重新导出完整 PDF")]
    try:
        chunks = _pdf_streams(data)
    except ValueError as exc:
        return [_issue(str(exc), "重新导出 PDF，不要交付写到一半的文件")]
    text = data.decode("latin-1", errors="ignore")
    for chunk in chunks:
        text += "\n" + chunk.decode("utf-8", errors="ignore")
    found = _placeholders(text)
    if found:
        return [_issue(f"残留占位符 {'、'.join(found)}", "替换为正式内容后再交付")]
    return []


def resolve_dislop_cmd(
    *,
    platform: str | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> list[str] | None:
    """三平台解析本地离线 dislop 命令：优先 dislop，其次 npx --yes dislop，最后 uvx dislop。"""
    plat = platform or sys.platform
    candidates: list[tuple[tuple[str, ...], list[str]]]
    if plat == "win32":
        candidates = [
            (("dislop.cmd", "dislop.exe", "dislop"), []),
            (("npx.cmd", "npx.exe", "npx"), ["--yes", "dislop"]),
            (("uvx.exe", "uvx.cmd", "uvx"), ["dislop"]),
        ]
    else:
        candidates = [
            (("dislop",), []),
            (("npx",), ["--yes", "dislop"]),
            (("uvx",), ["dislop"]),
        ]
    for names, extra_args in candidates:
        for name in names:
            found = which_fn(name)
            if found:
                return [found, *extra_args]
    return None


def _run_subprocess(
    argv: list[str],
    *,
    timeout_s: int = DEFAULT_DISLOP_TIMEOUT_S,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        check=False,
    )


def _format_dislop_item(item: dict) -> str:
    line = item.get("line")
    loc = f"L{line} " if isinstance(line, int) and line > 0 else ""
    rule_id = item.get("ruleId") or "dislop"
    reason = str(item.get("reason") or "检测到交付缺陷").strip()
    quote = str(item.get("originalQuote") or "").strip().replace("\n", " ")
    if len(quote) > 80:
        quote = quote[:77] + "..."
    prompt = str(item.get("rewritePrompt") or "").strip() or "修正该客观交付缺陷后重新检查"
    quote_part = f"（原文: {quote!r}）" if quote else ""
    return _issue(f"[dislop {loc}{rule_id}] {reason}{quote_part}", prompt)


def _atomic_restore(src: Path, dst: Path) -> None:
    """用备份文件原子恢复目标文件。"""
    tmp_restore = dst.parent / f".{dst.name}.dislop-restore.tmp"
    try:
        shutil.copyfile(src, tmp_restore)
        os.replace(tmp_restore, dst)
    finally:
        if tmp_restore.exists():
            tmp_restore.unlink(missing_ok=True)


def run_dislop_for_file(
    path: Path,
    *,
    fix: bool = False,
    fail_on: str = "error",
    cmd: list[str] | None = None,
    timeout_s: int = DEFAULT_DISLOP_TIMEOUT_S,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _run_subprocess,
) -> dict:
    """对单个受支持文件执行离线 dislop（可选 safe 自动清理 + verify 回滚保护 + check）。"""
    result = {
        "errors": [],
        "warnings": [],
        "fixed": False,
        "verified": None,
        "degraded": None,
    }
    suffix = path.suffix.lower()
    if suffix not in DISLOP_SUFFIXES:
        return result

    resolved_cmd = cmd if cmd is not None else resolve_dislop_cmd()
    if not resolved_cmd:
        result["degraded"] = f"dislop 未安装（缺少 dislop/npx/uvx），已软降级为原生检查。👉 {INSTALL_HINT}"
        return result

    if fix and suffix in DISLOP_FIX_SUFFIXES:
        with tempfile.TemporaryDirectory(prefix="entropaxis-dislop-") as td:
            backup = Path(td) / f"before{suffix}"
            before_bytes = path.read_bytes()
            backup.write_bytes(before_bytes)
            try:
                runner(
                    [*resolved_cmd, "fix", str(path), "--auto", "--no-llm", "--no-ignore"],
                    timeout_s=timeout_s,
                )
            except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
                _atomic_restore(backup, path)
                result["degraded"] = f"dislop fix 执行异常（{exc}），已软降级为原生检查"
                return result

            after_bytes = path.read_bytes()
            if after_bytes != before_bytes:
                try:
                    vproc = runner(
                        [*resolved_cmd, "verify", str(backup), str(path), "--json"],
                        timeout_s=timeout_s,
                    )
                    vdata = json.loads(vproc.stdout or "{}")
                    v_ok = vproc.returncode == 0 and bool(vdata.get("ok"))
                except (FileNotFoundError, subprocess.TimeoutExpired, OSError, json.JSONDecodeError):
                    v_ok = False
                if not v_ok:
                    _atomic_restore(backup, path)
                    result["verified"] = False
                    result["warnings"].append(
                        "dislop 自动清理未通过事实核验（verify），已自动回滚原文，请人工复核"
                    )
                else:
                    result["fixed"] = True
                    result["verified"] = True

    try:
        cproc = runner(
            [
                *resolved_cmd, "check", str(path),
                "--no-llm", "--no-ignore",
                "--fail-on", fail_on,
                "--format", "json",
            ],
            timeout_s=timeout_s,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        result["degraded"] = f"dislop check 执行异常（{exc}），已软降级为原生检查"
        return result

    if cproc.returncode == 2:
        detail = (cproc.stderr or cproc.stdout or "").strip().splitlines()
        msg = detail[-1] if detail else "CLI 返回退出码 2"
        result["degraded"] = f"dislop check 运行失败（{msg}），已软降级为原生检查"
        return result

    try:
        report = json.loads(cproc.stdout or "{}")
    except json.JSONDecodeError as exc:
        result["degraded"] = f"dislop check 输出非合法 JSON（{exc}），已软降级为原生检查"
        return result

    items = report.get("items") or []
    for item in items:
        if item.get("kind") != "defect":
            continue
        severity = item.get("severity")
        formatted = _format_dislop_item(item)
        if severity == "error":
            if fail_on in ("error", "warning"):
                result["errors"].append(formatted)
            else:
                result["warnings"].append(formatted)
        elif severity == "warning":
            if fail_on == "warning":
                result["errors"].append(formatted)
            else:
                result["warnings"].append(formatted)

    if len(result["errors"]) > MAX_ITEMS_REPORTED:
        omitted = len(result["errors"]) - MAX_ITEMS_REPORTED
        result["errors"] = result["errors"][:MAX_ITEMS_REPORTED] + [
            f"... 其余 {omitted} 条 Defect: error 已截断，请运行 dislop check 查看完整列表"
        ]
    if len(result["warnings"]) > MAX_ITEMS_REPORTED:
        omitted = len(result["warnings"]) - MAX_ITEMS_REPORTED
        result["warnings"] = result["warnings"][:MAX_ITEMS_REPORTED] + [
            f"... 其余 {omitted} 条 warning 已截断"
        ]
    return result


def inspect_file(
    path: Path,
    *,
    fix: bool = False,
    dislop: bool = True,
    fail_on: str = "error",
    dislop_cmd: list[str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _run_subprocess,
) -> dict:
    """检查单个交付物，返回结构化结论（原生结构检查 + 离线 dislop 门禁）。"""
    entry = {
        "path": str(path),
        "ok": True,
        "issues": [],
        "warnings": [],
        "fixed": False,
        "verified": None,
        "degraded": None,
    }
    if not path.is_file():
        entry["issues"] = [_issue(f"文件不存在: {path}", "传入已落盘的交付物路径")]
        entry["ok"] = False
        return entry

    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        entry["issues"] = [
            _issue(
                f"不支持的后缀 {suffix or '(无)'}",
                "传入受支持的交付物格式（.docx/.pptx/.xlsx/.pdf/.md/.txt/.html/.css/.jsx/.tsx/.svg/.png）",
            )
        ]
        entry["ok"] = False
        return entry

    native_issues: list[str] = []
    if suffix in OFFICE:
        native_issues = _check_office(path, suffix)
    elif suffix == PDF_SUFFIX:
        native_issues = _check_pdf(path)
    entry["issues"].extend(native_issues)

    # 原生压缩包/PDF 已损坏时跳过 dislop，避免重复报解析错误
    if dislop and suffix in DISLOP_SUFFIXES and not native_issues:
        dres = run_dislop_for_file(
            path,
            fix=fix,
            fail_on=fail_on,
            cmd=dislop_cmd,
            runner=runner,
        )
        entry["issues"].extend(dres["errors"])
        entry["warnings"].extend(dres["warnings"])
        entry["fixed"] = dres["fixed"]
        entry["verified"] = dres["verified"]
        entry["degraded"] = dres["degraded"]

    entry["ok"] = not entry["issues"]
    return entry


def check_file(
    path: Path,
    *,
    fix: bool = False,
    dislop: bool = True,
    fail_on: str = "error",
) -> list[str]:
    """返回单个文件的阻断问题列表（空列表表示通过）。"""
    return inspect_file(path, fix=fix, dislop=dislop, fail_on=fail_on)["issues"]


def check_paths(
    paths: list[Path],
    *,
    fix: bool = False,
    dislop: bool = True,
    fail_on: str = "error",
) -> dict:
    cmd = resolve_dislop_cmd() if dislop else None
    files = [
        inspect_file(path, fix=fix, dislop=dislop, fail_on=fail_on, dislop_cmd=cmd)
        for path in paths
    ]
    return {"ok": all(item["ok"] for item in files), "files": files}


def _render(result: dict) -> str:
    lines: list[str] = []
    fixed_count = sum(1 for item in result["files"] if item.get("fixed"))
    degraded_seen: set[str] = set()

    for item in result["files"]:
        for issue in item["issues"]:
            lines.append(f"❌ {item['path']}: {issue}")
        for warn in item.get("warnings") or []:
            lines.append(f"⚠️ {item['path']}: {warn}")
        deg = item.get("degraded")
        if deg and deg not in degraded_seen:
            degraded_seen.add(deg)
            lines.append(f"⚠️ {deg}")

    if result["ok"]:
        header = (
            f"ok (dislop 已自动清理 {fixed_count} 个文件并通过事实核验)"
            if fixed_count
            else "ok"
        )
        return "\n".join([header, *lines]) if lines else header
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="检查交付物可解析性、占位符残留并执行离线 dislop 门禁"
    )
    parser.add_argument("paths", nargs="+", type=Path, help="一个或多个交付物文件路径")
    parser.add_argument(
        "--fix",
        action="store_true",
        help="先对支持的文本/网页交付物执行 dislop fix --auto --no-llm 并经 verify 核验（失败自动回滚）",
    )
    parser.add_argument(
        "--no-dislop",
        action="store_true",
        help="跳过离线 dislop 门禁，仅执行原生 Office/PDF 检查",
    )
    parser.add_argument(
        "--fail-on",
        choices=("error", "warning", "none"),
        default="error",
        help="dislop Defect 阻断阈值（默认 error；Suggestion 永不阻断）",
    )
    args = parser.parse_args(argv)
    result = check_paths(
        args.paths,
        fix=args.fix,
        dislop=not args.no_dislop,
        fail_on=args.fail_on,
    )
    print(_render(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
