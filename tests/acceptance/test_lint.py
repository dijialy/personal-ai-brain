"""T01 验收：lint 运行器、输出格式、退出码、离线约束（AC3 的格式部分、AC4）。

用 FMT-001（编码规则）驱动，不依赖记录规则。
"""

from __future__ import annotations

import re
import socket
import subprocess

from tests.acceptance._util import REPO, lint_json, mini_registry, rules_fired, run_cli, write

GOOD = "---\ntitle: 好文件\n---\n\n正文\n"
BOM = b"\xef\xbb\xbf" + GOOD.encode("utf-8")
CRLF = GOOD.replace("\n", "\r\n").encode("utf-8")


def test_clean_tree_passes(tmp_path):
    mini_registry(tmp_path, "FMT-")
    write(tmp_path, "brain/memory/a.md", GOOD)
    r, data = lint_json(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert data["version"] == 1
    assert data["violations"] == []
    assert data["summary"] == {"new": 0, "baseline": 0, "stale": 0}


def test_violation_json_shape(tmp_path):
    mini_registry(tmp_path, "FMT-")
    write(tmp_path, "brain/memory/a.md", BOM)
    r, data = lint_json(tmp_path)
    assert r.returncode == 1, r.stdout + r.stderr
    [v] = data["violations"]
    assert v["rule"] == "FMT-001"
    assert v["path"] == "brain/memory/a.md"
    assert v["line"] == 1 and v["col"] == 1
    assert v["key"] == "encoding"
    assert v["state"] == "new"
    assert re.fullmatch(r"[0-9a-f]{16}", v["fingerprint"])
    assert v["message"]
    assert data["summary"] == {"new": 1, "baseline": 0, "stale": 0}


def test_text_output_format(tmp_path):
    mini_registry(tmp_path, "FMT-")
    write(tmp_path, "brain/memory/a.md", CRLF)
    r = run_cli("lint", "--root", tmp_path)
    assert r.returncode == 1
    lines = r.stdout.strip().splitlines()
    assert re.match(r"^brain/memory/a\.md:\d+:\d+: FMT-001 \[new\] \S", lines[0])
    assert lines[-1] == "new=1 baseline=0 stale=0"


def test_output_is_sorted_and_deterministic(tmp_path):
    mini_registry(tmp_path, "FMT-")
    write(tmp_path, "brain/memory/b.md", BOM)
    write(tmp_path, "brain/memory/a.md", CRLF)
    write(tmp_path, "brain/knowledge/c.md", BOM)
    first = run_cli("lint", "--root", tmp_path).stdout
    second = run_cli("lint", "--root", tmp_path).stdout
    assert first == second
    assert len(first.strip().splitlines()) == 4  # 3 条违规 + 汇总行
    paths = [line.split(":")[0] for line in first.strip().splitlines()[:-1]]
    assert paths == sorted(paths)


def test_paths_are_anchored_at_root(tmp_path):
    mini_registry(tmp_path, "FMT-")
    write(tmp_path, "tests/rules/X/brain/memory/a.md", BOM)  # 不在 brain/ 下，不应被检查
    r, data = lint_json(tmp_path)
    assert r.returncode == 0
    assert data["violations"] == []


def test_rule_filter(tmp_path):
    mini_registry(tmp_path, "FMT-", "LNT-")
    write(tmp_path, "brain/memory/a.md", BOM)
    write(tmp_path, "brainkit/checks/bad.py", "import socket\n")
    _, data = lint_json(tmp_path)
    assert rules_fired(data) == {"FMT-001", "LNT-001"}
    _, data = lint_json(tmp_path, "--rule", "LNT-001")
    assert rules_fired(data) == {"LNT-001"}


def test_warn_severity_never_fails(tmp_path):
    mini_registry(tmp_path, "FMT-")
    reg = (
        (tmp_path / "registry/rules.yaml")
        .read_text(encoding="utf-8")
        .replace("severity: error", "severity: warn")
    )
    write(tmp_path, "registry/rules.yaml", reg)
    write(tmp_path, "brain/memory/a.md", BOM)
    r, data = lint_json(tmp_path)
    assert r.returncode == 0
    assert rules_fired(data) == {"FMT-001"}


def test_missing_registry_is_usage_error(tmp_path):
    r = run_cli("lint", "--root", tmp_path)
    assert r.returncode == 2
    assert r.stderr.strip() and "尚未实现" not in r.stderr


def test_explicit_registry_option(tmp_path):
    reg_dir = tmp_path / "elsewhere"
    mini_registry(reg_dir, "FMT-")
    write(tmp_path, "brain/memory/a.md", BOM)
    r, data = lint_json(tmp_path, "--registry", reg_dir / "registry/rules.yaml")
    assert r.returncode == 1
    assert rules_fired(data) == {"FMT-001"}


def test_lint_purity_rule(tmp_path):
    mini_registry(tmp_path, "LNT-")
    write(
        tmp_path,
        "brainkit/checks/ok.py",
        "import re\nfrom pathlib import Path\nimport yaml\nfrom brainkit.api import Context\n",
    )
    write(tmp_path, "brainkit/checks/net.py", "import urllib.request\n")
    write(tmp_path, "brainkit/checks/proc.py", "from subprocess import run\n")
    write(tmp_path, "brainkit/checks/model.py", "import anthropic\n")
    _, data = lint_json(tmp_path)
    bad = sorted(v["path"] for v in data["violations"] if v["rule"] == "LNT-001")
    assert bad == ["brainkit/checks/model.py", "brainkit/checks/net.py", "brainkit/checks/proc.py"]


def test_lint_is_offline_and_spawns_nothing(monkeypatch, tmp_path):
    """AC4：非 --changed 模式下 lint 不联网、不启动子进程。"""
    from brainkit.registry import load_registry
    from brainkit.runner import run_lint

    def forbidden(*args, **kwargs):
        raise AssertionError("lint 不允许联网或启动子进程")

    reg = mini_registry(tmp_path / "reg", "FMT-", "LNT-")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(subprocess.Popen, "__init__", forbidden)
    result = run_lint(REPO, load_registry(reg))
    assert result.exit_code in (0, 1)
    assert set(result.summary) == {"new", "baseline", "stale"}
