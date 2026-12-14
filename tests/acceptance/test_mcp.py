"""T05 验收：MCP 服务与 promote（AC1）。规格见 docs/spec/05-mcp.md。

每次调用都新开一个服务进程，模拟“另一个客户端的另一个会话”。
"""

from __future__ import annotations

import asyncio
import json
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.acceptance._util import cli_env, mini_registry, record, record_path, run_cli, write


def call(root, tool, args):
    async def main():
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "brainkit", "mcp", "--root", str(root)], env=cli_env()
        )
        async with stdio_client(params) as (read, write_), ClientSession(read, write_) as session:
            await session.initialize()
            return await session.call_tool(tool, args)

    return asyncio.run(main())


def ok(result):
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


def error_text(result):
    assert result.is_error, result.content
    return " ".join(getattr(c, "text", "") for c in result.content)


def make_root(tmp_path):
    mini_registry(tmp_path, "REC-", "FMT-")
    return tmp_path


TEA = {
    "type": "memory",
    "slug": "likes-tea",
    "title": "喜欢喝茶",
    "body": "用户喜欢乌龙茶，不加糖。",
    "source": [{"kind": "human", "ref": "验收测试"}],
}


def test_propose_then_read_from_another_session(tmp_path):
    """AC1"""
    root = make_root(tmp_path)
    out = ok(call(root, "brain_propose", TEA))
    assert out["id"] == "mem.likes-tea"
    text = (root / record_path("likes-tea")).read_text(encoding="utf-8")
    assert "status: draft" in text

    found = ok(call(root, "brain_search", {"query": "乌龙"}))["results"]
    assert [r["id"] for r in found] == ["mem.likes-tea"]
    assert found[0]["status"] == "draft" and "乌龙" in found[0]["snippet"]
    assert ok(call(root, "brain_search", {"query": "乌龙", "include_drafts": False}))["results"] == []

    got = ok(call(root, "brain_get", {"id": "mem.likes-tea"}))
    assert "乌龙茶" in got["body"] and got["frontmatter"]["status"] == "draft"


def test_written_record_passes_lint_rules(tmp_path):
    root = make_root(tmp_path)
    ok(call(root, "brain_propose", {**TEA, "type": "experience", "slug": "x", "applies_when": "测试时"}))
    r = run_cli("lint", "--root", root)
    assert r.returncode == 0, r.stdout + r.stderr


def test_invalid_proposal_returns_rule_ids_and_writes_nothing(tmp_path):
    root = make_root(tmp_path)
    msg = error_text(call(root, "brain_propose", {**TEA, "title": "长" * 130}))
    assert "REC-003" in msg
    assert not (root / record_path("likes-tea")).exists()


def test_existing_slug_is_rejected(tmp_path):
    root = make_root(tmp_path)
    ok(call(root, "brain_propose", TEA))
    before = (root / record_path("likes-tea")).read_bytes()
    error_text(call(root, "brain_propose", {**TEA, "title": "改个标题"}))
    assert (root / record_path("likes-tea")).read_bytes() == before


def test_search_filters(tmp_path):
    root = make_root(tmp_path)
    write(root, record_path("brain", "project"), record("brain", "project", body="Brain 项目\n"))
    write(root, record_path("a"), record("a", title="喝茶偏好", projects=["prj.brain"]))
    write(root, record_path("b", "knowledge"), record("b", "knowledge", title="茶的知识"))
    write(
        root,
        record_path("old"),
        record("old", title="旧的茶偏好", status="deprecated", deprecated_reason="过时"),
    )

    ids = lambda res: [r["id"] for r in ok(res)["results"]]
    assert set(ids(call(root, "brain_search", {"query": "茶", "include_drafts": True}))) == {"mem.a", "kno.b"}
    assert ids(call(root, "brain_search", {"query": "茶", "type": "knowledge"})) == ["kno.b"]
    assert ids(call(root, "brain_search", {"query": "茶", "project": "prj.brain"})) == ["mem.a"]
    assert ids(call(root, "brain_search", {"query": "喝茶 偏好"})) == ["mem.a"]  # 多个词都要命中
    assert (
        ids(call(root, "brain_search", {"query": "茶", "limit": 1}))
        and len(ids(call(root, "brain_search", {"query": "茶", "limit": 1}))) == 1
    )


def test_get_missing_id_is_an_error(tmp_path):
    root = make_root(tmp_path)
    error_text(call(root, "brain_get", {"id": "mem.nothing"}))


def test_promote_requires_interactive_terminal(tmp_path):
    root = make_root(tmp_path)
    write(root, record_path("a"), record("a", status="draft"))
    r = run_cli("promote", "mem.a", "--root", root, input="mem.a\n")
    assert r.returncode == 2
    assert "尚未实现" not in r.stderr and r.stderr.strip()
    assert "status: draft" in (root / record_path("a")).read_text(encoding="utf-8")
