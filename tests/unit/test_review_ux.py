"""Phase 2 (charter-review-ux) 单元测试：review、promote y/N 确认与 brain_search 默认含草稿。"""

from __future__ import annotations

import asyncio
import builtins
import io
import json
import sys
from datetime import date
from pathlib import Path

import pytest
import yaml

from brainkit.frontmatter import parse_document
from brainkit.mcp import promote, review
from brainkit.mcp.records import (
    DraftSnapshot,
    ReadError,
    build_status_transition_bytes,
    list_draft_snapshots,
    read_record_snapshot,
    validate_candidate,
)
from brainkit.mcp.server import create_server
from brainkit.mcp.tx import PublishUnavailableError
from tests.acceptance._util import REMOVE, REPO, mini_registry, record, record_path, registry_rules, write


class Terminal(io.StringIO):
    """模拟交互式 TTY 标准输入。"""

    def isatty(self) -> bool:
        return True


def _make_repo(tmp_path: Path, *prefixes: str) -> Path:
    root = tmp_path / "repo"
    root.mkdir(parents=True, exist_ok=True)
    mini_registry(root, *(prefixes or ("REC-", "FMT-")))
    return root


def _call_tool(server, name: str, args: dict) -> dict:
    result = asyncio.run(server.call_tool(name, args))
    assert not result.is_error, result.content
    data = json.loads(result.content[0].text)
    assert isinstance(data, dict)
    return data


# ---- DraftSnapshot / list_draft_snapshots / build_status_transition_bytes ----


def test_draft_snapshot_fields_and_list_order(tmp_path):
    root = _make_repo(tmp_path)
    # 兼容既有位置参数构造
    legacy = DraftSnapshot("mem.x", "brain/memory/x.md", "draft", 4, 6, False)
    assert legacy.title == "" and legacy.type == "" and legacy.updated is None
    assert legacy.sources == () and legacy.body == ""

    assert list_draft_snapshots(root) == []

    write(
        root,
        record_path("newer"),
        record(
            "newer",
            status="draft",
            title="较新草稿",
            updated="2026-12-03",
            source=[{"kind": "human", "ref": "对话记录"}, {"kind": "url", "ref": "https://example.test"}],
            body="第一行正文。\n第二行正文。\n",
        ),
    )
    write(root, record_path("older-b"), record("older-b", status="draft", updated="2026-12-01"))
    write(root, record_path("older-a"), record("older-a", status="draft", updated="2026-12-01"))
    write(root, record_path("no-date"), record("no-date", status="draft", updated=REMOVE))
    write(root, record_path("done"), record("done", status="active"))
    write(
        root,
        record_path("old"),
        record("old", status="deprecated", deprecated_reason="已过时"),
    )

    _, _, snap = read_record_snapshot(root, "mem.newer")
    assert snap.title == "较新草稿"
    assert snap.type == "memory"
    assert snap.updated == "2026-12-03"
    assert snap.sources == ("human: 对话记录", "url: https://example.test")
    assert "第一行正文" in snap.body

    drafts = list_draft_snapshots(root)
    assert [entry[2].id for entry in drafts] == [
        "mem.no-date",
        "mem.older-a",
        "mem.older-b",
        "mem.newer",
    ]


def test_list_draft_snapshots_fails_closed_on_scan_issue_and_symlink(tmp_path):
    root = _make_repo(tmp_path / "corrupt")
    write(root, record_path("good"), record("good", status="draft"))
    write(root, record_path("broken"), "---\ntitle: [\n---\n正文\n")
    with pytest.raises(ReadError, match="不完整"):
        list_draft_snapshots(root)

    root2 = _make_repo(tmp_path / "symlink")
    target_file = write(root2, record_path("real"), record("real", status="active"))
    draft_src = write(root2, "brain/draft_target.md", record("link", status="draft"))
    assert target_file.is_file()
    link_path = root2 / record_path("link")
    link_path.symlink_to(draft_src)
    with pytest.raises(PublishUnavailableError, match="符号链接"):
        list_draft_snapshots(root2)


