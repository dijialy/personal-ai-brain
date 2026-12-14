# Personal AI Brain · 项目章程

> 一页纸。改动本文件需要 human 同意。

## 一句话

一套独立于任何 AI 模型的个人基础设施：Claude、Codex(GPT)、Gemini/Antigravity 共用同一份**记忆、知识、技能和规则**；
用 **Skill-Lint 配对 + 存量基线**保证 AI 的产出越改越好，而不是靠提示词提醒。

## 要解决的问题（2026-12-02 实况）

- `~/.codex/AGENTS.md` 和 `~/.gemini/GEMINI.md` 手工同步，内容已经不一致；`~/.claude/CLAUDE.md` 不存在。
- skills 分散在 `~/.claude/skills`、`~/.agents/skills`、`~/.gemini/skills` 及各项目目录多处。
- 记忆和经验散在各客户端自己的存储里，换模型就丢。

## 原则（架构约束）

1. **模型无关**：权威数据是仓库里的纯文本文件；各客户端读到的东西都由本仓库生成或通过 MCP 提供。
2. **文件是唯一权威源**：Markdown + YAML front matter，Git 管版本。任何索引都可删除重建。
3. **Skill 管事前，Lint 管事后**：规范性 Skill 必须有同编号的 Lint；Lint 确定性执行，**不调用任何模型、不联网**。
4. **存量冻结，增量强制**：历史违规进基线，新违规一律失败；基线只减不增。
5. **AI 提议，按风险分级审核**：AI 写入的记录一律是 `draft`，默认能被检索到，结果里标明未审核。规则和 skills 会改变所有 agent 的行为，改动必须经 human 同意才生效；草稿升级为 `active` 或废弃，也只能由 human 决定。三者分量从重到轻：human 批准的规则必须遵守；`active` 记录可以直接照用；`draft` 记录只作参考，用来决定先查哪里、先试什么、避开哪些坑，重要的事用前先核实，不能作为删除、推送、改配置等风险操作的依据。冲突时以分量重的为准。
6. **强制点在 AI 绕不过去的地方**：pre-commit、CI、客户端 hook，不靠 Skill 里写一句“记得跑 lint”。被拦下时由 AI 读懂原因、自己改正，再用大白话告诉 human 发生了什么，不把规则编号和报错原文交给 human 处理。
7. **用现成工具，只写胶水**：不自建 Lint 引擎、不自建工作流内核，各客户端用自己的任务循环。
8. **human 的操作要简单**：需要 human 做的事，不熟悉终端的人也要能完成：一个入口（双击脚本或一条固定命令），之后逐条看摘要、按键决定；不要求记编号、重打 id 或手改文件。批准仍由 human 亲手按键，AI 不能代按。

## 不做什么

多 Agent 平台 · 聊天机器人 · 模型聚合 · 保存全部对话 · 让 AI 无审批修改规则 · 用 AI 代替 Lint · 自建工作流内核。

## v0 验收（最小骨架，全部可自动或半自动验证）

| 编号 | 验收内容 | 验证方式 |
|---|---|---|
| AC1 | 通过 MCP 写入一条记忆，另一个 MCP 客户端会话能检索到 | `tests/acceptance` |
| AC2 | Claude Desktop（Code 标签页）通过 MCP 写入草稿，Codex CLI 和 Antigravity（agy）均可通过 MCP 检索并读回该草稿 | 跨客户端手动验收（耗额度） |
| AC3 | 缺字段的记录被 Lint 拦下，报出文件、行号、规则编号 | `tests/acceptance` |
| AC4 | Lint 全程不联网、不引入模型 SDK | `tests/acceptance` + 规则 LNT-001 |
| AC5 | 已入基线的历史违规不导致失败 | `tests/acceptance` |
| AC6 | 新增违规一定失败；基线条目增加也失败 | `tests/acceptance` |
| AC7 | 规则的正反样例失效、或 Skill 与规则表对不上时 Lint 报错 | `tests/acceptance` + 规则 REG-* |
| AC8 | 生成的 CLAUDE.md / AGENTS.md / GEMINI.md 与源一致；被手改时检测出漂移；不覆盖未接管的文件 | `tests/acceptance` |
| AC9 | 改动后的文件经 pre-commit 自动跑增量 Lint | pre-commit 隔离仓库验证 |

v0 不做：检索索引、向量检索、Workflow Kernel、Learning Loop 自动化、网页版客户端接入。

## 路线

- **v0 最小骨架**（本阶段）：记录格式 + Lint 运行器 + 基线 + 生成器 + MCP 服务 + 迁移现有全局规则。
- **v1**：迁入现有 skills；把反复出现的错误沉淀为新 Lint 规则（学习闭环的第一种形态）；human 的审核改成逐条按键完成（原则 5、8）。
- **v2**：按需检索索引、项目上下文与跨模型交接。

## 分工

- Lead（Claude）：章程、规格、规则表、验收测试、任务书、审查、合并。
- Worker（agy / codex）：按 `tasks/` 里的任务书实现。
- human：批准章程变更；同意规则和 skills 的改动；定期审核草稿（逐条按键决定升级、废弃或跳过）；批准写入家目录（`~/.claude` 等）。

## 文档

- `docs/spec/01-records.md` 记录格式
- `docs/spec/02-rules-and-lint.md` 规则编号与 Skill-Lint 契约
- `docs/spec/03-baseline.md` 基线与增量检查
- `docs/spec/04-distribution.md` 生成到各客户端
- `docs/spec/05-mcp.md` MCP 服务
- `tasks/` 任务书
