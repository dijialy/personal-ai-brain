# 06 跨客户端项目上下文与项目级桥接

让 Claude Code、Codex 与 Antigravity（agy）共享同一套全局规则与 Brain 记忆，同时让每个本地项目保有自己的规则、专属 skills 与上下文档案，切换客户端无需重新介绍项目。

## 分层单权威源

| 层级 | 权威源位置 | 分发 / 访问方式 |
|---|---|---|
| 全局规则与全局 skills | `<brain-repo>/brain/rules/global/`、`brain/skills/` | `python -m brainkit gen --write` 生成到 `~/.claude`、`~/.codex`、`~/.agents`、`~/.gemini` |
| 跨项目记忆、知识、经验、项目档案 | `<brain-repo>/brain/{memory,knowledge,experience,projects}/` | 通过 MCP（`brain_project_context`、`brain_list_projects`、`brain_search`、`brain_get`、`brain_propose`）三端共享 |
| 项目专属规则 | 各项目根 `AGENTS.md` | Codex / Antigravity 原生读取；Claude Code 通过项目根 `CLAUDE.md`（`@AGENTS.md`）读取 |
| 项目专属 skills | 各项目 `.agents/skills/<name>/SKILL.md` | Codex / Antigravity 原生读取；Claude Code 通过 `.claude/skills/<name>/SKILL.md` 薄桥接读取 |

## CLI 命令

```powershell
# 列举所有已注册项目及关联记录/本地技能计数
python -m brainkit project list [--root BRAIN_ROOT] [--format text|json]

# 聚合项目上下文（支持传目录路径、子目录、prj.<slug> 或裸 <slug>，默认当前目录）
python -m brainkit project context [TARGET] [--root BRAIN_ROOT] [--include-drafts|--no-drafts] [--limit N] [--compact] [--format text|json]

# 检查或同步项目级三端桥接（AGENTS.md -> CLAUDE.md；.agents/skills/* -> .claude/skills/*）
python -m brainkit project sync [PROJECT_ROOT] --check|--write [--format text|json]

# 扫描本地项目目录并在 brain/projects/<slug>.md 注册项目记录（默认 draft，不覆盖已有文件）
python -m brainkit project init [PROJECT_ROOT] [--root BRAIN_ROOT] [--slug SLUG] [--title TITLE] [--status draft|active] [--format text|json]
```

需要快速了解项目时，可用 `project context . --compact` 查看项目、技能路径和关联记录摘要。精简模式不检查桥接状态。默认模式保留完整信息。JSON 字段与 [brain_project_context](05-mcp.md#brain_project_context) 一致。`--no-drafts` 仅筛选关联记录，项目档案本身仍标明审核状态。

## 安全与兼容边界

- `project sync` 绝不覆盖手写 `CLAUDE.md`（未含 `@AGENTS.md` 判为 `unmanaged` / `refused`）或手写 `.claude/skills/<name>/SKILL.md`。
- 若目标 `.claude/skills/<name>/SKILL.md` 已由 `kamioj-harness`（含 `<!-- generated-by: kamioj-harness`）生成，视为 `ok` 且不改写，避免与 `kit_sync` 冲突。
- 扫描与写入均拒绝跟随符号链接与 Windows 目录联接（reparse point），并拒绝越出项目根的路径。
- `project init` 与 `setup --projects` 注册项目时，和 `brain_propose` 共用仓库写锁。持锁期间检查目标、执行全部 active `REC-*` 与 `FMT-*` 校验，再用同目录临时文件原子发布，拒绝覆盖已有记录。锁超时或写入失败时命令退出码为 2。
