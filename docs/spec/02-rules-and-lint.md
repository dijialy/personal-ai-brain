# 02 规则编号与 Skill-Lint 契约

## 规则编号

格式 `^[A-Z]{3}-\d{3}$`。编号一旦发布不复用；规则作废改 `status: retired`，不删除条目。

| 域 | 含义 |
|---|---|
| FMT | 文件编码、换行 |
| REC | 记录格式（见 01） |
| SKL | Skill 文件格式 |
| REG | 规则表本身、Skill 与规则的配对 |
| LNT | 检查代码本身的约束 |
| BAS | 基线（见 03） |
| GEN | 生成文件（见 04） |

## 规则表 `registry/rules.yaml`

```yaml
version: 1
skills:                      # 规范性 skill 清单
  brain-record: {normative: true}
rules:
  - id: REC-002
    title: 记录必填字段齐全
    severity: error          # error | warn（warn 永不导致失败）
    status: active           # active | proposed | retired（只有 active 会运行）
    skill: brain-record      # 教这条规则的 skill；纯机械规则可写 null
    check: brainkit.checks.records:check_required_fields   # 模块:函数
    paths: ["brain/memory/*.md", "brain/knowledge/*.md", "brain/experience/*.md", "brain/projects/*.md"]
    fixtures: required       # required（默认）| acceptance
    acceptance_test: null    # fixtures: acceptance 时必填，形如 tests/acceptance/test_lint.py::test_offline
    report: changed          # changed（默认）| always：always 的违规在 --changed 模式下也不过滤
```

- `paths` 是相对仓库根、以 `/` 分隔的 glob，**从根锚定**（`brain/*.md` 不匹配 `tests/rules/x/brain/a.md`）。`**` 匹配零层或任意多层目录（`brain/**/*.md` 也匹配 `brain/a.md`）。
- `report: always` 用于规则表、样例这类“任何文件改动都可能弄坏”的元规则（REG-*）。
- `fixtures: acceptance` 只允许 REG、LNT、BAS、GEN 域使用，表示这条规则由指定的验收测试覆盖，而不是由正反样例覆盖。

## 正反样例

```
tests/rules/<规则编号>/pass/<用例名>/...   # 一个用例 = 一个迷你仓库根
tests/rules/<规则编号>/fail/<用例名>/...
```

- 只运行这一条规则、以用例目录为根：`pass` 用例必须产生 0 条该规则违规；`fail` 用例必须产生 ≥1 条该规则违规。
- 用例目录里可选 `expect.json`：`{"violations": [{"path": "brain/memory/x.md", "line": 3}]}`，有则逐条精确比对路径和行号。
- 每条 `fixtures: required` 的 active 规则至少 1 个 pass、1 个 fail。

## 检查函数接口

```python
# brainkit/api.py （T01 实现，所有检查只依赖这里）
@dataclass(frozen=True)
class Violation:
    rule: str  # 规则编号
    path: str  # 相对根的 POSIX 路径
    line: int  # 从 1 开始；未知时 1
    col: int  # 从 1 开始；未知时 1
    message: str  # 中文：错在哪、怎么改
    key: str  # 基线指纹键：稳定、不含行号（见 03）


class Context:
    root: Path
    rule: Rule  # 规则表条目
    files: list[str]  # 本规则 paths 匹配到的全部文件（排序后）

    def glob(self, pattern: str) -> list[str]: ...  # 跨文件规则用
    def read_text(self, path: str) -> str: ...
    def record(self, path: str) -> ParsedRecord: ...  # 带缓存的 front matter 解析结果（含字段行号）


def check_xxx(ctx: Context) -> Iterable[Violation]: ...
```

- 检查函数**总是看到全部匹配文件**；`--changed` 模式只在最后过滤要报告的违规（见 03）。
- 输出顺序：按 `(path, line, col, rule)` 排序，保证每次运行结果逐字相同。

## 确定性约束（LNT-001）

`brainkit/checks/` 下的模块只能 import：`brainkit.*`、`yaml`，以及标准库白名单
`re pathlib dataclasses typing collections itertools functools json hashlib datetime fnmatch unicodedata string enum ast tokenize io codecs textwrap importlib tomllib`
（`importlib` 只给 REG-001 检查 `check` 能否导入用；`tomllib` 给 GEN-001 读 `brain.toml` 用）。
网络、子进程、模型 SDK（`socket ssl http urllib requests httpx aiohttp subprocess anthropic openai google` 等）一律禁止。
git 调用只允许出现在运行器（`brainkit/baseline/`、`brainkit/cli.py`），不在检查函数里。

## Skill 与规则的配对

Skill 目录：`brain/skills/<name>/SKILL.md`，front matter 只用客户端通用字段 `name`、`description`。配对关系全部写在规则表里，不往 SKILL.md 加私有字段。

| 规则 | 内容 |
|---|---|
| SKL-001 | SKILL.md 有 front matter；`name` 等于目录名且符合 slug 规则；`description` 非空且 ≤1024 字符 |
| REG-001 | 规则表结构合法：编号格式、唯一、枚举合法、`check` 可导入且可调用、`paths` 非空、`fixtures`/`acceptance_test` 组合合法且测试函数存在 |
| REG-002 | 每条 `fixtures: required` 的 active 规则有正反样例，且样例结果符合预期 |
| REG-003 | active 规则的 `skill` 指向的 SKILL.md 存在，且正文里出现了该规则编号 |
| REG-004 | 任何 SKILL.md 正文里出现的规则编号（`\b[A-Z]{3}-\d{3}\b`）都必须在规则表里且不是 retired |
| REG-005 | `skills` 清单里 `normative: true` 的 skill 至少被一条 active 规则引用 |
| LNT-001 | 见上 |

## 命令行

```
python -m brainkit lint [--root PATH] [--registry FILE] [--rule ID]... [--changed [--base REF]] [--format text|json] [--no-baseline]
```

- `--root` 默认当前目录；`--registry` 默认 `<root>/registry/rules.yaml`；基线固定在 `<root>/.brain/baseline.json`。
- 运行器的 Python 接口要把“被检查的根目录”和“规则表”分开，REG-002 用它以样例目录为根、只跑一条规则：
  - `brainkit.registry.load_registry(path) -> Registry`
  - `brainkit.runner.run_lint(root, registry, rule_ids=None, changed=None, base=None, use_baseline=True) -> LintResult`，
    `LintResult.violations` 是带 `state`、`fingerprint` 的条目列表，`LintResult.summary` 是 `{"new", "baseline", "stale"}`，`LintResult.exit_code` 是 0 或 1。
  - 非 `--changed` 模式下运行器**不启动任何子进程**（不调 git）。
- text 输出每行：`<path>:<line>:<col>: <RULE> [new|baseline] <message>`，最后一行汇总：`new=N baseline=M stale=K`。
- json 输出：`{"version":1,"violations":[{rule,path,line,col,message,key,fingerprint,state}],"summary":{"new":N,"baseline":M,"stale":K}}`，`state` ∈ `new` `baseline`。
- 退出码：`0` 没有 error 级新违规；`1` 有 error 级新违规；`2` 用法错误或内部错误（含规则表无法加载）。
