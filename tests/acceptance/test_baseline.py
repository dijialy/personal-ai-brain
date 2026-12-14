"""T01 验收：基线、增量模式、基线棘轮、pre-commit（AC5、AC6、AC9 的自动部分）。

用 FMT-001（带 BOM 的文件）制造违规，不依赖记录规则。
"""

from __future__ import annotations

import json

from tests.acceptance._util import commit_all, git, git_init, lint_json, mini_registry, run_cli, write

GOOD = "---\ntitle: 好文件\n---\n\n正文\n"


def bad(root, name):
    write(root, f"brain/memory/{name}.md", b"\xef\xbb\xbf" + GOOD.encode("utf-8"))


def good(root, name, extra=""):
    write(root, f"brain/memory/{name}.md", GOOD + extra)


def baseline(root):
    return json.loads((root / ".brain/baseline.json").read_text(encoding="utf-8"))


def test_existing_violations_do_not_fail(tmp_path):
    """AC5"""
    mini_registry(tmp_path, "FMT-")
    bad(tmp_path, "a")
    assert run_cli("baseline", "init", "--root", tmp_path).returncode == 0
    data = baseline(tmp_path)
    assert data["version"] == 1
    [entry] = data["entries"]
    assert entry["rule"] == "FMT-001" and entry["path"] == "brain/memory/a.md"
    assert entry["key"] == "encoding" and entry["count"] == 1 and len(entry["fingerprint"]) == 16
    r, out = lint_json(tmp_path)
    assert r.returncode == 0, r.stdout
    assert out["summary"] == {"new": 0, "baseline": 1, "stale": 0}
    assert out["violations"][0]["state"] == "baseline"


def test_new_violation_fails(tmp_path):
    """AC6"""
    mini_registry(tmp_path, "FMT-")
    bad(tmp_path, "a")
    run_cli("baseline", "init", "--root", tmp_path)
    bad(tmp_path, "b")
    r, out = lint_json(tmp_path)
    assert r.returncode == 1
    states = {v["path"]: v["state"] for v in out["violations"]}
    assert states == {"brain/memory/a.md": "baseline", "brain/memory/b.md": "new"}


def test_no_baseline_flag_reports_everything_as_new(tmp_path):
    mini_registry(tmp_path, "FMT-")
    bad(tmp_path, "a")
    run_cli("baseline", "init", "--root", tmp_path)
    r, out = lint_json(tmp_path, "--no-baseline")
    assert r.returncode == 1
    assert out["summary"]["new"] == 1


def test_fingerprint_survives_line_changes(tmp_path):
    mini_registry(tmp_path, "FMT-")
    bad(tmp_path, "a")
    run_cli("baseline", "init", "--root", tmp_path)
    p = tmp_path / "brain/memory/a.md"
    p.write_bytes(p.read_bytes() + "\n多加几行\n再多一行\n".encode())
    r, _ = lint_json(tmp_path)
    assert r.returncode == 0


def test_prune_only_shrinks(tmp_path):
    mini_registry(tmp_path, "FMT-")
    bad(tmp_path, "a")
    bad(tmp_path, "b")
    run_cli("baseline", "init", "--root", tmp_path)
    good(tmp_path, "a")
    r, out = lint_json(tmp_path)
    assert r.returncode == 0
    assert out["summary"] == {"new": 0, "baseline": 1, "stale": 1}
    assert run_cli("baseline", "prune", "--root", tmp_path).returncode == 0
    assert [e["path"] for e in baseline(tmp_path)["entries"]] == ["brain/memory/b.md"]
    bad(tmp_path, "c")
    run_cli("baseline", "prune", "--root", tmp_path)
    assert [e["path"] for e in baseline(tmp_path)["entries"]] == ["brain/memory/b.md"]
    assert lint_json(tmp_path)[0].returncode == 1


def test_init_refuses_to_overwrite(tmp_path):
    mini_registry(tmp_path, "FMT-")
    bad(tmp_path, "a")
    assert run_cli("baseline", "init", "--root", tmp_path).returncode == 0
    assert run_cli("baseline", "init", "--root", tmp_path).returncode == 2
    assert run_cli("baseline", "init", "--root", tmp_path, "--force").returncode == 0


def test_baseline_file_is_stable(tmp_path):
    mini_registry(tmp_path, "FMT-")
    bad(tmp_path, "b")
    bad(tmp_path, "a")
    run_cli("baseline", "init", "--root", tmp_path)
    first = (tmp_path / ".brain/baseline.json").read_bytes()
    run_cli("baseline", "init", "--root", tmp_path, "--force")
    second = (tmp_path / ".brain/baseline.json").read_bytes()
    assert first == second
    assert first.endswith(b"\n") and b"\r" not in first
    paths = [e["path"] for e in baseline(tmp_path)["entries"]]
    assert paths == sorted(paths)


