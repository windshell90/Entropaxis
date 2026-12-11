import io
import json
import subprocess
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tools.check_deliverable import (
    check_file,
    inspect_file,
    main,
    resolve_dislop_cmd,
    run_dislop_for_file,
)


def _office(path: Path, suffix: str, body: str, *, omit_body: bool = False, bad_xml: bool = False) -> None:
    required = {
        ".docx": "word/document.xml",
        ".pptx": "ppt/presentation.xml",
        ".xlsx": "xl/workbook.xml",
    }[suffix]
    xml = "<root>" if bad_xml else f"<root>{body}</root>"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types></Types>")
        if not omit_body:
            archive.writestr(required, xml)


def _pdf(path: Path, extra: bytes = b"", *, eof: bool = True, startxref: bool = True) -> None:
    tail = b""
    if startxref:
        tail += b"startxref\n0\n"
    if eof:
        tail += b"%%EOF\n"
    path.write_bytes(b"%PDF-1.4\n" + extra + tail)


def _cp(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["dislop"], returncode=rc, stdout=stdout, stderr=stderr)


class CheckDeliverableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_valid_office_and_pdf_pass(self):
        docx = self.root / "a.docx"
        pdf = self.root / "a.pdf"
        _office(docx, ".docx", "正式内容")
        _pdf(pdf)
        self.assertEqual(check_file(docx, dislop=False), [])
        self.assertEqual(check_file(pdf, dislop=False), [])

    def test_broken_zip_missing_part_and_bad_xml(self):
        broken = self.root / "bad.docx"
        broken.write_bytes(b"not a zip")
        self.assertIn("不是有效的 Office 压缩包", check_file(broken, dislop=False)[0])
        empty = self.root / "empty.pptx"
        _office(empty, ".pptx", "", omit_body=True)
        self.assertTrue(any("缺少正文部件" in item for item in check_file(empty, dislop=False)))
        bad = self.root / "bad.xlsx"
        _office(bad, ".xlsx", "", bad_xml=True)
        self.assertTrue(any("不是合法 XML" in item for item in check_file(bad, dislop=False)))

    def test_placeholders_in_office_and_compressed_pdf(self):
        docx = self.root / "ph.docx"
        _office(docx, ".docx", "这里待回填，还有{{主题}}")
        issues = check_file(docx, dislop=False)
        self.assertEqual(len(issues), 1)
        self.assertIn("待回填", issues[0])

    def test_exit_code(self):
        bad = self.root / "bad.docx"
        bad.write_bytes(b"nope")
        self.assertEqual(main([str(bad), "--no-dislop"]), 1)

    def test_truncated_pdf_and_unsupported_suffix(self):
        pdf = self.root / "cut.pdf"
        _pdf(pdf, eof=False)
        self.assertIn("%%EOF", check_file(pdf, dislop=False)[0])
        other = self.root / "archive.bin"
        other.write_text("x", encoding="utf-8")
        self.assertIn("不支持的后缀", check_file(other, dislop=False)[0])
        missing = self.root / "gone.docx"
        self.assertIn("文件不存在", check_file(missing, dislop=False)[0])


class DislopPlatformAndGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_resolve_dislop_cmd_three_platforms(self):
        # macOS: prefer dislop, fallback npx, fallback uvx
        self.assertEqual(
            resolve_dislop_cmd(platform="darwin", which_fn=lambda n: "/usr/local/bin/dislop" if n == "dislop" else None),
            ["/usr/local/bin/dislop"],
        )
        self.assertEqual(
            resolve_dislop_cmd(platform="darwin", which_fn=lambda n: "/opt/homebrew/bin/npx" if n == "npx" else None),
            ["/opt/homebrew/bin/npx", "--yes", "dislop"],
        )
        # Linux: fallback uvx
        self.assertEqual(
            resolve_dislop_cmd(platform="linux", which_fn=lambda n: "/usr/bin/uvx" if n == "uvx" else None),
            ["/usr/bin/uvx", "dislop"],
        )
        # Windows: recognize .cmd / .exe shims
        self.assertEqual(
            resolve_dislop_cmd(platform="win32", which_fn=lambda n: r"C:\tools\dislop.cmd" if n == "dislop.cmd" else None),
            [r"C:\tools\dislop.cmd"],
        )
        self.assertEqual(
            resolve_dislop_cmd(platform="win32", which_fn=lambda n: r"C:\nodejs\npx.cmd" if n == "npx.cmd" else None),
            [r"C:\nodejs\npx.cmd", "--yes", "dislop"],
        )
        self.assertEqual(
            resolve_dislop_cmd(platform="win32", which_fn=lambda n: r"C:\uv\uvx.exe" if n == "uvx.exe" else None),
            [r"C:\uv\uvx.exe", "dislop"],
        )
        # Missing everywhere -> None (soft degrade)
        self.assertIsNone(resolve_dislop_cmd(platform="linux", which_fn=lambda _: None))

    def test_soft_degrade_when_dislop_missing(self):
        md = self.root / "note.md"
        md.write_text("# 标题\n\n正文。\n", encoding="utf-8")
        with mock.patch("tools.check_deliverable.resolve_dislop_cmd", return_value=None):
            res = inspect_file(md, fix=True)
        self.assertTrue(res["ok"])
        self.assertIsNotNone(res["degraded"])
        self.assertIn("软降级", res["degraded"])

    def test_fix_auto_and_verify_pass(self):
        md = self.root / "draft.md"
        md.write_text("Certainly!\n\n# 标题\n\n延迟从 142ms 降至 18ms。\n", encoding="utf-8")

        def fake_runner(argv, *, timeout_s=45):
            sub = argv[1]
            if sub == "fix":
                md.write_text("# 标题\n\n延迟从 142ms 降至 18ms。\n", encoding="utf-8")
                return _cp(0)
            if sub == "verify":
                return _cp(0, json.dumps({"ok": True, "droppedFacts": []}))
            if sub == "check":
                return _cp(0, json.dumps({"items": []}))
            raise AssertionError(f"unexpected argv: {argv}")

        res = inspect_file(md, fix=True, dislop_cmd=["dislop"], runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertTrue(res["fixed"])
        self.assertTrue(res["verified"])
        self.assertEqual(md.read_text(encoding="utf-8"), "# 标题\n\n延迟从 142ms 降至 18ms。\n")

    def test_fix_rollback_when_verify_fails(self):
        md = self.root / "facts.md"
        original = "Certainly!\n\n# 标题\n\n延迟从 142ms 降至 18ms。\n"
        md.write_text(original, encoding="utf-8")

        def fake_runner(argv, *, timeout_s=45):
            sub = argv[1]
            if sub == "fix":
                # 模拟错误删掉了关键数字
                md.write_text("# 标题\n\n延迟显著下降。\n", encoding="utf-8")
                return _cp(0)
            if sub == "verify":
                return _cp(1, json.dumps({"ok": False, "droppedFacts": ["142ms", "18ms"]}))
            if sub == "check":
                return _cp(0, json.dumps({"items": []}))
            raise AssertionError(f"unexpected argv: {argv}")

        res = inspect_file(md, fix=True, dislop_cmd=["dislop"], runner=fake_runner)
        self.assertEqual(md.read_text(encoding="utf-8"), original, "verify 失败必须回滚原文")
        self.assertFalse(res["fixed"])
        self.assertFalse(res["verified"])
        self.assertTrue(any("已自动回滚原文" in w for w in res["warnings"]))

    def test_defect_error_blocks_warning_and_suggestion_do_not(self):
        html = self.root / "demo.html"
        html.write_text('<a href="#">link</a>', encoding="utf-8")
        report = {
            "items": [
                {
                    "kind": "defect",
                    "severity": "error",
                    "line": 1,
                    "ruleId": "common/core/artifact-qa/unfilled-placeholder",
                    "originalQuote": "[TODO]",
                    "reason": "Unfilled token",
                    "rewritePrompt": "Replace [TODO]",
                },
                {
                    "kind": "defect",
                    "severity": "warning",
                    "line": 1,
                    "ruleId": "common/core/artifact-qa/placeholder-dead-link",
                    "originalQuote": 'href="#"',
                    "reason": "Placeholder link",
                },
                {
                    "kind": "suggestion",
                    "priority": "strong",
                    "line": 1,
                    "ruleId": "en/core/prose/throat-clearing",
                    "originalQuote": "It is worth noting",
                    "reason": "Filler",
                },
            ]
        }

        def fake_runner(argv, *, timeout_s=45):
            return _cp(1, json.dumps(report))

        res_err = run_dislop_for_file(html, fail_on="error", cmd=["dislop"], runner=fake_runner)
        self.assertEqual(len(res_err["errors"]), 1)
        self.assertIn("unfilled-placeholder", res_err["errors"][0])
        self.assertEqual(len(res_err["warnings"]), 1)
        self.assertIn("placeholder-dead-link", res_err["warnings"][0])

        res_warn = run_dislop_for_file(html, fail_on="warning", cmd=["dislop"], runner=fake_runner)
        self.assertEqual(len(res_warn["errors"]), 2)
        self.assertEqual(res_warn["warnings"], [])


class CliOutputTests(unittest.TestCase):
    def test_ok_output(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "a.docx"
            _office(path, ".docx", "好")
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = main([str(path), "--no-dislop"])
            self.assertEqual(code, 0)
            self.assertEqual(buf.getvalue().strip(), "ok")

    def test_cli_soft_degrade_output(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "a.md"
            path.write_text("# 标题\n\n正文。\n", encoding="utf-8")
            buf = io.StringIO()
            with mock.patch("tools.check_deliverable.resolve_dislop_cmd", return_value=None):
                with redirect_stdout(buf):
                    code = main([str(path), "--fix"])
            self.assertEqual(code, 0)
            out = buf.getvalue()
            self.assertIn("ok", out)
            self.assertIn("软降级", out)
