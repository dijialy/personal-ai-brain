"""元规则的边界、样例闭环与定位回归。"""

import copy
import json
from pathlib import Path

import pytest
import yaml

from brainkit.api import Context, Rule
from brainkit.checks import registry as checks
from brainkit.checks.skills import check_skill_file
from brainkit.registry import load_registry
from brainkit.runner import run_lint

REPO = Path(__file__).resolve().parents[2]
REGISTRY = load_registry(REPO / "registry/rules.yaml")


def write(root, path, text):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("utf-8"))


def setup(root, rules, skills=None):
    write(
        root,
        "registry/rules.yaml",
        yaml.safe_dump(
            {"version": 1, "skills": skills or {}, "rules": rules}, allow_unicode=True, sort_keys=False
        ),
    )


def fmt(**overrides):
    rule = copy.deepcopy(next(r for r in REGISTRY.raw["rules"] if r["id"] == "FMT-001"))
    rule["skill"] = None
    rule.update(overrides)
    return rule


def check(root, rid):
    return run_lint(root, REGISTRY, rule_ids=[rid], use_baseline=False).violations


def fixtures(root):
    write(root, "tests/rules/FMT-001/pass/ok/brain/memory/a.md", "正文\n")
    write(root, "tests/rules/FMT-001/fail/bom/brain/memory/a.md", "\ufeff正文\n")


def test_all_owned_fixture_cases():
    for rid in ("REG-001", "REG-003", "REG-004", "REG-005", "SKL-001"):
        for kind in ("pass", "fail"):
            cases = sorted((REPO / "tests/rules" / rid / kind).iterdir())
            assert cases
            for case in cases:
                violations = check(case, rid)
                assert bool(violations) == (kind == "fail"), (rid, case, violations)
                expected = json.loads((case / "expect.json").read_bytes())
                assert expected["violations"] == [{"path": v["path"], "line": v["line"]} for v in violations]


def test_fixture_result_and_expectation_validation(tmp_path):
    setup(tmp_path, [fmt()])
    fixtures(tmp_path)
    assert not check(tmp_path, "REG-002")
    write(
        tmp_path,
        "tests/rules/FMT-001/fail/bom/expect.json",
        '{"violations": [{"path": "brain/memory/a.md", "line": 1}]}',
    )
    assert not check(tmp_path, "REG-002")
    write(tmp_path, "tests/rules/FMT-001/fail/bom/expect.json", "{}")
    assert "expect.json" in check(tmp_path, "REG-002")[0]["message"]
    write(tmp_path, "tests/rules/FMT-001/fail/bom/expect.json", "{")
    assert check(tmp_path, "REG-002")
    write(tmp_path, "tests/rules/FMT-001/pass/ok/brain/memory/a.md", "\ufeff正文\n")
    assert len(check(tmp_path, "REG-002")) == 2


def test_missing_meta_rule_fixtures_are_not_exempt(tmp_path):
    meta = next(r for r in REGISTRY.raw["rules"] if r["id"] == "REG-003")
    setup(tmp_path, [fmt(), meta])
    fixtures(tmp_path)
    violations = check(tmp_path, "REG-002")
    assert len(violations) == 2
    assert all("REG-003" in v["message"] and "tests/rules/REG-003/" in v["message"] for v in violations)


def test_fixture_runner_uses_root_registry_and_only_tested_rule(tmp_path, monkeypatch):
    setup(tmp_path, [fmt()])
    fixtures(tmp_path)
    calls = []
    original = checks.run_lint

    def capture(root, registry, rule_ids):
        calls.append((root, registry.path, rule_ids))
        return original(root, registry, rule_ids=rule_ids)

    monkeypatch.setattr(checks, "run_lint", capture)
    assert not check(tmp_path, "REG-002")
    assert len(calls) == 2
    assert all(p == tmp_path / "registry/rules.yaml" and ids == ["FMT-001"] for _, p, ids in calls)


@pytest.mark.parametrize("rid", ["REG-001", "REG-002", "REG-003", "REG-004", "REG-005"])
def test_no_registry_is_silent(tmp_path, rid):
    write(tmp_path, "brain/skills/demo/SKILL.md", "ZZZ-999")
    assert not check(tmp_path, rid)


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "bad"},
        {"report": "bad"},
        {"fixtures": "bad"},
        {"check": "brainkit.checks.registry:REGISTRY"},
        {"paths": "brain/*.md"},
        {"paths": ["../secret"]},
        {"title": ""},
        {"skill": []},
        {"acceptance_test": "tests/acceptance/test_x.py::test_x"},
    ],
)
def test_invalid_registry_fields(tmp_path, overrides):
    setup(tmp_path, [fmt(**overrides)])
    violations = check(tmp_path, "REG-001")
    assert violations and all(v["line"] == 4 for v in violations)


def test_registry_yaml_shape_and_duplicates(tmp_path):
    rule = next(r for r in REGISTRY.rules if r.id == "REG-001")
    for text in ("{", "[]", "rules: wrong\n"):
        write(tmp_path, "registry/rules.yaml", text)
        assert checks.check_registry(Context(tmp_path, rule))
    setup(tmp_path, [fmt(), fmt()])
    assert any("重复" in v["message"] for v in check(tmp_path, "REG-001"))


def test_body_only_mentions_and_retired_rules(tmp_path):
    rule = fmt()
    rule["skill"] = "demo"
    setup(tmp_path, [rule])
    write(tmp_path, "brain/skills/demo/SKILL.md", "---\nname: demo\ndescription: FMT-001\n---\n正文\n")
    assert check(tmp_path, "REG-003")
    write(tmp_path, "brain/skills/demo/SKILL.md", "---\nname: demo\ndescription: ZZZ-999\n---\nFMT-001\n")
    assert not check(tmp_path, "REG-003")
    assert not check(tmp_path, "REG-004")
    rule["status"] = "retired"
    setup(tmp_path, [rule])
    assert not check(tmp_path, "REG-003")
    assert check(tmp_path, "REG-004")[0]["line"] == 4


@pytest.mark.parametrize(
    "name,description,valid",
    [
        ("demo", "文" * 1024, True),
        ("demo", "文" * 1025, False),
        ("Demo", "说明", False),
        ("demo", " ", False),
        ("demo", 12, False),
        ("demo", "说明", True),
    ],
)
def test_skill_format_boundaries(tmp_path, name, description, valid):
    write(
        tmp_path,
        "brain/skills/demo/SKILL.md",
        "---\n"
        + yaml.safe_dump({"name": name, "description": description}, allow_unicode=True)
        + "---\n正文\n",
    )
    rule = next(r for r in REGISTRY.rules if r.id == "SKL-001")
    assert (not check_skill_file(Context(tmp_path, rule))) == valid


def test_self_fixture_does_not_recurse(tmp_path):
    rule = next(r for r in REGISTRY.raw["rules"] if r["id"] == "REG-002").copy()
    rule["fixtures"] = "required"
    setup(tmp_path, [rule])
    write(tmp_path, "tests/rules/REG-002/pass/ok/a.md", "正文")
    assert any("递归" in v["message"] for v in check(tmp_path, "REG-002"))


def test_sorting_and_key_stability(tmp_path):
    setup(tmp_path, [fmt(severity="bad")])
    first = check(tmp_path, "REG-001")
    path = tmp_path / "registry/rules.yaml"
    path.write_bytes(b"\n\n" + path.read_bytes())
    second = check(tmp_path, "REG-001")
    assert first[0]["key"] == second[0]["key"]
    assert second[0]["line"] == first[0]["line"] + 2
    assert Rule.from_dict(fmt()).id == "FMT-001"
