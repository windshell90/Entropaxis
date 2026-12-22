# 系统工程 · Agent 入口

## 上下文

- 工作区元规则与总路由：`../AGENTS.md`
- 本目录说明：`README.md`
- 修改本目录任何文件：先读 `rules/01_根系统治理.md`，按其「自迭代闭环」执行（含测试、体检与仅限本目录的自动提交）

## 布局与测试

目录职责与 `data/` 写入语义见 `rules/控制面布局.md`（不在此重复目录树）。

在本目录下运行测试：`python3 -m unittest discover -s tests -t .`（单个模块：`python3 -m unittest tests.test_<名>`）；体检：`python3 tools/lint_workspace.py`。

路径统一取自 `tools/paths.py`：本目录必须位于某工作区根下的 `.entropaxis/`（`WORKSPACE_ROOT = SYSTEM_DIR.parent`），摊平检出会导致工具找不到工作区根。
