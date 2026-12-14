"""T02 验收：记录规则 REC-001..010（AC3）。

直接通过 api.Context 调检查函数（_util.run_rule），不依赖运行器；规格见 docs/spec/01-records.md。
"""

from __future__ import annotations

import pytest

from tests.acceptance._util import REMOVE, record, record_path, run_rule, write

ALL_REC = [f"REC-{i:03d}" for i in range(1, 11)]


def fired(root):
    return {rid: run_rule(root, rid) for rid in ALL_REC}


def assert_clean(root):
    bad = {rid: vs for rid, vs in fired(root).items() if vs}
    assert bad == {}, bad


def test_valid_records_of_every_type_pass(tmp_path):
    write(tmp_path, record_path("tea"), record("tea", tags=["preference"], **{"x-note": "扩展字段允许"}))
    write(tmp_path, record_path("py311", "knowledge"), record("py311", "knowledge", confidence="unverified"))
    write(tmp_path, record_path("no-sleep", "experience"), record("no-sleep", "experience"))
    write(tmp_path, record_path("brain", "project"), record("brain", "project"))
    write(
        tmp_path,
        record_path("old", "knowledge"),
        record("old", "knowledge", status="deprecated", superseded_by="kno.py311", projects=["prj.brain"]),
    )
    write(
        tmp_path,
        record_path("cite", "knowledge"),
        record("cite", "knowledge", source=[{"kind": "record", "ref": "kno.py311"}]),
    )
    assert_clean(tmp_path)


CASES = [
    # (用例名, 文件内容生成器, 期望触发的规则, 期望的指纹键)
    ("no-frontmatter", lambda: "只有正文\n", "REC-001", "frontmatter"),
    ("frontmatter-not-mapping", lambda: "---\n- a\n- b\n---\n\n正文\n", "REC-001", "frontmatter"),
    ("missing-title", lambda: record("x", title=REMOVE), "REC-002", "title"),
    ("empty-source", lambda: record("x", source=[]), "REC-002", "source"),
    (
        "experience-needs-applies-when",
        lambda: record("x", "experience", applies_when=REMOVE),
        "REC-002",
        "applies_when",
    ),
    ("bad-status", lambda: record("x", status="done"), "REC-003", "status"),
    ("bad-date", lambda: record("x", created="2026/12/01"), "REC-003", "created"),
    ("bad-source-item", lambda: record("x", source=[{"kind": "rumor", "ref": "听说"}]), "REC-003", "source"),
    ("title-too-long", lambda: record("x", title="长" * 121), "REC-003", "title"),
    ("prefix-mismatch", lambda: record("x", id="kno.x"), "REC-004", "id"),
    ("slug-not-filename", lambda: record("x", id="mem.y"), "REC-004", "id"),
    ("bad-slug", lambda: record("x", id="mem.Bad_Slug"), "REC-004", "id"),
    (
        "updated-before-created",
        lambda: record("x", created="2026-12-02", updated="2026-12-01"),
        "REC-006",
        "dates",
    ),
    ("deprecated-without-reason", lambda: record("x", status="deprecated"), "REC-007", "deprecation"),
    ("superseded-but-active", lambda: record("x", superseded_by="mem.x"), "REC-007", "deprecation"),
    ("dangling-project", lambda: record("x", projects=["prj.nowhere"]), "REC-008", "projects:prj.nowhere"),
    ("unknown-field", lambda: record("x", foo="bar"), "REC-009", "foo"),
    ("empty-body", lambda: record("x", body="\n  \n"), "REC-010", "body"),
]


@pytest.mark.parametrize("name,make,rule,key", CASES, ids=[c[0] for c in CASES])
def test_each_rule_fires(tmp_path, name, make, rule, key):
    type_ = "experience" if name.startswith("experience") else "memory"
    write(tmp_path, record_path("x", type_), make())
    hits = run_rule(tmp_path, rule)
    assert hits, f"{rule} 应该触发"
    assert any(v.key == key for v in hits), [v.key for v in hits]
    v = hits[0]
    assert v.rule == rule and v.path == record_path("x", type_) and v.message


def test_wrong_directory_for_type(tmp_path):
    write(tmp_path, "brain/memory/x.md", record("x", "knowledge"))
    assert any(v.key == "id" for v in run_rule(tmp_path, "REC-004"))


def test_duplicate_ids_reported(tmp_path):
    write(tmp_path, "brain/memory/a.md", record("a"))
    write(tmp_path, "brain/memory/b.md", record("b", id="mem.a"))
    hits = run_rule(tmp_path, "REC-005")
    assert {v.key for v in hits} == {"mem.a"}
    assert "brain/memory/b.md" in {v.path for v in hits}


def test_line_numbers_point_at_field(tmp_path):
    text = record("x", status="done")
    write(tmp_path, record_path("x"), text)
    expected = next(i for i, line in enumerate(text.split("\n"), 1) if line.startswith("status:"))
    [v] = run_rule(tmp_path, "REC-003")
    assert v.line == expected


def test_missing_field_reports_line_one(tmp_path):
    write(tmp_path, record_path("x"), record("x", title=REMOVE))
    [v] = run_rule(tmp_path, "REC-002")
    assert v.line == 1 and v.col == 1


def test_broken_frontmatter_does_not_crash_other_rules(tmp_path):
    write(tmp_path, record_path("x"), "---\ntitle: [unclosed\n---\n\n正文\n")
    results = fired(tmp_path)
    assert results["REC-001"]
    assert all(not vs for rid, vs in results.items() if rid != "REC-001"), results


def test_crlf_and_bom_do_not_break_record_rules(tmp_path):
    text = record("x").replace("\n", "\r\n")
    write(tmp_path, record_path("x"), b"\xef\xbb\xbf" + text.encode("utf-8"))
    assert_clean(tmp_path)  # 编码问题只由 FMT-001 报告
