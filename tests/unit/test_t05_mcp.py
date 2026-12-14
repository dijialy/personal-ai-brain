"""以 MCP 2.x 客户端验证服务，并覆盖人工升级边界。"""

import asyncio
import io
import json
import sys
from datetime import date

import pytest

from brainkit.frontmatter import parse_document
from brainkit.mcp import promote, server
from brainkit.mcp.records import resolve_root, target, validate
from tests.acceptance._util import cli_env, mini_registry, record, record_path, write

TEA = {
    "type": "memory",
    "slug": "tea",
    "title": "喝茶偏好",
    "body": "喜欢乌龙茶，不加糖。",
    "source": [{"kind": "human", "ref": "单元测试"}],
}


def call(root, name, args):
    """通过真实 MCP SDK 工具分派直接调用，将 ToolError 转为与协议层一致的 CallToolResult。"""
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import CallToolResult, TextContent

    try:
        return asyncio.run(server.create_server(root).call_tool(name, args))
    except ToolError as exc:
        return CallToolResult(content=[TextContent(type="text", text=str(exc))], is_error=True)


def call_stdio(root, name, args):
    """通过真实独立 stdio 子进程调用，验证跨会话协议传输。"""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def run():
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "brainkit", "mcp", "--root", str(root)], env=cli_env()
        )
        async with stdio_client(params) as (read, send), ClientSession(read, send) as session:
            await session.initialize()
            return await session.call_tool(name, args)

    return asyncio.run(run())


def ok(result):
    assert not result.is_error, result.content
    data = json.loads(result.content[0].text)
    assert isinstance(data, dict)
    return data


@pytest.fixture
def root(tmp_path):
    mini_registry(tmp_path, "REC-", "FMT-")
    return tmp_path


def test_stdio_separate_sessions_draft_and_get(root):
    assert ok(call_stdio(root, "brain_propose", {**TEA, "status": "active"})) == {
        "id": "mem.tea",
        "path": "brain/memory/tea.md",
    }
    payload = (root / record_path("tea")).read_bytes()
    assert not payload.startswith(b"\xef\xbb\xbf") and b"\r" not in payload
    doc = parse_document(payload.decode("utf-8"))
    assert list(doc.data) == [
        "id",
        "type",
        "title",
        "status",
        "created",
        "updated",
        "confidence",
        "source",
        "projects",
        "tags",
    ]
    assert doc.data["status"] == "draft" and doc.data["confidence"] == "unverified"
    assert doc.data["created"] == doc.data["updated"] == date.today().isoformat()
    assert ok(call_stdio(root, "brain_search", {"query": "乌龙", "include_drafts": False}))["results"] == []
    rows = ok(call_stdio(root, "brain_search", {"query": "乌龙"}))["results"]
    assert [r["id"] for r in rows] == ["mem.tea"] and rows[0]["status"] == "draft" and "乌龙" in rows[0]["snippet"]
    assert ok(call_stdio(root, "brain_get", {"id": "mem.tea"}))["frontmatter"] == doc.data
    assert "乌龙" in ok(call_stdio(root, "brain_get", {"id": "mem.tea"}))["body"]
    duplicate = call_stdio(root, "brain_propose", TEA)
    assert duplicate.is_error and (root / record_path("tea")).read_bytes() == payload
    assert call_stdio(root, "brain_get", {"id": "mem.absent"}).is_error


@pytest.mark.parametrize(
    "fields,rule",
    [
        ({"title": "长" * 121}, "REC-003"),
        ({"body": "  "}, "REC-010"),
        ({"source": []}, "REC-002"),
        ({"source": [{"kind": "record", "ref": "mem.absent"}]}, "REC-008"),
        ({"type": "experience"}, "REC-002"),
        ({"type": "project"}, "REC-002"),
        ({"projects": ["prj.absent"]}, "REC-008"),
        ({"slug": "../escape"}, "REC-004"),
    ],
)
def test_rejected_proposal_never_writes(root, fields, rule):
    result = call(root, "brain_propose", {**TEA, **fields})
    assert result.is_error and rule in result.content[0].text
    assert not (root / "brain").exists()