def test_build_status_transition_bytes_deprecated_reason_insert_replace_and_guards(tmp_path):
    root = _make_repo(tmp_path)
    raw = record("tea", status="draft", body="保留正文第一行。\n\n保留正文第二行。\n").encode("utf-8")

    # 1. 原文件无 deprecated_reason：插入到结束 --- 之前且通过校验
    reason = "过时: 含 '单引号' \"双引号\" # 井号 与 --- 文本"
    after = build_status_transition_bytes(
        raw, new_status="deprecated", updated_iso="2026-12-03", deprecated_reason=reason
    )
    assert b"\r" not in after
    doc = parse_document(after.decode("utf-8"))
    assert doc.error is None and doc.data is not None
    assert doc.data["status"] == "deprecated"
    assert doc.data["updated"] == "2026-12-03"
    assert doc.data["deprecated_reason"] == reason
    assert doc.body == parse_document(raw.decode("utf-8")).body
    assert validate_candidate(root, record_path("tea"), after, before_bytes=raw).ok is True

    # 2. 原文件已有单行 deprecated_reason：原地替换且不重复键
    with_reason = record("tea", status="draft", deprecated_reason="旧原因").encode("utf-8")
    replaced = build_status_transition_bytes(
        with_reason, new_status="deprecated", updated_iso="2026-12-03", deprecated_reason="新原因"
    )
    replaced_text = replaced.decode("utf-8")
    assert replaced_text.count("deprecated_reason:") == 1
    assert parse_document(replaced_text).data["deprecated_reason"] == "新原因"
    assert validate_candidate(root, record_path("tea"), replaced, before_bytes=with_reason).ok is True

    # 3. 原文件已有块标量多行 deprecated_reason：整段替换无残留缩进行
    multiline_raw = (
        raw.decode("utf-8")
        .replace("---\n\n", "deprecated_reason: |\n  旧行一\n\n  旧行二\ntags:\n- demo\n---\n\n")
        .encode("utf-8")
    )
    replaced_multi = build_status_transition_bytes(
        multiline_raw, new_status="deprecated", updated_iso="2026-12-03", deprecated_reason="精简原因"
    )
    doc_multi = parse_document(replaced_multi.decode("utf-8"))
    assert doc_multi.error is None and doc_multi.data is not None
    assert doc_multi.data["deprecated_reason"] == "精简原因"
    assert doc_multi.data["tags"] == ["demo"]
    assert validate_candidate(root, record_path("tea"), replaced_multi, before_bytes=multiline_raw).ok is True

    # 4. 超长原因与内嵌换行：折叠为单行 YAML 且不折行
    long_reason = "第一段\n第二段：" + "很长的废弃说明" * 20
    after_long = build_status_transition_bytes(
        raw, new_status="deprecated", updated_iso="2026-12-03", deprecated_reason=long_reason
    )
    doc_long = parse_document(after_long.decode("utf-8"))
    assert doc_long.error is None and doc_long.data is not None
    assert doc_long.data["deprecated_reason"] == "第一段 第二段：" + "很长的废弃说明" * 20
    assert validate_candidate(root, record_path("tea"), after_long, before_bytes=raw).ok is True

    # 5. 流式映射 status/updated 同行与 BOM：原样返回交由校验阻断
    flow = b"---\n{id: mem.tea, status: draft, updated: 2026-12-01}\n---\n\nbody\n"
    assert (
        build_status_transition_bytes(
            flow, new_status="deprecated", updated_iso="2026-12-03", deprecated_reason="x"
        )
        == flow
    )
    bom = b"\xef\xbb\xbf" + raw
    assert (
        build_status_transition_bytes(
            bom, new_status="deprecated", updated_iso="2026-12-03", deprecated_reason="x"
        )
        == bom
    )


def test_format_record_summary_fields_and_truncation():
    snap = DraftSnapshot(
        id="mem.long",
        path="brain/memory/long.md",
        status="draft",
        status_line=4,
        updated_line=6,
        has_bom=False,
        title="长正文草稿",
        type="memory",
        updated="2026-12-03",
        sources=("human: 口述", "file: notes.md"),
        body="\n".join(f"第 {i} 行内容" for i in range(1, 10)),
    )
    indexed = review.format_record_summary(snap, index=2, total=5)
    assert "[2/5]" in indexed
    for expected in (
        "标题：长正文草稿",
        "ID：mem.long",
        "类型：memory",
        "更新日期：2026-12-03",
        "路径：brain/memory/long.md",
        "human: 口述",
        "file: notes.md",
        "第 6 行内容",
        "已截断",
    ):
        assert expected in indexed
    assert "第 7 行内容" not in indexed

    single = review.format_record_summary(
        DraftSnapshot(
            id="mem.short",
            path="brain/memory/short.md",
            status="draft",
            status_line=4,
            updated_line=6,
            has_bom=False,
            title="短正文",
            type="memory",
            updated=None,
            sources=(),
            body="只有一行。\n",
        )
    )
    assert "[1/" not in single
    assert "来源：（无）" in single
    assert "只有一行。" in single
    assert "已截断" not in single

    char_long = review.format_record_summary(
        DraftSnapshot(
            id="mem.chars",
            path="brain/memory/chars.md",
            status="draft",
            status_line=4,
            updated_line=6,
            has_bom=False,
            title="超长单行",
            type="memory",
            updated="2026-12-03",
            sources=(),
            body="字" * 350,
        )
    )
    assert "…" in char_long and "已截断" in char_long


