"""逐条验证规则样例及规格中容易重复报告的边界。"""

import importlib
from datetime import date, datetime
from pathlib import Path

import pytest

from brainkit.api import Context, Rule
from tests.acceptance._util import REMOVE, record, record_path, registry_rules, run_rule, write

RULES = [f"REC-{i:03d}" for i in range(1, 11)]
FIXTURES = Path(__file__).resolve().parents[1] / "rules"


@pytest.mark.parametrize("rid", RULES)
def test_fixtures(rid):
    for outcome in ("pass", "fail"):
        cases = sorted((FIXTURES / rid / outcome).iterdir())
        assert cases
        for case in cases:
            assert bool(run_rule(case, rid)) == (outcome == "fail"), str(case)


@pytest.mark.parametrize("value", [None, "", "  ", []])
def test_empty_required_only_reports_missing(tmp_path, value):
    write(tmp_path, record_path("x"), record("x", title=value))
    assert [v.key for v in run_rule(tmp_path, "REC-002")] == ["title"]
    assert run_rule(tmp_path, "REC-003") == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", 1),
        ("type", []),
        ("type", {"bad": True}),
        ("status", False),
        ("confidence", "maybe"),
        ("created", "2026-02-30"),
        ("created", datetime(2026, 12, 1)),
        ("updated", "20261202"),
        ("source", "human"),
        ("source", [None]),
        ("source", [{"kind": [], "ref": "x"}]),
        ("source", [{"kind": "human", "ref": ""}]),
        ("source", [{"kind": "human", "ref": "x", "extra": 1}]),
        ("projects", ["mem.x"]),
        ("projects", "prj.x"),
        ("tags", [1]),
        ("supersedes", [False]),
        ("superseded_by", 1),
        ("deprecated_reason", True),
        ("applies_when", 2),
        ("root", "relative/path"),
    ],
)
def test_invalid_field_values(tmp_path, field, value):
    write(tmp_path, record_path("x"), record("x", **{field: value}))
    expected = [] if value == [] else [field]
    assert [v.key for v in run_rule(tmp_path, "REC-003")] == expected


def test_dates_accept_yaml_dates_and_skip_invalid(tmp_path):
    write(tmp_path, record_path("x"), record("x", created=date(2026, 12, 1), updated=date(2026, 12, 2)))
    assert run_rule(tmp_path, "REC-003") == []
    assert run_rule(tmp_path, "REC-006") == []
    write(tmp_path, record_path("x"), record("x", created="bad"))
    assert [v.key for v in run_rule(tmp_path, "REC-003")] == ["created"]
    assert run_rule(tmp_path, "REC-006") == []


@pytest.mark.parametrize("slug,valid", [("a" * 64, True), ("a" * 65, False), ("a--b", False)])
def test_slug_boundaries(tmp_path, slug, valid):
    write(tmp_path, record_path(slug), record(slug))
    assert bool(run_rule(tmp_path, "REC-004")) != valid


@pytest.mark.parametrize("root", ["E:/Brain", "E:\\Brain", "/srv/brain", "\\\\server\\share\\brain"])
def test_absolute_project_root(tmp_path, root):
    write(tmp_path, record_path("x", "project"), record("x", "project", root=root))
    assert run_rule(tmp_path, "REC-003") == []


def test_project_root_required(tmp_path):
    write(tmp_path, record_path("x", "project"), record("x", "project", root=REMOVE))
    [hit] = run_rule(tmp_path, "REC-002")
    assert (hit.key, hit.line) == ("root", 1)


def test_cross_file_checks_use_entire_brain(tmp_path):
    write(tmp_path, record_path("x"), record("x", projects=["prj.p"], supersedes=["mem.y"]))
    write(tmp_path, "brain/archive/nested/y.md", record("y", id="mem.x"))
    write(tmp_path, record_path("p", "project"), record("p", "project"))
    [hit] = run_rule(tmp_path, "REC-005")
    assert (hit.path, hit.key) == (record_path("x"), "mem.x")
    assert [v.key for v in run_rule(tmp_path, "REC-008")] == ["supersedes:mem.y"]