def test_existing_records_participate_in_validation(root):
    write(root, record_path("project", "project"), record("project", "project"))
    write(root, record_path("source"), record("source"))
    proposal = {**TEA, "projects": ["prj.project"], "source": [{"kind": "record", "ref": "mem.source"}]}
    assert ok(call(root, "brain_propose", proposal))["id"] == "mem.tea"
    # T03-B：无关历史文件上已有的重复 ID 不阻断新合法记录写入。
    write(root, record_path("duplicate"), record("duplicate", id="mem.tea"))
    assert ok(call(root, "brain_propose", {**TEA, "slug": "next"}))["id"] == "mem.next"
    # 但候选自身与已有任意记录（含非规范路径）的 ID 冲突仍被 REC-005 精确阻断且不写盘。
    write(root, record_path("alias"), record("alias", id="mem.taken"))
    result = call(root, "brain_propose", {**TEA, "slug": "taken"})
    assert result.is_error and "REC-005" in result.content[0].text
    assert not (root / record_path("taken")).exists()


def test_search_order_filters_and_unicode(root):
    write(root, record_path("p", "project"), record("p", "project"))
    for slug, fields in [
        ("z", {"title": "茶", "updated": "2026-12-01"}),
        ("b", {"title": "茶", "projects": ["prj.p"]}),
        ("a", {"title": "茶"}),
        ("new", {"title": "无标题命中", "updated": "2026-12-03"}),
        ("old", {"title": "茶", "status": "deprecated", "deprecated_reason": "过时"}),
    ]:
        write(root, record_path(slug), record(slug, body="乌龙茶 ABC Straße", **fields))
    query = lambda **args: ok(call(root, "brain_search", {"query": "茶", **args}))["results"]
    rows = query()
    assert [r["id"] for r in rows] == ["mem.a", "mem.b", "mem.z", "mem.new"]
    assert [r["id"] for r in query(project="prj.p")] == ["mem.b"]
    assert query(type="knowledge") == []
    assert len(query(limit=1)) == 1
    rows = ok(call(root, "brain_search", {"query": "abc STRASSE"}))["results"]
    assert len(rows) == 4 and all(len(r["snippet"]) <= 160 for r in rows)
    assert call(root, "brain_search", {"query": "茶", "limit": 0}).is_error
    for i in range(52):
        write(root, record_path(f"r-{i}"), record(f"r-{i}", body="茶"))
    assert len(query(limit=100)) == 50


class Terminal(io.StringIO):
    def isatty(self):
        return True


@pytest.mark.parametrize("confirmation,exit_code", [("y\n", 0), ("Y\n", 0), ("n\n", 2), ("mem.tea\n", 2), ("", 2)])
def test_promote_interactive_confirmation(root, monkeypatch, confirmation, exit_code):
    path = write(root, record_path("tea"), record("tea", status="draft"))
    before = path.read_bytes()
    monkeypatch.setattr(sys, "stdin", Terminal(confirmation))
    assert promote.main(["mem.tea", "--root", str(root)]) == exit_code
    if exit_code:
        assert path.read_bytes() == before
    else:
        doc = parse_document(path.read_bytes().decode("utf-8"))
        assert doc.data["status"] == "active"
        assert doc.data["updated"] == date.today().isoformat()
        assert doc.body == parse_document(before.decode("utf-8")).body


def test_promote_rejects_invalid_active_and_non_tty(root, monkeypatch):
    path = write(root, record_path("tea"), record("tea", status="draft", title=""))
    before = path.read_bytes()
    monkeypatch.setattr(sys, "stdin", Terminal("y\n"))
    assert promote.main(["mem.tea", "--root", str(root)]) == 2
    assert path.read_bytes() == before
    path.write_bytes(record("tea", status="active").encode("utf-8"))
    before = path.read_bytes()
    assert promote.main(["mem.tea", "--root", str(root)]) == 2
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    assert promote.main(["mem.tea", "--root", str(root)]) == 2
    assert path.read_bytes() == before


def test_resolve_root_and_target(root, monkeypatch):
    write(root, "brain.toml", "")
    child = root / "subdir"
    child.mkdir()
    monkeypatch.chdir(child)
    assert resolve_root() == root
    assert target("project", "a") == ("prj.a", "brain/projects/a.md")


