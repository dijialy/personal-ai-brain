# Personal AI Brain

独立于任何 AI 模型的个人记忆、知识、技能和规则库。先读 [CHARTER.md](CHARTER.md)。

## 目录

| 路径 | 内容 |
|---|---|
| `brain/` | 权威数据：记忆、知识、经验、项目、skills、全局规则片段 |
| `registry/rules.yaml` | 规则表：每条 Lint 规则的编号、检查函数、对应 skill |
| `brainkit/` | 工具代码：Lint、基线、生成器、MCP 服务、跨客户端项目上下文与桥接 |
| `docs/spec/` | 规格 |
| `tests/acceptance/` | 验收测试（合同） |
| `tests/rules/` | 每条规则的正反样例 |

## 环境

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest -q
```

## 日常使用

在 Brain 仓库根目录运行以下只读命令。

```powershell
.venv\Scripts\python -m brainkit setup --check
.venv\Scripts\python -m brainkit project list
.venv\Scripts\python -m brainkit project context . --compact
```

`setup --check` 汇总三端同步情况，列出需要处理的文件，并从仓库外启动专用解释器测试 MCP 连接。若检测到本地改动，先核对文件差异。首次接入时，确认允许写入三端用户配置后，双击 `一键接入三端.cmd`。接入程序离线准备 `.venv-mcp`，开发用的 `.venv` 只安装依赖。详见 [MCP 运行规格](docs/spec/05-mcp.md)。

把 `.` 换成项目路径或 `prj.<slug>` 就能看其他项目。去掉 `--compact` 可查看技能说明和桥接状态，加 `--format json` 可读取项目正文和关联记录片段。通过 MCP 访问时，向 `brain_project_context` 传入 `compact=true` 获取摘要，再按需用 `brain_get` 读取全文。详见 [项目上下文](docs/spec/06-projects.md)。

双击 `审核草稿.cmd` 逐条审核。按 `y` 升级、`d` 废弃、`s` 跳过或 `q` 退出。