def test_changed_mode_reports_only_changed_files(tmp_path):
    git_init(tmp_path)
    mini_registry(tmp_path, "FMT-")
    bad(tmp_path, "a")
    assert commit_all(tmp_path).returncode == 0
    bad(tmp_path, "b")  # 未跟踪的新文件
    r, out = lint_json(tmp_path, "--changed")
    assert r.returncode == 1
    assert {v["path"] for v in out["violations"]} == {"brain/memory/b.md"}
    (tmp_path / "brain/memory/b.md").unlink()
    assert lint_json(tmp_path, "--changed")[0].returncode == 0  # a 仍有问题，但没改动
    p = tmp_path / "brain/memory/a.md"
    p.write_bytes(p.read_bytes() + b"more\n")
    assert lint_json(tmp_path, "--changed")[0].returncode == 1


def test_changed_mode_sees_staged_and_base_diffs(tmp_path):
    git_init(tmp_path)
    mini_registry(tmp_path, "FMT-")
    good(tmp_path, "a")
    commit_all(tmp_path)
    bad(tmp_path, "b")
    git(tmp_path, "add", "-A")
    assert lint_json(tmp_path, "--changed")[0].returncode == 1  # 已暂存
    git(tmp_path, "commit", "-q", "-m", "b")
    assert lint_json(tmp_path, "--changed")[0].returncode == 0  # 已提交，工作区干净
    assert lint_json(tmp_path, "--changed", "--base", "HEAD~1")[0].returncode == 1  # 相对上一个提交


def test_changed_requires_git_root(tmp_path):
    mini_registry(tmp_path, "FMT-")
    r = run_cli("lint", "--root", tmp_path, "--changed")
    assert r.returncode == 2
    assert "尚未实现" not in r.stderr and r.stderr.strip()


def test_ratchet_blocks_growth(tmp_path):
    """BAS-001：基线条目只减不增。"""
    git_init(tmp_path)
    mini_registry(tmp_path, "FMT-", "BAS-")
    bad(tmp_path, "a")
    run_cli("baseline", "init", "--root", tmp_path)
    commit_all(tmp_path)
    bad(tmp_path, "b")
    run_cli("baseline", "init", "--root", tmp_path, "--force")  # 把新违规塞进基线
    r, out = lint_json(tmp_path, "--changed", "--base", "HEAD")
    assert r.returncode == 1
    hits = [v for v in out["violations"] if v["rule"] == "BAS-001"]
    assert hits and hits[0]["path"] == ".brain/baseline.json"

    git(tmp_path, "checkout", "--", ".brain/baseline.json")
    (tmp_path / "brain/memory/b.md").unlink()
    good(tmp_path, "a")
    run_cli("baseline", "prune", "--root", tmp_path)  # 变小是允许的
    r, out = lint_json(tmp_path, "--changed", "--base", "HEAD")
    assert r.returncode == 0, out


def test_ratchet_allows_first_baseline(tmp_path):
    git_init(tmp_path)
    mini_registry(tmp_path, "FMT-", "BAS-")
    good(tmp_path, "z")
    commit_all(tmp_path)
    bad(tmp_path, "a")
    run_cli("baseline", "init", "--root", tmp_path)
    r, out = lint_json(tmp_path, "--changed", "--base", "HEAD")
    assert r.returncode == 0, out


def test_precommit_hook_blocks_bad_commit(tmp_path):
    """AC9 的自动部分：hook 安装后，带新违规的提交被拦下；第一次提交（还没有 HEAD）也能正常检查。"""
    git_init(tmp_path)
    mini_registry(tmp_path, "FMT-")
    good(tmp_path, "a")
    assert run_cli("hooks", "install", "--root", tmp_path).returncode == 0
    hook = (tmp_path / ".git/hooks/pre-commit").read_text(encoding="utf-8")
    assert "# brainkit-hook" in hook and "lint --changed --base HEAD" in hook
    assert commit_all(tmp_path, "first").returncode == 0
    bad(tmp_path, "b")
    assert commit_all(tmp_path, "bad").returncode != 0
    assert git(tmp_path, "rev-list", "--count", "HEAD").stdout.strip() == "1"


def test_hook_install_refuses_foreign_hook(tmp_path):
    git_init(tmp_path)
    write(tmp_path, ".git/hooks/pre-commit", "#!/bin/sh\necho mine\n")
    r = run_cli("hooks", "install", "--root", tmp_path)
    assert r.returncode == 2
    assert "尚未实现" not in r.stderr and r.stderr.strip()
    assert "echo mine" in (tmp_path / ".git/hooks/pre-commit").read_text(encoding="utf-8")