def test_validation_does_not_use_baseline(root):
    content = record("tea", title="").encode("utf-8")
    with pytest.raises(ValueError, match="REC-002"):
        validate(root, record_path("tea"), content)
    assert not (root / "brain").exists()


def test_search_and_get_ignore_non_record_documents(root):
    write(root, "brain/rules/global/example.md", "全局规则片段，不是记录。\n")
    write(root, "brain/skills/example/SKILL.md", "技能文档，不是记录。\n")
    write(root, record_path("tea"), record("tea", title="喝茶偏好"))
    rows = ok(call(root, "brain_search", {"query": "喝茶"}))["results"]
    assert [row["id"] for row in rows] == ["mem.tea"]
    assert ok(call(root, "brain_get", {"id": "mem.tea"}))["id"] == "mem.tea"


@pytest.mark.parametrize("query", ["", "   ", "\t\t", " \r\n\t\u3000"])
def test_blank_search_is_tool_error_even_with_active_records(root, query):
    write(root, record_path("visible"), record("visible"))
    result = call(root, "brain_search", {"query": query})
    assert result.is_error
    assert "query" in result.content[0].text and "空白" in result.content[0].text
    assert "mem.visible" not in result.content[0].text


def test_legacy_search_lists_are_ignored_as_a_whole_without_rewriting(root):
    fields = {
        "absent": {},
        "null": {"projects": None, "tags": None},
        "scalar": {"projects": "prj.exact", "tags": "marker"},
        "mapping": {"projects": {"prj.exact": True}, "tags": {"marker": True}},
        "mixed": {"projects": ["prj.exact", 7], "tags": ["marker", None]},
        "bad-items": {"projects": ["prj.exact", "mem.bad"], "tags": ["marker", " "]},
        "good": {"projects": ["prj.exact"], "tags": ["marker"]},
        "only-tags": {"projects": None, "tags": ["marker"]},
        "only-project": {"projects": ["prj.exact"], "tags": None},
    }
    originals = {}
    for slug, optional in fields.items():
        path = write(root, record_path(slug), record(slug, body="common text", **optional))
        originals[path] = path.read_bytes()

    def ids(**args):
        rows = ok(call(root, "brain_search", args))["results"]
        return [row["id"] for row in rows]

    assert ids(query="common") == sorted(f"mem.{slug}" for slug in fields)
    assert ids(query="common", project="prj.exact") == ["mem.good", "mem.only-project"]
    assert ids(query="marker") == ["mem.good", "mem.only-tags"]
    assert {p: p.read_bytes() for p in originals} == originals


def test_search_degrades_invalid_dates_with_stable_id_and_title_priority(root):
    from tests.acceptance._util import REMOVE

    for slug, updated in [
        ("old", "0001-01-01"),
        ("leap", "2024-02-29"),
        ("recent", "2026-12-01"),
        ("z-missing", REMOVE),
        ("d-null", None),
        ("a-type", []),
        ("b-bad", "2026-02-30"),
        ("c-compact", "20261201"),
    ]:
        write(root, record_path(slug), record(slug, title="needle", created="0001-01-01", updated=updated))
    write(root, record_path("body"), record("body", body="needle", updated="2099-01-01"))
    rows = ok(call(root, "brain_search", {"query": "needle"}))["results"]
    assert [(r["id"], r["updated"]) for r in rows] == [
        ("mem.recent", "2026-12-01"),
        ("mem.leap", "2024-02-29"),
        ("mem.old", "0001-01-01"),
        ("mem.a-type", None),
        ("mem.b-bad", None),
        ("mem.c-compact", None),
        ("mem.d-null", None),
        ("mem.z-missing", None),
        ("mem.body", "2099-01-01"),
    ]


@pytest.mark.parametrize("invalid", [{"projects": None}, {"tags": None}, {"tags": [" "]}])
def test_invalid_optional_proposal_preserves_existing_data(root, invalid):
    existing = write(root, record_path("active"), record("active"))
    before = existing.read_bytes()
    result = call(root, "brain_propose", {**TEA, **invalid})
    assert result.is_error and next(iter(invalid)) in result.content[0].text
    assert list((root / "brain/memory").iterdir()) == [existing]
    assert existing.read_bytes() == before
