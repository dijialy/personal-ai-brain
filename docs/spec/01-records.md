# 01 记录格式

记录（record）= 一条记忆、知识、经验或项目说明。一条记录一个文件。Skills 和全局规则不是记录，格式见 02、04。

## 目录

| type | 目录 | id 前缀 | 用途 |
|---|---|---|---|
| memory | `brain/memory/` | `mem.` | 偏好、历史决策、约定（“我们经历过什么”） |
| knowledge | `brain/knowledge/` | `kno.` | 事实、技术资料、调研结论（“我们知道什么”） |
| experience | `brain/experience/` | `exp.` | 踩过的坑、有效做法（“下次遇到时怎么办”） |
| project | `brain/projects/` | `prj.` | 项目说明：位置、栈、入口文档 |

文件名 = `<slug>.md`，id = `<前缀><slug>`。例：`brain/memory/reply-in-chinese.md` 的 id 是 `mem.reply-in-chinese`。
slug 规则：`^[a-z0-9]+(-[a-z0-9]+)*$`，最长 64 字符。

## 文件结构

UTF-8（无 BOM）、LF 换行。开头是 YAML front matter，`---` 单独成行包围，之后是 Markdown 正文。

```markdown
---
id: mem.reply-in-chinese
type: memory
title: 回复一律用简体中文
status: active
created: 2026-12-02
updated: 2026-12-02
confidence: verified
source:
  - kind: human
    ref: "2026-12-02 Claude Code 会话中 human 明确要求"
projects: []
tags: [preference]
---

所有面向 human 的文字用简体中文；代码、命令、路径、标识符保持原样。
```

## 字段

| 字段 | 必填 | 取值 |
|---|---|---|
| `id` | 是 | 见上；前缀必须与 `type` 对应，slug 必须等于文件名，文件必须在 `type` 对应的目录 |
| `type` | 是 | `memory` / `knowledge` / `experience` / `project` |
| `title` | 是 | 非空字符串，≤120 字符 |
| `status` | 是 | `draft` / `active` / `deprecated` |
| `created` | 是 | `YYYY-MM-DD`。解析器不做 YAML 隐式日期转换，日期一律以字符串交给检查函数，不存在的日期（如 `2026-02-30`）由 REC-003 报告 |
| `updated` | 是 | `YYYY-MM-DD`，不早于 `created` |
| `confidence` | 是 | `verified`（有证据核实过）/ `unverified` |
| `source` | 是 | 非空列表；每项 `{kind, ref}`，`kind` ∈ `human` `conversation` `file` `url` `commit` `record`，`ref` 非空字符串；`kind: record` 时 `ref` 是另一条记录的 id |
| `projects` | 否 | `prj.*` id 列表，默认 `[]` |
| `tags` | 否 | 字符串列表 |
| `supersedes` | 否 | 被本条取代的记录 id 列表 |
| `superseded_by` | 否 | 取代本条的记录 id；只允许在 `status: deprecated` 时出现 |
| `deprecated_reason` | 否 | 字符串 |
| `applies_when` | experience 必填 | 非空字符串：什么情况下这条经验适用 |
| `root` | project 必填 | 项目根目录的绝对路径字符串 |
| `x-*` | 否 | 以 `x-` 开头的扩展字段，Lint 不检查 |

其他字段一律报错（防止格式悄悄漂移）。

## 生命周期

- AI 通过 MCP 写入的记录一律 `status: draft`（见 05），默认可被检索，结果中以 `status` 标明未审核。
- `draft → active` / 废弃只能由 human 在交互式终端执行：批量逐条按键审核用 `python -m brainkit review [--root PATH]`（Windows 可直接双击仓库根 `审核草稿.cmd`），按 `y` 升级、`d` 废弃（写 `deprecated_reason`，默认「审核未通过」）、`s` 跳过、`q` 退出；单条升级用 `python -m brainkit promote <id> [--root PATH]`（显示摘要后按 `y` 确认）。两者均拒绝非 TTY 输入，且复用写锁与逐字节复核原子发布。
- 废弃时改 `status: deprecated`，并填 `superseded_by` 或 `deprecated_reason`。不删文件，保留历史。

## 对应规则

| 规则 | 内容 | 基线指纹键 |
|---|---|---|
| FMT-001 | `brain/` 下文本文件必须是 UTF-8 无 BOM、LF 换行 | `encoding` / `eol` |
| REC-001 | front matter 存在且是 YAML 映射 | `frontmatter` |
| REC-002 | 必填字段齐全且非空（含按 type 的必填字段） | 缺失的字段名 |
| REC-003 | 字段值类型和枚举合法（type、status、confidence、日期格式、source 项结构、title 长度） | 字段名 |
| REC-004 | id 格式合法；前缀与 type 对应；slug 等于文件名；目录与 type 对应 | `id` |
| REC-005 | id 在整个 `brain/` 内唯一 | 重复的 id |
| REC-006 | `updated` 不早于 `created` | `dates` |
| REC-007 | `deprecated` 必须有 `superseded_by` 或 `deprecated_reason`；非 deprecated 不得有 `superseded_by` | `deprecation` |
| REC-008 | `projects`、`supersedes`、`superseded_by`、`source[kind=record]` 引用的 id 必须存在 | `字段名:目标id` |
| REC-009 | 不允许未知字段（`x-*` 除外） | 字段名 |
| REC-010 | 正文去掉空白后非空 | `body` |

行号：报字段所在行；字段缺失或无法定位时报第 1 行。

front matter 无法解析（REC-001 已报）时，其余 REC 规则跳过该文件，不重复报错、不抛异常。
BOM、CRLF 只由 FMT-001 报告；REC 规则通过 `Context.read_text` 读到的是已规范化的文本。
必填字段（含按类型必填的字段）缺失、为 null、空白字符串或空列表时，只由 REC-002 报告。可选字段可以省略；出现时由 REC-003 按字段类型校验。projects、tags、supersedes 均允许空列表。
