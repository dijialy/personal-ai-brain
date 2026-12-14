"""T03-B 单元测试：覆盖 B1-B7、B11 全量 run_lint Oracle 对照与 F1-F10 Fail Closed。"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import stat
import subprocess
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
import yaml

from brainkit.baseline import fingerprint
from brainkit.mcp import validation
from brainkit.mcp.records import (
    ValidationRejectedError,
    VerificationUnavailableError,
    build_status_transition_bytes,
    validate,
    validate_candidate,
)
from brainkit.registry import load_registry
from brainkit.runner import run_lint
from tests.acceptance._util import REMOVE, mini_registry, record, record_path, registry_rules, write


def _make_repo(tmp_path: Path, *prefixes: str) -> Path:
    root = tmp_path / "repo"
    root.mkdir(parents=True, exist_ok=True)
    mini_registry(root, *(prefixes or ("REC-", "FMT-")))
    return root


def _write_custom_registry(root: Path, rules: list[dict]) -> Path:
    text = yaml.safe_dump({"version": 1, "skills": {}, "rules": rules}, allow_unicode=True, sort_keys=False)
    return write(root, "registry/rules.yaml", text)


def _oracle_expected(
    root: Path, relative: str, after_bytes: bytes, *, before_bytes: bytes | None = None
) -> tuple[bool, list[tuple], list[tuple], list[tuple]]:
    """用全量 run_lint(use_baseline=False) 构造 Before/After 黄金对照。"""
    registry = load_registry(root / "registry/rules.yaml")
    active = [r for r in registry.rules if r.status == "active" and r.id.startswith(("REC-", "FMT-"))]
    sev = {r.id: r.severity for r in active}
    rule_ids = [r.id for r in active]

    def run_staged(candidate_bytes: bytes | None) -> list[dict]:
        with TemporaryDirectory(prefix="oracle-") as td:
            staged = Path(td)
            if (root / "brain").exists():
                shutil.copytree(root / "brain", staged / "brain")
            shutil.copytree(root / "registry", staged / "registry")
            target = staged / relative
            if candidate_bytes is None:
                if target.exists():
                    target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(candidate_bytes)
            return run_lint(staged, registry, rule_ids=rule_ids, use_baseline=False).violations

    disk_target = root / relative
    effective_before = (
        before_bytes
        if before_bytes is not None
        else (disk_target.read_bytes() if disk_target.is_file() else None)
    )
    before_v = run_staged(effective_before)
    after_v = run_staged(after_bytes)

    def sig(v: dict) -> tuple:
        return (v["rule"], v["path"], v["line"], v["col"], v["key"], sev[v["rule"]])

    cand_errs = sorted(sig(v) for v in after_v if v["path"] == relative and sev[v["rule"]] == "error")
    warns = [sig(v) for v in after_v if v["path"] == relative and sev[v["rule"]] == "warn"]

    b_counts = Counter((v["rule"], v["path"], v["key"]) for v in before_v if v["path"] != relative)
    a_by_key: dict[tuple, list[dict]] = {}
    for v in after_v:
        if v["path"] != relative:
            a_by_key.setdefault((v["rule"], v["path"], v["key"]), []).append(v)

    new_cross_errs: list[tuple] = []
    for k, items in a_by_key.items():
        items.sort(key=lambda v: (v["path"], v["line"], v["col"], v["rule"], v["key"]))
        delta_plus = max(len(items) - b_counts[k], 0)
        for v in items[-delta_plus:] if delta_plus else []:
            if sev[v["rule"]] == "error":
                new_cross_errs.append(sig(v))
            else:
                warns.append(sig(v))

    cand_errs.sort()
    new_cross_errs.sort()
    warns.sort()
    return (not cand_errs and not new_cross_errs), cand_errs, new_cross_errs, warns


def _report_sigs(report):
    def fmt(items):
        return sorted((f.rule, f.path, f.line, f.col, f.key, f.severity) for f in items)

    return (
        report.ok,
        fmt(report.candidate_errors),
        fmt(report.new_cross_errors),
        fmt(report.warnings),
    )


# ---- B1: 候选本地规则与零抵扣 ----


def test_b1_unrelated_historical_errors_do_not_block_valid_candidate(tmp_path):
    root = _make_repo(tmp_path)
    write(root, record_path("bad-eol"), record("bad-eol").replace("\n", "\r\n"))
    write(root, record_path("bad-fm"), "---\ntitle: [\n---\n正文\n")
    write(root, record_path("bad-req"), record("bad-req", title=""))
    write(root, record_path("bad-ref"), record("bad-ref", projects=["prj.absent"]))
    write(root, record_path("dup-1"), record("dup-1", id="mem.dup"))
    write(root, record_path("dup-2"), record("dup-2", id="mem.dup"))

    report = validate_candidate(root, record_path("clean"), record("clean").encode("utf-8"))
    assert report.ok is True
    assert report.candidate_errors == ()
    assert report.new_cross_errors == ()
    assert report.warnings == ()


@pytest.mark.parametrize(
    "payload,expected_rule",
    [
        (b"\xef\xbb\xbf" + record("x").encode("utf-8"), "FMT-001"),
        (record("x").replace("\n", "\r\n").encode("utf-8"), "FMT-001"),
        (b"---\nid: mem.x\ntitle: \xff\n---\n\nbody\n", "FMT-001"),
        (b"no frontmatter\n", "REC-001"),
        (record("x", title="").encode("utf-8"), "REC-002"),
        (record("x", confidence="maybe").encode("utf-8"), "REC-003"),
        (record("x", id="mem.wrong").encode("utf-8"), "REC-004"),
        (record("x", created="2026-12-05", updated="2026-12-01").encode("utf-8"), "REC-006"),
        (record("x", status="deprecated").encode("utf-8"), "REC-007"),
        (record("x", body="   \n").encode("utf-8"), "REC-010"),
    ],
)
def test_b1_candidate_local_errors_always_block(tmp_path, payload, expected_rule):
    root = _make_repo(tmp_path)
    report = validate_candidate(root, record_path("x"), payload)
    assert report.ok is False
    assert any(f.rule == expected_rule and f.scope == "candidate" for f in report.candidate_errors)


def test_b1_rec009_coexisting_int_and_str_unknown_keys(tmp_path):
    root = _make_repo(tmp_path)
    raw = record("x").replace("tags:", "42: a\n'42': b\ntags:")
    if "42: a" not in raw:
        raw = record("x").replace("---\n\n", "42: a\n'42': b\n---\n\n")
    report = validate_candidate(root, record_path("x"), raw.encode("utf-8"))
    assert report.ok is False
    hits = [f for f in report.candidate_errors if f.rule == "REC-009" and f.key == "42"]
    assert len(hits) == 2


def test_b1_candidate_error_never_offsets_with_before_image_or_baseline(tmp_path):
    root = _make_repo(tmp_path)
    crlf_draft = record("tea", status="draft").replace("\n", "\r\n").encode("utf-8")
    write(root, record_path("tea"), crlf_draft)
    # 即使基线文件收录了该违规指纹，候选写入依然绝对阻断。
    baseline_entry = {
        "fingerprint": fingerprint("FMT-001", record_path("tea"), "eol"),
        "rule": "FMT-001",
        "path": record_path("tea"),
        "key": "eol",
        "count": 1,
    }
    write(root, ".brain/baseline.json", json.dumps({"version": 1, "entries": [baseline_entry]}))

    after = build_status_transition_bytes(crlf_draft, new_status="active", updated_iso="2026-12-03")
    report = validate_candidate(root, record_path("tea"), after, before_bytes=crlf_draft)
    assert report.ok is False
    assert any(f.rule == "FMT-001" and f.key == "eol" for f in report.candidate_errors)


def test_b1_status_transition_never_corrupts_line1_when_updated_missing_or_bom(tmp_path):
    root = _make_repo(tmp_path)
    no_updated = record("tea", status="draft", updated=REMOVE).encode("utf-8")
    after = build_status_transition_bytes(no_updated, new_status="active", updated_iso="2026-12-03")
    assert after == no_updated and after.startswith(b"---\n")
    report = validate_candidate(root, record_path("tea"), after, before_bytes=no_updated)
    assert report.ok is False
    assert any(f.rule == "REC-002" and f.key == "updated" for f in report.candidate_errors)

    bom_draft = b"\xef\xbb\xbf" + record("bom", status="draft").encode("utf-8")
    after_bom = build_status_transition_bytes(bom_draft, new_status="active", updated_iso="2026-12-03")
    assert after_bom == bom_draft
    report_bom = validate_candidate(root, record_path("bom"), after_bom, before_bytes=bom_draft)
    assert report_bom.ok is False
    assert any(f.rule == "FMT-001" and f.key == "encoding" for f in report_bom.candidate_errors)


# ---- B2 / B3 / B4: 跨记录差分不抵消、三方重复、归档/非UTF-8 ID 宇宙 ----


def test_b2_fixing_old_ref_does_not_offset_candidate_or_cross_error(tmp_path):
    root = _make_repo(tmp_path)
    write(root, record_path("other"), record("other", supersedes=["mem.fix"]))
    # 候选修复 other.md 的悬空引用 mem.fix，但自身缺正文（REC-010）-> 阻断。
    bad_cand = record("fix", body="  \n").encode("utf-8")
    report = validate_candidate(root, record_path("fix"), bad_cand)
    assert report.ok is False
    assert any(f.rule == "REC-010" for f in report.candidate_errors)
    assert any(f.rule == "REC-008" and f.key == "supersedes:mem.fix" for f in report.resolved_diagnostics)


def test_b2_non_offsetting_delta_same_third_party_file(tmp_path):
    root = _make_repo(tmp_path)
    write(root, record_path("old"), record("old"))
    write(root, record_path("other"), record("other", supersedes=["mem.new", "mem.old"]))
    before = (root / record_path("old")).read_bytes()
    # 模拟内部前后视图：old.md 的 id 从 mem.old 改为 mem.new。
    # other.md 的 supersedes:mem.new (1->0) 消失，但 supersedes:mem.old (0->1) 新增；总数 1->1 绝不抵消！
    after = record("old", id="mem.new").encode("utf-8")
    report = validate_candidate(root, record_path("old"), after, before_bytes=before)
    assert report.ok is False
    assert [(f.rule, f.path, f.key) for f in report.new_cross_errors] == [
        ("REC-008", record_path("other"), "supersedes:mem.old")
    ]
    assert [(f.rule, f.path, f.key) for f in report.resolved_diagnostics] == [
        ("REC-008", record_path("other"), "supersedes:mem.new")
    ]


def test_b3_two_way_three_way_archive_and_legacy_utf8_duplicates(tmp_path):
    root = _make_repo(tmp_path)
    # 1. 两方重复：a.md 与候选 b.md 均报 REC-005
    write(root, record_path("a"), record("a"))
    rep2 = validate_candidate(root, record_path("b"), record("b", id="mem.a").encode("utf-8"))
    assert rep2.ok is False
    assert any(f.rule == "REC-005" and f.path == record_path("b") for f in rep2.candidate_errors)
    assert [(f.rule, f.path, f.key) for f in rep2.new_cross_errors] == [
        ("REC-005", record_path("a"), "mem.a")
    ]

    # 2. 三方重复：a.md 与 b.md 已重复，候选 c.md 仍被 candidate_errors 阻断
    write(root, record_path("b"), record("b", id="mem.a"))
    rep3 = validate_candidate(root, record_path("c"), record("c", id="mem.a").encode("utf-8"))
    assert rep3.ok is False
    assert any(f.rule == "REC-005" and f.path == record_path("c") for f in rep3.candidate_errors)
    assert rep3.new_cross_errors == ()
    assert {f.path for f in rep3.preexisting_diagnostics if f.rule == "REC-005"} == {
        record_path("a"),
        record_path("b"),
    }

    # 3. 归档与 skill 文件参与 ID 宇宙但自身不报 REC-005
    write(root, "brain/archive/nested/y.md", record("y", id="mem.arch"))
    write(root, "brain/skills/demo/SKILL.md", "---\nid: mem.skl\nname: demo\n---\n说明\n")
    rep_arch = validate_candidate(root, record_path("arch"), record("arch").encode("utf-8"))
    assert rep_arch.ok is False
    assert any(f.rule == "REC-005" and f.path == record_path("arch") for f in rep_arch.candidate_errors)
    assert rep_arch.new_cross_errors == ()
    rep_skl = validate_candidate(root, record_path("skl"), record("skl").encode("utf-8"))
    assert rep_skl.ok is False
    assert any(f.rule == "REC-005" and f.path == record_path("skl") for f in rep_skl.candidate_errors)

    # 4. 含非法 UTF-8 字节但经 replace 解码可解析出 id 的历史文件必须保留在 ID 宇宙内
    legacy = record("legacy").encode("utf-8").replace("正文内容".encode(), b"bad-\xff-body")
    write(root, record_path("legacy-raw"), legacy)
    rep_leg = validate_candidate(root, record_path("legacy"), record("legacy").encode("utf-8"))
    assert rep_leg.ok is False
    assert any(f.rule == "REC-005" and f.key == "mem.legacy" for f in rep_leg.candidate_errors)


def test_b4_reference_resolved_and_archive_target_valid(tmp_path):
    root = _make_repo(tmp_path)
    write(root, "brain/archive/old/a.md", record("a"))
    write(root, record_path("waiter"), record("waiter", supersedes=["mem.fresh", "mem.still-gone"]))
    cand = record("fresh", supersedes=["mem.a"]).encode("utf-8")
    report = validate_candidate(root, record_path("fresh"), cand)
    assert report.ok is True
    assert [(f.rule, f.path, f.key) for f in report.resolved_diagnostics] == [
        ("REC-008", record_path("waiter"), "supersedes:mem.fresh")
    ]
    assert [(f.rule, f.path, f.key) for f in report.preexisting_diagnostics] == [
        ("REC-008", record_path("waiter"), "supersedes:mem.still-gone")
    ]


# ---- B5: warn 放行且永不升级为 error ----


def test_b5_warn_passthrough_and_no_preexisting_warn_spam(tmp_path):
    root = tmp_path / "repo"
    rules = registry_rules("REC-", "FMT-")
    for item in rules:
        if item["id"] in {"REC-003", "REC-005"}:
            item["severity"] = "warn"
    _write_custom_registry(root, rules)

    write(root, record_path("d1"), record("d1", id="mem.olddup"))
    write(root, record_path("d2"), record("d2", id="mem.olddup"))
    write(root, record_path("solo"), record("solo"))

    # 候选自身触发 REC-003 warn，同时触发 solo.md 净新增 REC-005 warn；
    # d1/d2 历史 warn 不得混入 warnings。
    cand = record("c", id="mem.solo", title="长" * 121).encode("utf-8")
    # 修正 REC-004 以便只测 warn 放行：把 REC-004 也设为 warn
    for item in rules:
        if item["id"] == "REC-004":
            item["severity"] = "warn"
    _write_custom_registry(root, rules)

    report = validate(root, record_path("c"), cand)
    assert report.ok is True
    assert report.candidate_errors == ()
    assert report.new_cross_errors == ()
    warn_keys = {(w.rule, w.path, w.scope) for w in report.warnings}
    assert ("REC-003", record_path("c"), "candidate") in warn_keys
    assert ("REC-005", record_path("c"), "candidate") in warn_keys
    assert ("REC-005", record_path("solo"), "cross_new") in warn_keys
    assert not any(w.path in {record_path("d1"), record_path("d2")} for w in report.warnings)


# ---- B6 & F1-F10: Fail Closed 与可读坏文件边界 ----


def test_b6_readable_bad_and_adversarial_yaml_in_other_files_do_not_fail_closed(tmp_path):
    root = _make_repo(tmp_path)
    write(root, record_path("bad1"), "---\ntitle: [\n---\n正文\n")
    write(root, record_path("bad2"), "---\nfield: !!bool typo\n---\n正文\n")
    write(root, record_path("bad3"), "---\nfield: " + "[" * 1500 + "]" * 1500 + "\n---\n正文\n")
    report = validate_candidate(root, record_path("ok"), record("ok").encode("utf-8"))
    assert report.ok is True
    assert report.verification_error is None


def test_f1_to_f5_filesystem_and_boundary_fail_closed(tmp_path, monkeypatch):
    # F1: root 不存在 / 非目录
    missing = tmp_path / "missing"
    assert validate_candidate(missing, record_path("a"), record("a").encode()).verification_error.code == (
        "root_unavailable"
    )
    not_dir = write(tmp_path, "file_root", "x")
    assert validate_candidate(not_dir, record_path("a"), record("a").encode()).verification_error.code == (
        "root_unavailable"
    )

    # F2: brain 是普通文件或联接/符号链接
    r2 = _make_repo(tmp_path / "f2")
    write(r2, "brain", "not a dir")
    rep = validate_candidate(r2, record_path("a"), record("a").encode())
    assert rep.ok is False and rep.verification_error.code == "brain_dir_unavailable"

    r2j = _make_repo(tmp_path / "f2j")
    ext_brain = tmp_path / "ext_brain"
    ext_brain.mkdir()
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(r2j / "brain"), str(ext_brain)], check=True, capture_output=True)
    else:
        (r2j / "brain").symlink_to(ext_brain, target_is_directory=True)
    assert validate_candidate(r2j, record_path("a"), record("a").encode()).verification_error.code == (
        "brain_dir_unavailable"
    )

    # F3: 嵌套子目录不可枚举
    r3 = _make_repo(tmp_path / "f3")
    secret = r3 / "brain/archive/secret"
    secret.mkdir(parents=True)
    real_scandir = os.scandir

    def deny_scandir(path):
        if Path(path) == secret:
            raise PermissionError("denied")
        return real_scandir(path)

    with monkeypatch.context() as mp:
        mp.setattr(os, "scandir", deny_scandir)
        rep3 = validate_candidate(r3, record_path("a"), record("a").encode())
    assert rep3.ok is False
    assert rep3.verification_error.code == "directory_unreadable"
    assert rep3.verification_error.path == "brain/archive/secret"

    # F4a: 越界 .md 符号链接 & 目录联接环
    r4 = _make_repo(tmp_path / "f4")
    outside = write(tmp_path, "outside.md", record("outside"))
    (r4 / "brain/archive").mkdir(parents=True)
    (r4 / "brain/archive/evil.md").symlink_to(outside)
    rep4 = validate_candidate(r4, record_path("a"), record("a").encode())
    assert rep4.ok is False and rep4.verification_error.code == "unsafe_path"

    r4j = _make_repo(tmp_path / "f4j")
    (r4j / "brain/archive").mkdir(parents=True)
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(r4j / "brain/archive/loop"), str(r4j / "brain/archive")],
            check=True,
            capture_output=True,
        )
    else:
        (r4j / "brain/archive/loop").symlink_to(r4j / "brain/archive", target_is_directory=True)
    assert validate_candidate(r4j, record_path("a"), record("a").encode()).verification_error.code == (
        "unsafe_path"
    )

    # F4b: 非法候选相对路径
    r4b = _make_repo(tmp_path / "f4b")
    for bad_rel in ("../escape.md", "brain\\memory\\a.md", "/abs.md"):
        assert validate_candidate(r4b, bad_rel, record("a").encode()).verification_error.code == "unsafe_path"

    # F4c: 非普通 .md 文件（FIFO 模式）
    r4c = _make_repo(tmp_path / "f4c")
    fifo_md = write(r4c, record_path("fifo"), record("fifo"))
    real_scandir2 = os.scandir

    class _FakeEntry:
        def __init__(self, inner):
            self._inner = inner
            self.name = inner.name

        def stat(self, *, follow_symlinks=True):
            st = self._inner.stat(follow_symlinks=follow_symlinks)
            if Path(self._inner.path) == fifo_md:
                return os.stat_result((stat.S_IFIFO | 0o600, *st[1:]))
            return st

    class _FakeScan:
        def __init__(self, ctx):
            self._ctx = ctx

        def __enter__(self):
            return [_FakeEntry(e) for e in self._ctx.__enter__()]

        def __exit__(self, *args):
            return self._ctx.__exit__(*args)

    with monkeypatch.context() as mp:
        mp.setattr(os, "scandir", lambda p: _FakeScan(real_scandir2(p)))
        rep4c = validate_candidate(r4c, record_path("a"), record("a").encode())
    assert rep4c.ok is False and rep4c.verification_error.code == "unsafe_path"

    # F5: 枚举后文件不可读 / 竞态消失
    r5 = _make_repo(tmp_path / "f5")
    vanish = write(r5, record_path("vanish"), record("vanish"))
    real_read = Path.read_bytes

    def fail_read(self):
        if self == vanish:
            raise PermissionError("secret")
        return real_read(self)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_bytes", fail_read)
        rep5 = validate_candidate(r5, record_path("a"), record("a").encode())
    assert rep5.ok is False and rep5.verification_error.code == "id_source_unreadable"
    assert rep5.verification_error.path == record_path("vanish")


def test_f6_to_f10_registry_classification_and_execution_fail_closed(tmp_path, monkeypatch):
    # F6: 规则表缺失 / 损坏 YAML / 符号链接
    r6 = tmp_path / "f6"
    r6.mkdir()
    assert validate_candidate(r6, record_path("a"), record("a").encode()).verification_error.code == (
        "registry_load_failed"
    )
    write(r6, "registry/rules.yaml", "rules: [broken")
    assert validate_candidate(r6, record_path("a"), record("a").encode()).verification_error.code == (
        "registry_load_failed"
    )
    ext_reg = write(tmp_path, "ext_rules.yaml", "version: 1\nrules: []\n")
    (r6 / "registry/rules.yaml").unlink()
    (r6 / "registry/rules.yaml").symlink_to(ext_reg)
    assert validate_candidate(r6, record_path("a"), record("a").encode()).verification_error.code == (
        "registry_load_failed"
    )

    # F7a: 缺少 active REC/FMT
    r7 = _make_repo(tmp_path / "f7", "REG-")
    assert validate_candidate(r7, record_path("a"), record("a").encode()).verification_error.code == (
        "registry_invalid"
    )

    # F7b: severity / status 非法（warning / off / 缺失 / status 拼写错）
    for bad_sev in ("warning", "off", None):
        rules = registry_rules("REC-", "FMT-")
        if bad_sev is None:
            rules[0].pop("severity", None)
        else:
            rules[0]["severity"] = bad_sev
        _write_custom_registry(r7, rules)
        rep = validate_candidate(r7, record_path("a"), record("a").encode())
        assert rep.ok is False and rep.verification_error.code == "registry_invalid"

    bad_status_rules = registry_rules("REC-", "FMT-")
    bad_status_rules[1]["status"] = "activ"
    _write_custom_registry(r7, bad_status_rules)
    assert validate_candidate(r7, record_path("a"), record("a").encode()).verification_error.code == (
        "registry_invalid"
    )

    # F7c: 重复规则 id、非法 paths、候选未被 REC 规则覆盖
    dup_rules = registry_rules("REC-001") + registry_rules("REC-001")
    _write_custom_registry(r7, dup_rules)
    assert validate_candidate(r7, record_path("a"), record("a").encode()).verification_error.code == (
        "registry_invalid"
    )
    bad_path_rules = registry_rules("REC-", "FMT-")
    bad_path_rules[1]["paths"] = ["../outside/*.md"]
    _write_custom_registry(r7, bad_path_rules)
    assert validate_candidate(r7, record_path("a"), record("a").encode()).verification_error.code == (
        "registry_invalid"
    )
    mini_registry(r7, "REC-", "FMT-")
    assert validate_candidate(r7, "brain/archive/a.md", record("a").encode()).verification_error.code == (
        "registry_invalid"
    )

    # F8: 未知 active 规则 & 替换 check 函数
    r8 = _make_repo(tmp_path / "f8")
    extra = registry_rules("REC-", "FMT-") + [
        {
            "id": "REC-999",
            "title": "未知新规则",
            "severity": "error",
            "status": "active",
            "skill": None,
            "check": "brainkit.checks.records:check_body",
            "paths": ["brain/memory/*.md"],
        }
    ]
    _write_custom_registry(r8, extra)
    rep8a = validate_candidate(r8, record_path("a"), record("a").encode())
    assert rep8a.ok is False and rep8a.verification_error.code == "unclassified_rule"

    swapped = registry_rules("REC-", "FMT-")
    swapped[1]["check"] = "brainkit.checks.records:check_body"
    _write_custom_registry(r8, swapped)
    rep8b = validate_candidate(r8, record_path("a"), record("a").encode())
    assert rep8b.ok is False and rep8b.verification_error.code == "unclassified_rule"

    # F9: 动态导入失败
    r9 = _make_repo(tmp_path / "f9")
    real_import = importlib.import_module

    def fail_import(name, *args, **kwargs):
        if name == "brainkit.checks.fmt":
            raise ImportError("boom")
        return real_import(name, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(importlib, "import_module", fail_import)
        rep9 = validate_candidate(r9, record_path("a"), record("a").encode())
    assert rep9.ok is False and rep9.verification_error.code == "rule_import_failed"

    # F10: 规则抛异常、返回非 Violation、parse_document 抛未预期异常
    r10 = _make_repo(tmp_path / "f10")
    write(r10, record_path("existing"), record("existing"))
    import brainkit.checks.fmt as fmt_mod

    with monkeypatch.context() as mp:
        mp.setattr(fmt_mod, "check_encoding", lambda ctx: (_ for _ in ()).throw(RuntimeError("boom")))
        rep10a = validate_candidate(r10, record_path("a"), record("a").encode())
    assert rep10a.ok is False and rep10a.verification_error.code == "rule_execution_error"

    with monkeypatch.context() as mp:
        mp.setattr(fmt_mod, "check_encoding", lambda ctx: ["not-a-violation"])
        rep10b = validate_candidate(r10, record_path("a"), record("a").encode())
    assert rep10b.ok is False and rep10b.verification_error.code == "rule_execution_error"

    with monkeypatch.context() as mp:
        mp.setattr(validation, "parse_document", lambda text: (_ for _ in ()).throw(RuntimeError("parse")))
        with pytest.raises(VerificationUnavailableError) as exc_info:
            validate(r10, record_path("a"), record("a").encode())
    assert exc_info.value.failure.code == "rule_execution_error"

    with pytest.raises(ValidationRejectedError):
        validate(r10, record_path("bad"), record("bad", title="").encode())


# ---- B7: I/O 边界与单次读取 ----


def test_b7_io_scoping_ignores_non_md_and_reads_each_md_once(tmp_path, monkeypatch):
    root = _make_repo(tmp_path)
    md1 = write(root, record_path("one"), record("one"))
    md2 = write(root, "brain/archive/two.md", record("two"))
    bin_file = write(root, "brain/assets/blob.bin", b"\x00\x01\xff" * 100)
    yaml_file = write(root, "brain/meta.yaml", "invalid: [\r\n")
    tmp_file = write(root, "brain/memory/.brain-tmp.999.abc.tmp", b"partial\xff")
    write(root, ".brain/write.lock", b"")

    read_counts: Counter[Path] = Counter()
    real_read = Path.read_bytes

    def counting_read(self):
        read_counts[self.resolve()] += 1
        return real_read(self)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_bytes", counting_read)
        report = validate_candidate(root, record_path("three"), record("three").encode("utf-8"))

    assert report.ok is True
    assert read_counts[md1.resolve()] == 1
    assert read_counts[md2.resolve()] == 1
    assert read_counts[bin_file.resolve()] == 0
    assert read_counts[yaml_file.resolve()] == 0
    assert read_counts[tmp_file.resolve()] == 0


def test_b7_direct_validate_never_creates_write_lock(tmp_path):
    root = _make_repo(tmp_path)
    report = validate(root, record_path("clean"), record("clean").encode("utf-8"))
    assert report.ok is True
    assert not (root / ".brain/write.lock").exists()


# ---- B11: 全量 run_lint Oracle 对照矩阵 ----


@pytest.mark.parametrize(
    "scenario",
    [
        "clean_create",
        "preexisting_errors_valid_create",
        "candidate_local_errors",
        "two_way_duplicate",
        "three_way_duplicate",
        "archive_duplicate",
        "legacy_bad_utf8_id_duplicate",
        "resolve_dangling_ref",
        "break_third_party_ref",
        "simultaneous_fix_and_break",
        "warn_candidate_and_cross",
        "promote_preexisting_error",
    ],
)
def test_b11_matches_full_run_lint_oracle(tmp_path, scenario):
    root = _make_repo(tmp_path / scenario)
    before_bytes: bytes | None = None
    rel = record_path("cand")
    after_bytes = record("cand").encode("utf-8")

    if scenario == "preexisting_errors_valid_create":
        write(root, record_path("bad"), record("bad", title="", projects=["prj.none"]).replace("\n", "\r\n"))
    elif scenario == "candidate_local_errors":
        after_bytes = record("cand", title="", created="2026-12-05", updated="2026-12-01", body=" ").encode()
    elif scenario == "two_way_duplicate":
        write(root, record_path("a"), record("a"))
        after_bytes = record("cand", id="mem.a").encode()
    elif scenario == "three_way_duplicate":
        write(root, record_path("a"), record("a"))
        write(root, record_path("b"), record("b", id="mem.a"))
        after_bytes = record("cand", id="mem.a").encode()
    elif scenario == "archive_duplicate":
        write(root, "brain/archive/deep/x.md", record("x", id="mem.cand"))
    elif scenario == "legacy_bad_utf8_id_duplicate":
        raw = record("cand").encode().replace("正文内容".encode(), b"\xff\xfe")
        write(root, record_path("legacy"), raw)
    elif scenario == "resolve_dangling_ref":
        write(root, record_path("other"), record("other", supersedes=["mem.cand", "mem.missing"]))
    elif scenario == "break_third_party_ref":
        write(root, record_path("cand"), record("cand"))
        write(root, record_path("other"), record("other", supersedes=["mem.cand"]))
        before_bytes = (root / record_path("cand")).read_bytes()
        after_bytes = record("cand", id="mem.other-id").encode()
    elif scenario == "simultaneous_fix_and_break":
        write(root, record_path("cand"), record("cand"))
        write(root, record_path("other"), record("other", supersedes=["mem.cand", "mem.target"]))
        before_bytes = (root / record_path("cand")).read_bytes()
        after_bytes = record("cand", id="mem.target").encode()
    elif scenario == "warn_candidate_and_cross":
        rules = registry_rules("REC-", "FMT-")
        for item in rules:
            if item["id"] in {"REC-003", "REC-004", "REC-005"}:
                item["severity"] = "warn"
        _write_custom_registry(root, rules)
        write(root, record_path("a"), record("a"))
        after_bytes = record("cand", id="mem.a", title="长" * 121).encode()
    elif scenario == "promote_preexisting_error":
        draft = record("cand", status="draft", title="").replace("\n", "\r\n").encode()
        write(root, record_path("cand"), draft)
        before_bytes = draft
        after_bytes = build_status_transition_bytes(draft, new_status="active", updated_iso="2026-12-03")

    report = validate_candidate(root, rel, after_bytes, before_bytes=before_bytes)
    assert report.verification_error is None
    assert _report_sigs(report) == _oracle_expected(root, rel, after_bytes, before_bytes=before_bytes)
