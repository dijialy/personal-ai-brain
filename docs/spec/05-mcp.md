# 05 MCP 服务

服务通过 MCP 提供记忆和知识的读写。AC2 已验证 Claude Desktop（Code 标签页）写入、Codex CLI 和 Antigravity（agy）读回。

## 运行方式

- stdio 入口为 `python -m brainkit mcp [--root PATH]`。省略 `--root` 时，服务从当前工作目录向上查找最近的 `brain.toml`，找不到就退出。显式传入目录时，服务以该目录为根。
- 服务端使用 MCP Python SDK 2.3.0 的 `mcp.server.mcpserver.MCPServer`。项目源码中只有 `brainkit/mcp/` 导入该 SDK。
- v0 不建索引：每次调用扫描 `brain/` 下的记录文件（规模在几千条以内足够快）。以后加索引时必须可删除重建，且不进 git。

## 工具

### `brain_search`

| 参数 | 类型 | 说明 |
|---|---|---|
| `query` | string | 必填；空字符串或仅含空白字符时返回工具错误。按空白切成多个词，全部词都要命中（不区分大小写，子串匹配，支持中文） |
| `type` | string? | `memory` / `knowledge` / `experience` / `project` |
| `project` | string? | `prj.*` id，只返回 `projects` 含它的记录 |
| `include_drafts` | bool | 默认 `true`（结果中以 `status` 区分草稿与已审核记录；传 `false` 仅返回 `active`）；`deprecated` 永远不返回 |
| `limit` | int | 默认 10，最大 50 |

命中范围：`id`、`title`、`tags`、正文。历史记录中的 `projects` 或 `tags` 若不符合 REC-003 的列表类型或元素要求，搜索时将该字段整体视为空列表，其他字段仍可命中。搜索不回写记录。

排序先按标题是否命中，再按合法的 `updated` 从新到旧，最后按 id 升序。在同一标题优先级内，日期缺失或无效的结果排在所有合法日期之后，其返回字段 `updated` 为 `null`。
返回：`{"results": [{id, type, title, status, updated, path, snippet}]}`，`snippet` 是首个命中位置附近 ≤160 字符。
所有工具都返回 JSON 对象（不返回裸列表，避免 SDK 把列表拆成多段内容）；出错时抛 `ToolError`，协议响应的 `isError` 为真，中文原因在响应内容中。Python SDK 2.x 调用方读取 `result.is_error`。

搜索按四个记录目录枚举顶层 Markdown 文件。目录尚未建立或为空时，正常返回 `{"results":[]}`。单文件读取失败时继续扫描，其余记录照常筛选、排序和截取。发生局部故障时，响应额外包含 `"partial":true` 和 `"diagnostics"`，例如：

```json
{"results":[],"partial":true,"diagnostics":{"invalid":2,"directory":1}}
```

计数按整个扫描域汇总，省略零项，与关键词、草稿可见性和 `limit` 无关。类别有 `invalid`（编码、格式或搜索必需字段无法安全投影）、`inaccessible`（文件读取失败）、`unsafe_path`（无法确认路径安全或越出仓库）、`directory`（目录枚举失败）。全部文件损坏时仍返回部分响应。整个读取域不可用时返回工具错误。故障明细的相对路径、类别和可用行号写入服务端 stderr，协议响应仅附类别计数。客户端可照常读取 `results`，判断结果完备性时应检查 `partial`。

### `brain_get`

参数 `id`。返回 `{id, path, frontmatter, body}`；不存在时返回明确的错误信息（不是空结果）。

按可读记录的实际 id 匹配，唯一命中保留原返回结构；多个可读命中报重复。规范文件或其目录的读取故障优先于另一文件的单个命中。非规范文件仍可按实际 id 读回。零命中且扫描有故障时报告查找不完整，完整扫描零命中才报告不存在。完整记录无法表示为协议 JSON 时返回工具错误。上述部分读取只用于 MCP 查询。人工升级沿用完整读取要求。

### `brain_propose`

| 参数 | 说明 |
|---|---|
| `type` | 必填 |
| `slug` | 必填，符合 slug 规则 |
| `title`、`body` | 必填 |
| `source` | 必填，`[{kind, ref}]` |
| `confidence` | 默认 `unverified` |
| `projects`、`tags` | 可省略，默认空列表；显式传入时须为列表 |
| `applies_when`、`root` | experience / project 必填 |