# ---- review CLI ----


def test_review_rejects_non_tty(tmp_path, monkeypatch, capsys):
    root = _make_repo(tmp_path)
    draft = write(root, record_path("tea"), record("tea", status="draft"))
    before = draft.read_bytes()
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    assert review.main(["--root", str(root)]) == 2
    assert "非 TTY" in capsys.readouterr().err
    assert draft.read_bytes() == before


def test_review_empty_drafts(tmp_path, monkeypatch, capsys):
    root = _make_repo(tmp_path)
    monkeypatch.setattr(sys, "stdin", Terminal(""))
    assert review.main(["--root", str(root)]) == 0
    assert "当前没有待审核的草稿记录" in capsys.readouterr().out

    write(root, record_path("act"), record("act", status="active"))
    write(root, record_path("dep"), record("dep", status="deprecated", deprecated_reason="旧"))
    monkeypatch.setattr(sys, "stdin", Terminal(""))
    assert review.main(["--root", str(root)]) == 0
    assert "当前没有待审核的草稿记录" in capsys.readouterr().out


def test_review_tty_promote_deprecate_skip_and_quit(tmp_path, monkeypatch, capsys):
    root = _make_repo(tmp_path)
    p1 = write(root, record_path("a"), record("a", status="draft", title="草稿A", updated="2026-12-01"))
    p2 = write(root, record_path("b"), record("b", status="draft", title="草稿B", updated="2026-12-02"))
    p3 = write(root, record_path("c"), record("c", status="draft", title="草稿C", updated="2026-12-03"))
    p4 = write(root, record_path("d"), record("d", status="draft", title="草稿D", updated="2026-12-04"))
    before_c = p3.read_bytes()
    before_d = p4.read_bytes()

    # 顺序：a 先误输入再 Y 升级；b 按 d 回车用默认原因废弃；c 按 s 跳过；d 按 q 退出
    monkeypatch.setattr(sys, "stdin", Terminal("x\nY\nd\n\ns\nq\n"))
    assert review.main(["--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "[1/4]" in out and "标题：草稿A" in out
    assert "请输入 y、d、s 或 q。" in out
    assert "已升级：mem.a" in out
    assert "已废弃：mem.b（原因：审核未通过）" in out
    assert "已跳过：mem.c" in out
    assert "已退出审核。" in out
    assert "审核结束：升级 1，废弃 1，跳过 1，失败 0" in out

    doc_a = parse_document(p1.read_bytes().decode("utf-8"))
    assert doc_a.data["status"] == "active"
    assert doc_a.data["updated"] == date.today().isoformat()

    doc_b = parse_document(p2.read_bytes().decode("utf-8"))
    assert doc_b.data["status"] == "deprecated"
    assert doc_b.data["deprecated_reason"] == "审核未通过"
    assert doc_b.data["updated"] == date.today().isoformat()

    assert p3.read_bytes() == before_c
    assert p4.read_bytes() == before_d


def test_review_tty_custom_reason_and_eof_exit(tmp_path, monkeypatch, capsys):
    root = _make_repo(tmp_path)
    p1 = write(root, record_path("a"), record("a", status="draft", updated="2026-12-01"))
    p2 = write(root, record_path("b"), record("b", status="draft", updated="2026-12-02"))
    before_b = p2.read_bytes()

    # a 输入自定义原因；b 按 d 后 EOF（未输入原因直接关闭流），不应改写 b
    monkeypatch.setattr(sys, "stdin", Terminal("d\n已有更准确记录: mem.new\nd\n"))
    assert review.main(["--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "已废弃：mem.a（原因：已有更准确记录: mem.new）" in out
    assert "已退出审核。" in out
    assert "审核结束：升级 0，废弃 1，跳过 0，失败 0" in out

    doc_a = parse_document(p1.read_bytes().decode("utf-8"))
    assert doc_a.data["status"] == "deprecated"
    assert doc_a.data["deprecated_reason"] == "已有更准确记录: mem.new"
    assert p2.read_bytes() == before_b

    # 主提示符直接 EOF 同样安全退出
    monkeypatch.setattr(sys, "stdin", Terminal(""))
    assert review.main(["--root", str(root)]) == 0
    assert p2.read_bytes() == before_b


def test_review_stale_file_mid_review_detected_and_continues(tmp_path, monkeypatch, capsys):
    root = _make_repo(tmp_path)
    p1 = write(root, record_path("a"), record("a", status="draft", updated="2026-12-01"))
    p2 = write(root, record_path("b"), record("b", status="draft", updated="2026-12-02"))
    p3 = write(root, record_path("c"), record("c", status="draft", updated="2026-12-03"))

    external_a = record("a", status="draft", updated="2026-12-01", body="外部刚改过的内容。\n").encode("utf-8")
    external_b = record("b", status="draft", updated="2026-12-02", body="外部刚改过的B。\n").encode("utf-8")
    answers = iter(["y", "d", "过时了", "y"])
    prompt_calls = 0

    def fake_input(prompt: str = "") -> str:
        nonlocal prompt_calls
        prompt_calls += 1
        if prompt_calls == 1:
            p1.write_bytes(external_a)
        elif prompt_calls == 3:
            p2.write_bytes(external_b)
        return next(answers)

    monkeypatch.setattr(sys, "stdin", Terminal(""))
    monkeypatch.setattr(builtins, "input", fake_input)
    assert review.main(["--root", str(root)]) == 2
    captured = capsys.readouterr()
    assert "确认期间记录发生变化" in captured.err
    assert "审核结束：升级 1，废弃 0，跳过 0，失败 2" in captured.out
    assert p1.read_bytes() == external_a
    assert p2.read_bytes() == external_b
    assert parse_document(p3.read_bytes().decode("utf-8")).data["status"] == "active"


def test_review_validation_failure_continues_and_prints_warnings(tmp_path, monkeypatch, capsys):
    root = _make_repo(tmp_path)
    bad = write(root, record_path("a-bad"), record("a-bad", status="draft", title="", updated="2026-12-01"))
    good = write(root, record_path("b-good"), record("b-good", status="draft", updated="2026-12-02"))
    before_bad = bad.read_bytes()

    monkeypatch.setattr(sys, "stdin", Terminal("y\ny\n"))
    assert review.main(["--root", str(root)]) == 2
    captured = capsys.readouterr()
    assert "REC-002" in captured.err
    assert "审核结束：升级 1，废弃 0，跳过 0，失败 1" in captured.out
    assert bad.read_bytes() == before_bad
    assert parse_document(good.read_bytes().decode("utf-8")).data["status"] == "active"

    # warn 级别规则应放行升级并向 stderr 输出警告
    warn_root = tmp_path / "warn_repo"
    rules = registry_rules("REC-", "FMT-")
    for item in rules:
        if item["id"] == "REC-003":
            item["severity"] = "warn"
    write(
        warn_root,
        "registry/rules.yaml",
        yaml.safe_dump({"version": 1, "skills": {}, "rules": rules}, allow_unicode=True, sort_keys=False),
    )
    warn_draft = write(warn_root, record_path("w"), record("w", status="draft", title="长" * 121))
    monkeypatch.setattr(sys, "stdin", Terminal("y\n"))
    assert review.main(["--root", str(warn_root)]) == 0
    warn_captured = capsys.readouterr()
    assert "警告：" in warn_captured.err and "REC-003" in warn_captured.err
    assert parse_document(warn_draft.read_bytes().decode("utf-8")).data["status"] == "active"


def test_review_corrupted_repo_fails_closed(tmp_path, monkeypatch, capsys):
    root = _make_repo(tmp_path)
    good = write(root, record_path("good"), record("good", status="draft"))
    write(root, record_path("bad"), "---\ntitle: [\n---\n正文\n")
    before = good.read_bytes()
    monkeypatch.setattr(sys, "stdin", Terminal("y\n"))
    assert review.main(["--root", str(root)]) == 2
    assert "审核失败" in capsys.readouterr().err
    assert good.read_bytes() == before


# ---- promote CLI ----


@pytest.mark.parametrize(
    "answer,exit_code",
    [
        ("y\n", 0),
        ("Y\n", 0),
        (" y \n", 0),
        ("n\n", 2),
        ("N\n", 2),
        ("\n", 2),
        ("yes\n", 2),
        ("mem.tea\n", 2),
        ("", 2),
    ],
)
def test_promote_tty_summary_and_yn_confirmation(tmp_path, monkeypatch, capsys, answer, exit_code):
    root = _make_repo(tmp_path)
    path = write(
        root,
        record_path("tea"),
        record("tea", status="draft", title="喝茶偏好", body="喜欢乌龙茶。\n"),
    )
    before = path.read_bytes()
    monkeypatch.setattr(sys, "stdin", Terminal(answer))
    assert promote.main(["mem.tea", "--root", str(root)]) == exit_code
    captured = capsys.readouterr()
    assert "标题：喝茶偏好" in captured.out
    assert "ID：mem.tea" in captured.out
    assert "喜欢乌龙茶。" in captured.out
    if exit_code:
        assert path.read_bytes() == before
        assert "升级失败" in captured.err
    else:
        doc = parse_document(path.read_bytes().decode("utf-8"))
        assert doc.data["status"] == "active"
        assert doc.data["updated"] == date.today().isoformat()
        assert "已升级：mem.tea" in captured.out


def test_promote_non_tty_non_draft_and_stale_detection(tmp_path, monkeypatch, capsys):
    root = _make_repo(tmp_path)
    path = write(root, record_path("tea"), record("tea", status="draft"))
    before = path.read_bytes()

    # 非 TTY 拒绝
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    assert promote.main(["mem.tea", "--root", str(root)]) == 2
    assert "非 TTY" in capsys.readouterr().err
    assert path.read_bytes() == before

    # 确认期间文件被外部改写 -> 拒绝覆盖
    external = record("tea", status="draft", body="确认期间改写。\n").encode("utf-8")

    def mutate_then_confirm(prompt: str = "") -> str:
        path.write_bytes(external)
        return "y"

    monkeypatch.setattr(sys, "stdin", Terminal(""))
    monkeypatch.setattr(builtins, "input", mutate_then_confirm)
    assert promote.main(["mem.tea", "--root", str(root)]) == 2
    assert "确认期间记录发生变化" in capsys.readouterr().err
    assert path.read_bytes() == external

    # 非草稿拒绝
    path.write_bytes(record("tea", status="active").encode("utf-8"))
    active_bytes = path.read_bytes()
    monkeypatch.setattr(sys, "stdin", Terminal("y\n"))
    assert promote.main(["mem.tea", "--root", str(root)]) == 2
    assert "仅允许把 draft" in capsys.readouterr().err
    assert path.read_bytes() == active_bytes


# ---- brain_search default include_drafts=True ----


def test_brain_search_defaults_include_drafts_true_and_supports_false(tmp_path):
    root = _make_repo(tmp_path)
    write(root, record_path("act"), record("act", status="active", title="乌龙茶正式记录"))
    write(root, record_path("drf"), record("drf", status="draft", title="乌龙茶草稿记录"))
    write(
        root,
        record_path("dep"),
        record("dep", status="deprecated", title="乌龙茶废弃记录", deprecated_reason="过时"),
    )

    server = create_server(root)
    tools = asyncio.run(server.list_tools())
    search_tool = next(t for t in tools if t.name == "brain_search")
    assert search_tool.input_schema["properties"]["include_drafts"]["default"] is True

    default_rows = _call_tool(server, "brain_search", {"query": "乌龙茶"})["results"]
    assert {r["id"]: r["status"] for r in default_rows} == {
        "mem.act": "active",
        "mem.drf": "draft",
    }

    active_only_rows = _call_tool(
        server, "brain_search", {"query": "乌龙茶", "include_drafts": False}
    )["results"]
    assert [(r["id"], r["status"]) for r in active_only_rows] == [("mem.act", "active")]


# ---- Windows 批处理入口 ----


def test_windows_review_cmd_entry():
    cmd_path = REPO / "审核草稿.cmd"
    assert cmd_path.is_file()
    raw = cmd_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8")
    assert "chcp 65001" in text
    assert "PYTHONUTF8=1" in text
    assert "-m brainkit review --root" in text
    assert "pause" in text
