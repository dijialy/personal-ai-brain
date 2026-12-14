"""T03 验收：规则表与 Skill-Lint 配对 REG-001..005、SKL-001（AC7）。

在临时目录里搭迷你仓库，用 FMT-001 作为“被管理的规则”。
"""

from __future__ import annotations

import copy

from tests.acceptance._util import lint_json, mini_registry, registry_rules, rules_fired, write

GOOD = "---\ntitle: 好文件\n---\n\n正文\n"
GOOD_BYTES = GOOD.encode("utf-8")
BOM = b"\xef\xbb\xbf" + GOOD_BYTES


def fmt_rule(**overrides):
    rule = copy.deepcopy(registry_rules("FMT-001")[0])
    rule.update(overrides)
    return rule


def meta_rules():
    return registry_rules("REG-", "SKL-")


def setup(root, *, skills=None, fmt=None, skill_body=None, skill_name="demo", meta=("REG-", "SKL-")):
    # meta：从真实规则表复制哪些元规则。跑 REG-002 的用例只放 REG-002，
    # 否则其他 fixtures: required 的元规则在临时仓库里没有样例，REG-002 会如实报缺（T03 指出）。
    mini_registry(root, *meta, skills=skills or {}, extra=[fmt or fmt_rule(skill=None)])
    if skill_body is not None:
        write(
            root,
            f"brain/skills/{skill_name}/SKILL.md",
            f"---\nname: {skill_name}\ndescription: 演示\n---\n\n{skill_body}\n",
        )


def add_fixtures(root, rule_id="FMT-001", *, pass_bytes=GOOD_BYTES, fail_bytes=BOM):
    if pass_bytes is not None:
        write(root, f"tests/rules/{rule_id}/pass/ok/brain/memory/a.md", pass_bytes)
    if fail_bytes is not None:
        write(root, f"tests/rules/{rule_id}/fail/bom/brain/memory/a.md", fail_bytes)


def lint_rule(root, *rule_ids):
    args = []
    for rid in rule_ids:
        args += ["--rule", rid]
    return lint_json(root, *args)


def test_broken_fixture_is_reported(tmp_path):
    """REG-002：fail 样例不再触发、pass 样例缺失、样例目录不存在都要报。"""
    setup(tmp_path, meta=("REG-002",))
    add_fixtures(tmp_path)
    r, out = lint_rule(tmp_path, "REG-002")
    assert r.returncode == 0, out

    add_fixtures(tmp_path, fail_bytes=GOOD_BYTES)  # fail 样例变成干净文件
    r, out = lint_rule(tmp_path, "REG-002")
    assert r.returncode == 1
    assert any(v["rule"] == "REG-002" and "FMT-001" in v["message"] for v in out["violations"])

    add_fixtures(tmp_path)
    write(tmp_path, "tests/rules/FMT-001/pass/ok/brain/memory/a.md", BOM)  # pass 样例触发了违规
    assert lint_rule(tmp_path, "REG-002")[0].returncode == 1


def test_missing_fixture_dirs_reported(tmp_path):
    setup(tmp_path, meta=("REG-002",))
    r, out = lint_rule(tmp_path, "REG-002")
    assert r.returncode == 1 and rules_fired(out) == {"REG-002"}


def test_expect_json_is_enforced(tmp_path):
    setup(tmp_path, meta=("REG-002",))
    add_fixtures(tmp_path)
    write(
        tmp_path,
        "tests/rules/FMT-001/fail/bom/expect.json",
        '{"violations": [{"path": "brain/memory/a.md", "line": 1}]}',
    )
    assert lint_rule(tmp_path, "REG-002")[0].returncode == 0
    write(
        tmp_path,
        "tests/rules/FMT-001/fail/bom/expect.json",
        '{"violations": [{"path": "brain/memory/zzz.md", "line": 1}]}',
    )
    assert lint_rule(tmp_path, "REG-002")[0].returncode == 1