行为：

1. 服务端自己填 `id`、`status: draft`、`created`/`updated`（当天日期）。调用方传入的 `status` 一律忽略。
2. 写事务临界区由跨进程写锁 `.brain/write.lock`（持久 0 字节文件，不进 git，默认等待 5.0 秒，超时返回可重试写锁忙错误）保护，并发提议串行执行。
3. 目标文件已存在 → 拒绝，返回错误（v0/T03-B 不支持通过 MCP 覆盖已有记录）。
4. 在锁内以只读快照与前后逻辑视图执行 active `REC-*` / `FMT-*` 校验：候选自身 `error` 绝对阻断（不与前像或 `.brain/baseline.json` 抵扣）；其他受影响路径按 `(rule, path, key)` 独立计净新增 $\Delta^+ = \max(a - b, 0)$，旧违规消失不抵消新违规；任意无法建立完整 ID 宇宙、规则表非法/未分类或规则执行异常均 fail closed 返回「校验不可用」。
5. 仅出现 `warn` 时放行：无警告返回 `{id, path}`；带警告时追加可选 `"warnings": [{rule, path, line, col, message}]` 并将脱敏警告写入服务端 stderr。
6. 通过后先写同目录临时文件 `.brain-tmp.<pid>.<uuid>.tmp` 并 `fsync`，再以不覆盖原子发布写入 `brain/<type目录>/<slug>.md`（Windows NTFS 用 `os.rename`，POSIX 用 `os.link` + `os.unlink`）。不自动 git commit；若写进程被强杀残留 `.tmp`，人工确认进程已退出后按单路径清理。

### `brain_list_projects`

无参数。扫描全部非废弃的 `type: project` 记录，返回 `{"projects": [{id, title, status, root, root_exists, updated, path, record_count, active_count, draft_count, skill_count}]}`；发生单文件扫描故障时附带 `"partial": true` 与 `"diagnostics"`。

### `brain_project_context`

| 参数 | 类型 | 说明 |
|---|---|---|
| `project` | string? | 项目 id（`prj.<slug>`）或裸 `<slug>`；与 `cwd` 至少提供一个 |
| `cwd` | string? | 当前工作目录路径（支持子目录），按规范化路径最长前缀匹配已注册项目的 `root` |
| `include_drafts` | bool | 默认 `true`（贴合章程原则 5），结果中显式标明每条记录的 `status` 与分量说明；`deprecated` 永不返回 |
| `limit` | int | 默认 20，最大 50 |
| `compact` | bool | 默认 `false`。设为 `true` 获取精简摘要，不执行项目桥接检查 |

命中时返回 `{"matched": true, "authority_note": ..., "project": {...}, "records": [...], "records_total": N, "skills": [...], "entry_files": [...]}`，其中 `records` 按 `active` 优先、再按 `updated` 降序、再按 `id` 升序排列，`skills` 汇总项目本地 `.agents/skills/`（及孤立 `.claude/skills/`、`.gemini/skills/`）清单与三端可见性，`entry_files` 报告 `AGENTS.md`/`CLAUDE.md`/技能目录同步状态。按 `cwd` 未命中时返回 `{"matched": false, "cwd": ..., "available_projects": [...], "hint": ...}`。

精简响应含 `compact: true`。匹配时保留分量说明、项目和记录的 id、标题、状态、置信度、更新时间及记录路径。项目还包含根目录与存在状态。关联记录保留类型、原排序、过滤、条数限制和 `records_total`。技能只返回名称和路径。响应省略正文、标签、适用条件、片段与 `entry_files`，可用 `brain_get(id)` 读取完整记录。按目录未匹配时，以 `available_projects_total` 代替完整项目列表。两种模式都保留部分扫描失败的诊断。

## 审核与升级草稿

- **批量按键审核**：用 `python -m brainkit review [--root PATH]`（或双击仓库根 `审核草稿.cmd`）逐条查看待审核草稿摘要，按 `y` 升级为 `active`、`d` 废弃（默认原因「审核未通过」，可自定义输入）、`s` 跳过、`q` 退出；非 TTY 输入直接以退出码 2 拒绝。
- **单条升级**：用 `python -m brainkit promote <id> [--root PATH]` 显示摘要后按 `y` 确认升级为 `active`；非 TTY 输入以退出码 2 拒绝。
- 两者共用锁外单次读同源快照、写锁 `.brain/write.lock`、锁内逐字节复核前像、完整候选/跨记录校验与原子替换发布。

