# 03 基线与增量检查

目标：历史违规不挡路，新违规一条都进不来，基线只减不增。

## 基线文件 `.brain/baseline.json`（提交进仓库）

```json
{
  "version": 1,
  "entries": [
    {"rule": "REC-002", "path": "brain/memory/a.md", "key": "title", "fingerprint": "3f1c0a9e5b7d2c41", "count": 1}
  ]
}
```

- `fingerprint` = `sha256("<rule>\0<path>\0<key>")` 的十六进制前 16 位。**不含行号**，所以在文件里增删行不会让历史违规变成“新违规”。
- `key` 由检查函数给出（01、02 里每条规则都写明了指纹键）。代码类规则以后用“去掉空白后的违规代码文本”之类的稳定内容做键。
- `count`：同一指纹出现的次数。
- 条目按 `(path, rule, key)` 排序；JSON 用 2 空格缩进、UTF-8、LF、末尾换行，保证 diff 稳定。
- 文件改名：路径变了指纹就变，旧条目变 stale、新位置的违规算新违规。v0 接受这个限制（改名时顺手修掉，或 human 重建基线）。

## 判定

对每个指纹：基线次数 `b`，本次次数 `c`。

- 按输出顺序，前 `min(b, c)` 条标为 `baseline`，其余标为 `new`。
- `stale` 计数加 `max(0, b - c)`（已修好但还留在基线里的条目）。
- `--no-baseline`：全部标为 `new`。

## 命令

```
python -m brainkit baseline init  [--root PATH] [--force]
python -m brainkit baseline prune [--root PATH]
```

- `init`：把当前全部违规写成基线。基线文件已存在时拒绝（退出码 2），除非 `--force`。`--force` 只给 human 用，打印警告。
- `prune`：删除 stale 次数（只减不增），永远不新增条目。

## 增量模式 `lint --changed [--base REF]`

- 必须在 git 仓库根目录运行，否则退出码 2。
- 变更文件集合 = 以下各项的并集，排除已删除文件，路径统一为相对仓库根的 POSIX 路径：
  - `git diff --name-only --diff-filter=d <REF>...HEAD`（给了 `--base` 时）
  - `git diff --name-only --diff-filter=d --cached`
  - `git diff --name-only --diff-filter=d`
  - `git ls-files --others --exclude-standard`
- 检查函数照常看全部文件；运行器只报告 `path` 在变更集合里的违规。
- 变更文件里的 `baseline` 违规照常列出（提示顺手修），不导致失败。
- v0 读取的是工作区内容，不是暂存区内容。

## 基线棘轮（BAS-001）

`lint --changed --base REF` 时额外比较：工作区的 `.brain/baseline.json` 对比 `REF` 里的同一文件。

- 任何指纹的 `count` 变大，或出现 `REF` 里没有的指纹 → 报 BAS-001（error），指向 `.brain/baseline.json` 第 1 行。
- `REF` 里没有基线文件 → 不报（首次建立）。
- 实现位置：`brainkit/checks/baseline_ratchet.py`，通过 `Context.base` 和 `Context.read_text_at(ref, path)` 读取历史版本（git 调用封装在运行器里，检查模块自己不 import subprocess）。
- 规则表里 `fixtures: acceptance`，由 `tests/acceptance/test_baseline.py::test_ratchet_blocks_growth` 覆盖。

## pre-commit

```
python -m brainkit hooks install [--root PATH]
```

写入 `.git/hooks/pre-commit`（sh 脚本，Windows 的 Git 也用 sh 执行），内容等价于：

```sh
#!/bin/sh
# brainkit-hook
export PYTHONPATH='<brainkit 包所在目录，安装时由 brainkit.__file__ 算出，用 / 分隔>'
exec '<当前 python 的绝对路径，用 / 分隔>' -m brainkit lint --changed --base HEAD
```

- 第二行的 `# brainkit-hook` 是识别标记；已有不含这个标记的 pre-commit 时拒绝覆盖（退出码 2）并提示手工合并；含标记时直接更新。
- 设置 `PYTHONPATH` 是为了让其他仓库里的 hook 也能找到 Brain 仓库里的 brainkit。
- 仓库还没有任何提交时 `HEAD` 不存在：运行器要把这种情况当作“没有 base”处理，而不是报错。
