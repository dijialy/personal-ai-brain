# 04 生成到各客户端

一份源，生成到各家客户端读取的位置。生成出来的文件不手改。

## 源

- 全局规则片段：`brain/rules/global/<NN>-<slug>.md`，按文件名排序拼接。

  ```markdown
  ---
  title: 根因与工具失败
  targets: [claude, codex, gemini]   # 可省略，默认全部目标
  ---
  - **先查根因**：……
  ```

- Skills：`brain/skills/<name>/`（整个目录）。

## 目标配置 `brain.toml`

```toml
[targets.claude]
rules_file = "~/.claude/CLAUDE.md"
skills_dir = "~/.claude/skills"

[targets.codex]
rules_file = "~/.codex/AGENTS.md"
skills_dir = "~/.agents/skills"

[targets.gemini]           # 同时服务 Gemini CLI 与 Antigravity
rules_file = "~/.gemini/GEMINI.md"
skills_dir = "~/.gemini/config/skills"
```

- `skills_dir` 为空表示不向该目标分发 skills。路径依据见 `docs/research/client-paths.md`。

- `~` 默认是用户家目录；`--target-root PATH` 把 `~` 换成 `PATH`（测试和演练必须用它）。
- 用标准库 `tomllib` 读取。

## 生成的规则文件

```markdown
<!-- 由 <Brain 仓库路径> 生成，请勿手改。改 brain/rules/global/ 后运行 python -m brainkit gen --write -->
<!-- brainkit-gen: target=codex sha256=<正文的 sha256> -->

## 根因与工具失败

- **先查根因**：……

## 下一个片段的 title
……
```

- 文件 = 第 1 行（固定说明）+ `\n` + 第 2 行（生成标记）+ `\n` + 空行 `\n` + 正文。也就是 `text.split("\n", 3)[3]` 就是正文。
- 正文 = 依次拼接每个片段：`## <title>\n\n<片段正文去掉首尾空白>\n`，片段之间再空一行；整体 UTF-8、LF、以恰好一个 `\n` 结尾。
- 标记里的 `sha256` 是正文 UTF-8 字节的 sha256 十六进制（64 位）。
- 只包含 `targets` 含该目标的片段。

## 生成的 skill 目录

把 `brain/skills/<name>/` 复制到 `<skills_dir>/<name>/`，并在目录里写 `.brainkit-gen.json`：
`{"source": "brain/skills/<name>", "sha256": "<目录内容哈希>"}`。目录内容哈希 = 按相对路径排序后，逐个文件 `路径\0内容` 拼接再 sha256（不含 `.brainkit-gen.json` 本身）。

## 状态

`gen --check` 对每个目标文件 / skill 目录给出一种状态：

| 状态 | 含义 |
|---|---|
| `ok` | 和源生成结果完全一致 |
| `missing` | 目标不存在 |
| `stale` | 有生成标记、正文哈希和标记一致，但源已变化，需要重新生成 |
| `drift` | 有生成标记，但正文哈希和标记不一致：被手改过 |
| `unmanaged` | 目标存在但没有生成标记（包括符号链接）：还没被 Brain 接管 |
| `orphan` | skill 目录有生成标记，但源里已没有这个 skill（只报告，不删除） |

## 命令

```
python -m brainkit gen --check [--root PATH] [--target-root PATH] [--format text|json]
python -m brainkit gen --write [--root PATH] [--target-root PATH] [--adopt] [--force] [--format text|json]
```

- `--root` 是 Brain 仓库根（读 `brain.toml` 和源），默认当前目录。

- `--check`：全部 `ok`（`orphan` 也算通过）退出码 0，否则 1。
- text 输出每行 `<status> <target> <kind> <path>`；json 输出
  `{"version":1,"items":[{"target":"codex","kind":"rules"|"skill","name":null|"<skill名>","path":"<绝对路径>","status":"ok"}]}`，按 `(target, kind, name)` 排序。`--write` 也接受 `--format`，输出同样的结构，`status` 换成写入后的状态或 `refused`。
- `--write`：写 `missing`、`stale`；`unmanaged` 需要 `--adopt`；`drift` 需要 `--force`。拒绝的目标照常列出，退出码 1。
- 覆盖任何已有文件或目录前，先备份到 `.brain/backups/<YYYYmmdd-HHMMSS>/<target>/...`（`.brain/backups/` 不进 git）。
- 不删除任何不是自己生成的东西；不跟随符号链接写入（`--adopt` 时先把链接本身备份记录，再替换为真实目录）。

## 规则

| 规则 | 内容 |
|---|---|
| GEN-001 | 全局规则片段：文件名符合 `<两位数字>-<slug>.md`；front matter 有非空 `title`；`targets` 若存在必须是 `brain.toml` 里定义过的目标名 |

## 安全边界

- Worker 只允许在 `--target-root` 指向临时目录时运行 `gen --write`。
- 真正写入 `~/.claude`、`~/.codex`、`~/.gemini` 由 Lead 在 human 批准后执行，先 `--check` 给 human 看，再 `--write`。
