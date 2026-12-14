"""单文件读取隔离。模拟拒绝访问时仍通过 SDK 工具分派检查返回值。"""

import asyncio
import json
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from brainkit.mcp import records, server
from tests.acceptance._util import record, record_path, write


def invoke(root, name, **args):
    result = asyncio.run(server.create_server(root).call_tool(name, args))
    assert not result.is_error
    return json.loads(result.content[0].text)


def search(root, **args):
    return invoke(root, "brain_search", **{"query": "测试", **args})


def get(root, id):
    return invoke(root, "brain_get", id=id)


def snapshot(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*.md") if p.is_file()}


def assert_partial(response, ids, **counts):
    assert response == {"results": response["results"], "partial": True, "diagnostics": counts}
    assert [row["id"] for row in response["results"]] == ids


@pytest.mark.parametrize("slug", ["a", "m", "z"])
@pytest.mark.parametrize("broken", [b"---\ntitle: [\n---\n", b"---\n- alone\n---\n", b"\xff"])
def test_bad_record_at_each_position(tmp_path, slug, broken, capsys):
    for good in ("b", "y"):
        write(tmp_path, record_path(good), record(good))
    write(tmp_path, record_path(slug), broken)
    before = snapshot(tmp_path)
    assert_partial(search(tmp_path), ["mem.b", "mem.y"], invalid=1)
    for good in ("b", "y"):
        assert get(tmp_path, f"mem.{good}")["body"].strip() == "正文内容。"
    assert record_path(slug) in capsys.readouterr().err
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("denied", [True, False])
def test_canonical_failure_precedes_alternate_id(tmp_path, monkeypatch, denied):
    canonical = write(tmp_path, record_path("foo"), record("foo") if denied else b"\xff")
    write(tmp_path, record_path("other"), record("foo"))
    before = snapshot(tmp_path)
    read = Path.read_bytes

    def guarded(path):
        if path == canonical:
            raise PermissionError("sensitive")
        return read(path)

    with monkeypatch.context() as patch:
        if denied:
            patch.setattr(Path, "read_bytes", guarded)
        with pytest.raises(ToolError, match="不可访问" if denied else "损坏") as failure:
            get(tmp_path, "mem.foo")
        assert "sensitive" not in str(failure.value)
        assert_partial(search(tmp_path), ["mem.foo"], **{"inaccessible" if denied else "invalid": 1})
    assert snapshot(tmp_path) == before


def test_actual_ids_and_uncertain_absence(tmp_path):
    path = write(tmp_path, record_path("alternate"), record("foo"))
    before = snapshot(tmp_path)
    assert get(tmp_path, "mem.foo")["path"] == record_path("alternate")
    with pytest.raises(ToolError, match="不存在"):
        get(tmp_path, "mem.absent")
    assert snapshot(tmp_path) == before
    write(tmp_path, record_path("other"), record("foo"))
    before = snapshot(tmp_path)
    with pytest.raises(ToolError, match="不唯一"):
        get(tmp_path, "mem.foo")
    assert snapshot(tmp_path) == before
    path.write_bytes(b"---\ntitle: [\n---\nid: mem.absent\n")
    before = snapshot(tmp_path)
    with pytest.raises(ToolError, match="查找不完整"):
        get(tmp_path, "mem.absent")
    assert get(tmp_path, "mem.foo")["path"] == record_path("other")
    assert_partial(search(tmp_path), ["mem.foo"], invalid=1)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("healthy_directory", [True, False])
def test_denied_directory(tmp_path, monkeypatch, healthy_directory):
    hidden = write(tmp_path, record_path("hidden"), record("hidden"))
    if healthy_directory:
        write(tmp_path, record_path("other", "knowledge"), record("other", "knowledge"))
    before = snapshot(tmp_path)
    iterdir = Path.iterdir

    def list_entries(path):
        if path == hidden.parent:
            raise PermissionError("sensitive")
        return iterdir(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "iterdir", list_entries)
        if healthy_directory:
            assert_partial(search(tmp_path), ["kno.other"], directory=1)
            assert get(tmp_path, "kno.other")["id"] == "kno.other"
            with pytest.raises(ToolError, match="无法确认"):
                get(tmp_path, "mem.hidden")
        else:
            for operation in (lambda: search(tmp_path), lambda: get(tmp_path, "mem.hidden")):
                with pytest.raises(ToolError, match="读取域不可用"):
                    operation()
    assert snapshot(tmp_path) == before


def test_file_disappears_after_enumeration(tmp_path, monkeypatch):
    missing = write(tmp_path, record_path("missing"), record("missing"))
    other = write(tmp_path, record_path("other"), record("other"))
    before = snapshot(tmp_path)
    moved = tmp_path / "moved.md"
    read = Path.read_bytes

    def move_before_read(path):
        if path == missing:
            path.rename(moved)
        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", move_before_read)
        assert_partial(search(tmp_path), ["mem.other"], inaccessible=1)
    assert not missing.exists()
    assert moved.read_bytes() == before[missing.relative_to(tmp_path)]
    assert other.read_bytes() == before[other.relative_to(tmp_path)]


def test_outside_record_link_is_not_read(tmp_path):
    root = tmp_path / "repo"
    inside = write(root, record_path("good"), record("good"))
    outside = write(tmp_path, "private.md", record("private"))
    link = inside.with_name("private.md")
    link.symlink_to(outside)
    before = snapshot(tmp_path)
    assert_partial(search(root), ["mem.good"], unsafe_path=1)
    with pytest.raises(ToolError, match="路径安全"):
        get(root, "mem.private")
    assert link.is_symlink() and snapshot(tmp_path) == before


def test_missing_empty_and_invalid_root(tmp_path):
    assert search(tmp_path) == {"results": []}
    (tmp_path / "brain/memory").mkdir(parents=True)
    assert search(tmp_path) == {"results": []}
    with pytest.raises(ToolError, match="不存在"):
        get(tmp_path, "mem.absent")
    with pytest.raises(ToolError, match="根目录不可用|读取域不可用"):
        search(tmp_path / "gone")
    assert snapshot(tmp_path) == {}


def test_projection_and_t02_filters(tmp_path):
    for key in ("title", "id", "type", "status"):
        write(tmp_path, record_path(key), record(key, **{key: ["bad"]}))
    for slug, fields in (
        ("old", {"status": "deprecated"}),
        ("draft", {"status": "draft"}),
        ("recent", {"projects": ["prj.p"], "tags": ["marker"]}),
        ("legacy", {"projects": "prj.p", "tags": "marker", "updated": {"bad": 1}}),
    ):
        write(tmp_path, record_path(slug), record(slug, **fields))
    before = snapshot(tmp_path)
    result = search(tmp_path)
    assert_partial(result, ["mem.draft", "mem.recent", "mem.legacy"], invalid=4)
    assert result["results"][2]["updated"] is None
    active_only = search(tmp_path, include_drafts=False)
    assert_partial(active_only, ["mem.recent", "mem.legacy"], invalid=4)
    assert active_only["results"][1]["updated"] is None
    assert_partial(search(tmp_path, query="marker", project="prj.p"), ["mem.recent"], invalid=4)
    assert_partial(search(tmp_path, query="测试", include_drafts=True, limit=1), ["mem.draft"], invalid=4)
    assert_partial(search(tmp_path, type="knowledge"), [], invalid=4)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("value", ["!!bool typo", "!!timestamp nope", "!!int ''"])
def test_yaml_scalar_constructor_failure(tmp_path, value):
    write(tmp_path, record_path("bad"), f"---\nfield: {value}\n---\n")
    before = snapshot(tmp_path)
    assert_partial(search(tmp_path), [], invalid=1)
    with pytest.raises(ToolError, match="损坏"):
        get(tmp_path, "mem.bad")
    assert snapshot(tmp_path) == before


def test_non_json_frontmatter_only_affects_requested_get(tmp_path):
    write(tmp_path, record_path("good"), record("good"))
    write(tmp_path, record_path("odd"), record("odd", extra=b"\xff"))
    before = snapshot(tmp_path)
    assert get(tmp_path, "mem.good")["frontmatter"]["id"] == "mem.good"
    with pytest.raises(ToolError, match="JSON"):
        get(tmp_path, "mem.odd")
    assert "partial" not in search(tmp_path)
    assert snapshot(tmp_path) == before


def test_blank_query_before_scan_and_unexpected_bug(tmp_path, monkeypatch):
    def unexpected(*_):
        raise AssertionError("unexpected")

    write(tmp_path, record_path("good"), record("good"))
    before = snapshot(tmp_path)
    monkeypatch.setattr(records, "parse_document", unexpected)
    with pytest.raises(ToolError, match="非空白"):
        search(tmp_path, query=" \t\n")
    with pytest.raises(AssertionError, match="unexpected"):
        list(records.scan(tmp_path))
    assert snapshot(tmp_path) == before


def test_read_tolerance_is_opt_in_for_get_record(tmp_path):
    write(tmp_path, record_path("good"), record("good", status="draft"))
    path, doc = records.get_record(tmp_path, "mem.good")
    assert path == record_path("good") and doc.data["status"] == "draft"
    write(tmp_path, record_path("bad"), b"\xff")
    before = snapshot(tmp_path)
    assert get(tmp_path, "mem.good")["path"] == path
    with pytest.raises(records.ReadError, match="查找不完整"):
        records.get_record(tmp_path, "mem.good")
    assert snapshot(tmp_path) == before


def test_unusable_canonical_id_cannot_be_shadowed(tmp_path):
    write(tmp_path, record_path("good"), record("good", id=[]))
    write(tmp_path, record_path("alias"), record("good"))
    before = snapshot(tmp_path)
    assert_partial(search(tmp_path), ["mem.good"], invalid=1)
    with pytest.raises(ToolError, match="损坏"):
        get(tmp_path, "mem.good")
    assert snapshot(tmp_path) == before
