"""规则执行、基线匹配和报告过滤。"""

import importlib
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

from brainkit.api import Context
from brainkit.baseline import fingerprint, load_baseline
from brainkit.registry import Registry


@dataclass
class LintResult:
    violations: list[dict]
    summary: dict[str, int]
    exit_code: int


def run_lint(
    root, registry: Registry, rule_ids=None, changed=None, base=None, use_baseline=True
) -> LintResult:
    root = Path(root)
    selected = set(rule_ids) if rule_ids is not None else None
    if selected is not None:
        unknown = selected - {r.id for r in registry.rules}
        if unknown:
            raise ValueError(f"未知规则：{', '.join(sorted(unknown))}")
    rules = [r for r in registry.rules if r.status == "active" and (selected is None or r.id in selected)]
    git_show = None
    if changed is not None:
        from brainkit.baseline.git import show_file

        git_show = lambda ref, path: show_file(root, ref, path)
    found = []
    for rule in rules:
        try:
            module, name = rule.check.split(":")
            check = getattr(importlib.import_module(module), name)
            ctx = Context(root, rule, base=base if changed is not None else None, git_show=git_show)
            found.extend(check(ctx))
        except Exception as exc:
            raise RuntimeError(f"规则 {rule.id} 执行失败：{exc}") from exc
    found.sort(key=lambda v: v.sort_key())
    entries = load_baseline(root) if use_baseline else []
    # --rule 只统计该规则的 stale；否则其他规则未执行会被误认为已修复。
    counts = {e["fingerprint"]: e["count"] for e in entries if selected is None or e["rule"] in selected}
    consumed = Counter()
    output = []
    by_id = {r.id: r for r in rules}
    for violation in found:
        fp = fingerprint(violation.rule, violation.path, violation.key)
        consumed[fp] += 1
        state = "baseline" if consumed[fp] <= counts.get(fp, 0) else "new"
        if changed is None or violation.path in changed or by_id[violation.rule].report == "always":
            output.append({**asdict(violation), "fingerprint": fp, "state": state})
    summary = {
        "new": sum(v["state"] == "new" for v in output),
        "baseline": sum(v["state"] == "baseline" for v in output),
        "stale": sum(max(0, count - consumed[fp]) for fp, count in counts.items()),
    }
    failed = any(v["state"] == "new" and by_id[v["rule"]].severity == "error" for v in output)
    return LintResult(output, summary, int(failed))