def test_duplicate_ids_report_every_occurrence(tmp_path):
    for slug in ("a", "b", "c"):
        write(tmp_path, record_path(slug), record(slug, id="mem.a"))
    hits = run_rule(tmp_path, "REC-005")
    assert [v.path for v in hits] == [record_path(slug) for slug in ("a", "b", "c")]
    assert {v.key for v in hits} == {"mem.a"}


def test_all_reference_fields_and_lines(tmp_path):
    text = record(
        "x",
        status="deprecated",
        projects=["prj.missing"],
        supersedes=["mem.old"],
        superseded_by="mem.new",
        source=[{"kind": "record", "ref": "kno.missing"}],
    )
    write(tmp_path, record_path("x"), text)
    hits = run_rule(tmp_path, "REC-008")
    assert {v.key for v in hits} == {
        "projects:prj.missing",
        "supersedes:mem.old",
        "superseded_by:mem.new",
        "source:kno.missing",
    }
    for hit in hits:
        field = hit.key.split(":")[0]
        assert text.splitlines()[hit.line - 1].startswith(field + ":")


def test_deprecation_reason_and_presence(tmp_path):
    write(tmp_path, record_path("x"), record("x", status="deprecated", deprecated_reason="已过时"))
    assert run_rule(tmp_path, "REC-007") == []
    write(tmp_path, record_path("x"), record("x", superseded_by=""))
    assert [v.key for v in run_rule(tmp_path, "REC-007")] == ["deprecation"]


@pytest.mark.parametrize("text", ["正文", "---\n- x\n---\n", "---\nx: [\n---\n", "---\na: b\n"])
def test_unparsed_records_skip_every_other_rule(tmp_path, text):
    write(tmp_path, record_path("x"), text)
    assert run_rule(tmp_path, "REC-001")
    for rid in RULES[1:]:
        assert run_rule(tmp_path, rid) == []


def test_unknown_non_string_key_and_extensions(tmp_path):
    text = record("x", **{"x-any": {"nested": [False]}, "typo": "x"})
    write(tmp_path, record_path("x"), text.replace("typo: x", "42: x"))
    [hit] = run_rule(tmp_path, "REC-009")
    assert hit.key == "42"


@pytest.mark.parametrize("rid", RULES)
def test_checks_return_sorted_without_runner(tmp_path, rid):
    for slug in ("z", "a"):
        write(
            tmp_path,
            record_path(slug),
            record(
                slug,
                id="mem.same",
                title=REMOVE,
                status="bad",
                updated="2026-11-30",
                superseded_by="mem.missing",
                typo="x",
                body="",
            ),
        )
    spec = next(r for r in registry_rules(rid) if r["id"] == rid)
    rule = Rule.from_dict(spec)
    module, name = rule.check.split(":")
    hits = list(getattr(importlib.import_module(module), name)(Context(tmp_path, rule)))
    assert hits == sorted(hits, key=lambda v: v.sort_key())


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"projects": [], "tags": [], "supersedes": []},
        {"projects": ["prj.p"], "tags": ["中文"], "supersedes": ["mem.old"], "deprecated_reason": ""},
    ],
)
def test_valid_optional_record_fields(tmp_path, fields):
    write(tmp_path, record_path("x"), record("x", **fields))
    assert run_rule(tmp_path, "REC-002") == []
    assert run_rule(tmp_path, "REC-003") == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("projects", None),
        ("tags", None),
        ("projects", ""),
        ("tags", "marker"),
        ("deprecated_reason", []),
        ("root", []),
        ("supersedes", None),
        ("applies_when", None),
        ("projects", ["prj.p", 1]),
        ("tags", ["valid", None]),
    ],
)
def test_present_invalid_optional_field_reports_only_rec003(tmp_path, field, value):
    write(tmp_path, record_path("x"), record("x", **{field: value}))
    assert run_rule(tmp_path, "REC-002") == []
    assert [v.key for v in run_rule(tmp_path, "REC-003")] == [field]


@pytest.mark.parametrize("type_,field", [("project", "root"), ("experience", "applies_when")])
@pytest.mark.parametrize("value", [REMOVE, None, " ", []])
def test_conditionally_required_empty_field_reports_only_rec002(tmp_path, type_, field, value):
    write(tmp_path, record_path("x", type_), record("x", type_, **{field: value}))
    assert [v.key for v in run_rule(tmp_path, "REC-002")] == [field]
    assert run_rule(tmp_path, "REC-003") == []