## 客户端接入

2026-12-02 的 AC2 演练使用独立克隆和临时配置。三端指向同一个克隆，并设置 `PYTHONPATH=E:/Brain` 加载当时未安装的源码。[命令与验收记录](../../tests/e2e/cross_client.md)

| 客户端 | 会话或目录配置 | 实测角色 |
|---|---|---|
| Claude Desktop（Code 标签页） | 克隆根目录的 `.mcp.json` | 调用 `brain_propose` 写入草稿 |
| Codex CLI | `codex exec -c` 传入 stdio 服务配置 | 搜索及读取；附加演练中也写入过草稿 |
| Antigravity（agy） | 克隆内的 `.agents/mcp_config.json`；无界面运行通过 `--settings` 放行指定的只读工具 | 搜索及读取 |

### 长期启动约定

开发和测试从各自工作树根运行。开发用的 `.venv` 只安装依赖。长期服务由 `brainkit setup --apply` 离线准备专用的 `.venv-mcp`，通过 `.pth` 加载当前仓库的源码和依赖。`--root` 指定服务读写哪份数据。

各客户端的 stdio 启动参数相同：

```json
{
  "command": "E:/Brain/.venv-mcp/Scripts/python.exe",
  "args": ["-m", "brainkit", "mcp", "--root", "E:/Brain"]
}
```

用户级配置位置为 Claude Code 的 `~/.claude.json`、Codex CLI 的 `~/.codex/config.toml`（`[mcp_servers.brain]`）和 agy 的 `~/.gemini/config/mcp_config.json`（`mcpServers.brain`）。AC2 只验证了上表中的临时配置。

`mcp-config` 优先使用 `--python` 指定的解释器。省略时依次查找专用的 `.venv-mcp`、开发用的 `.venv` 和当前解释器。自定义过 `setup --mcp-venv` 的用户可以用 `--python` 指向该目录下的解释器。

```powershell
# 只读检查三端配置状态（可选 --verify-runtime 额外检查仓库外无 PYTHONPATH 能否导入 brainkit）
python -m brainkit mcp-config --check [--root PATH] [--target-root PATH] [--verify-runtime] [--format text|json]

# 备份原文件后合并写入缺失项（已有差异条目需加 --force 才更新；绝不覆盖其他 MCP、凭据或注释）
python -m brainkit mcp-config --write [--root PATH] [--target-root PATH] [--force] [--format text|json]
```

安全边界：不跟随符号链接/目录联接；JSON/TOML 语法已损坏或 TOML 为非标准内联表布局时保守拒绝（`refused`）；修改已有文件前将原字节备份到 `.brain/backups/<timestamp>/mcp-config/<target>/`；真正写入家目录（不带 `--target-root`）前须先 `--check` 并经 Owner 批准。

### 一键三端接入（`brainkit setup` / `一键接入三端.cmd`）

`--check` 和 `--apply` 都会在仓库外移除子进程的 `PYTHONPATH`，检查包来源，再启动 stdio 服务，调用 `brain_list_projects`。成功后 `handshake.projects_count` 给出项目数。若扫描不完整，握手仍可成功，`handshake.partial` 和 `handshake.diagnostics` 会标明问题。服务启动失败时命令返回 1。`--skip-handshake` 可跳过运行检查，结果标记为 `skipped`。

```powershell
# 只读检查专用 .venv-mcp、三端全局规则和技能、MCP 配置与真实握手
python -m brainkit setup --check [--root PATH] [--target-root PATH] [--projects DIR...] [--format text|json]

# 离线准备 .venv-mcp（venv --without-pip + .pth，不污染开发 .venv）-> 同步三端规则 -> 合并三端 MCP 配置 -> 跨目录无 PYTHONPATH 真握手自检
python -m brainkit setup --apply [--root PATH] [--target-root PATH] [--projects DIR...] [--adopt] [--force]
```

Windows 可直接双击仓库根 `一键接入三端.cmd` 执行 `--apply`。

v1 T05 须从 Brain 以外的工作目录、在未设置 `PYTHONPATH` 的环境中，用以上配置完成 MCP 握手和工具调用。用户级注册另在 v1 T12 经 Owner 批准后执行。
