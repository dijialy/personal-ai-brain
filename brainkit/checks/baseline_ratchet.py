"""BAS-001：工作区基线相对 base 只减不增。"""

from brainkit.api import Context, Violation
from brainkit.baseline import BASELINE_PATH, load_baseline, parse_baseline


def check_ratchet(ctx: Context):
    if ctx.base is None:
        return []
    previous = ctx.read_text_at(ctx.base, BASELINE_PATH)
    if previous is None:
        return []
    before = {e["fingerprint"]: e["count"] for e in parse_baseline(previous)}
    violations = []
    for entry in load_baseline(ctx.root):
        fp = entry["fingerprint"]
        if entry["count"] > before.get(fp, 0):
            violations.append(
                Violation(
                    ctx.rule.id,
                    BASELINE_PATH,
                    1,
                    1,
                    "基线新增指纹或次数增加；请修复新增违规，基线只能减少",
                    fp,
                )
            )
    return sorted(violations, key=lambda v: v.sort_key())