def test_registry_structure(tmp_path):
    """REG-001"""
    setup(tmp_path, fmt=fmt_rule(skill=None))
    add_fixtures(tmp_path)
    # 迷你规则表里的 REG-002 引用了这个验收测试函数，临时仓库里要有它
    write(tmp_path, "tests/acceptance/test_registry.py", "def test_broken_fixture_is_reported():\n    pass\n")
    assert lint_rule(tmp_path, "REG-001")[0].returncode == 0, lint_rule(tmp_path, "REG-001")[1]

    for broken in [
        fmt_rule(skill=None, id="FMT-1"),  # 编号格式
        fmt_rule(skill=None, severity="fatal"),  # 枚举
        fmt_rule(skill=None, check="brainkit.checks.nope:check"),  # 无法导入
        fmt_rule(skill=None, paths=[]),  # paths 为空
        fmt_rule(
            skill=None, fixtures="acceptance", acceptance_test="tests/acceptance/test_x.py::test_y"
        ),  # 域不允许
    ]:
        setup(tmp_path, fmt=broken)
        r, out = lint_rule(tmp_path, "REG-001")
        assert r.returncode == 1 and "REG-001" in rules_fired(out), broken

    dup = fmt_rule(skill=None)
    mini_registry(tmp_path, "REG-", "SKL-", extra=[dup, copy.deepcopy(dup)])
    assert lint_rule(tmp_path, "REG-001")[0].returncode == 1


def test_acceptance_test_must_exist(tmp_path):
    setup(tmp_path)
    write(tmp_path, "tests/acceptance/test_registry.py", "def test_other():\n    pass\n")
    r, out = lint_rule(tmp_path, "REG-001")
    # 文件在，但 REG-002 引用的测试函数 test_broken_fixture_is_reported 不在
    assert r.returncode == 1 and "REG-001" in rules_fired(out)


def test_skill_must_mention_its_rules(tmp_path):
    """REG-003"""
    setup(tmp_path, fmt=fmt_rule(skill="demo"), skill_body="这里没写编号")
    r, out = lint_rule(tmp_path, "REG-003")
    assert r.returncode == 1 and rules_fired(out) == {"REG-003"}
    setup(tmp_path, fmt=fmt_rule(skill="demo"), skill_body="遵守 FMT-001。")
    assert lint_rule(tmp_path, "REG-003")[0].returncode == 0
    setup(tmp_path, fmt=fmt_rule(skill="ghost"))  # 指向不存在的 skill
    assert lint_rule(tmp_path, "REG-003")[0].returncode == 1


def test_skill_mentions_must_exist(tmp_path):
    """REG-004"""
    setup(tmp_path, skill_body="遵守 FMT-001 和 ZZZ-999。")
    r, out = lint_rule(tmp_path, "REG-004")
    assert r.returncode == 1
    assert any("ZZZ-999" in v["message"] for v in out["violations"])
    setup(tmp_path, fmt=fmt_rule(skill=None, status="retired"), skill_body="遵守 FMT-001。")
    assert lint_rule(tmp_path, "REG-004")[0].returncode == 1  # 引用了已作废的规则


def test_normative_skill_needs_a_rule(tmp_path):
    """REG-005"""
    setup(tmp_path, skills={"demo": {"normative": True}}, fmt=fmt_rule(skill=None), skill_body="正文")
    assert lint_rule(tmp_path, "REG-005")[0].returncode == 1
    setup(tmp_path, skills={"demo": {"normative": True}}, fmt=fmt_rule(skill="demo"), skill_body="FMT-001")
    assert lint_rule(tmp_path, "REG-005")[0].returncode == 0


def test_skill_file_format(tmp_path):
    """SKL-001"""
    setup(tmp_path, skill_body="正文")
    assert lint_rule(tmp_path, "SKL-001")[0].returncode == 0
    write(tmp_path, "brain/skills/demo/SKILL.md", "---\nname: other\ndescription: 演示\n---\n\n正文\n")
    assert lint_rule(tmp_path, "SKL-001")[0].returncode == 1
    write(tmp_path, "brain/skills/demo/SKILL.md", "---\nname: demo\ndescription: ''\n---\n\n正文\n")
    assert lint_rule(tmp_path, "SKL-001")[0].returncode == 1
    write(
        tmp_path,
        "brain/skills/demo/SKILL.md",
        "---\nname: demo\ndescription: " + "长" * 1025 + "\n---\n\n正文\n",
    )
    assert lint_rule(tmp_path, "SKL-001")[0].returncode == 1
