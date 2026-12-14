"""T03-B 验收测试：真实多进程 stdio 并发、写锁持久/超时/崩溃释放、promote 复核与权限/链接拒绝。"""

from __future__ import annotations

import asyncio
import io
import json
import os
import signal
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver.exceptions import ToolError

from brainkit.frontmatter import parse_document
from brainkit.mcp import promote, server
from brainkit.mcp.records import read_record_snapshot
from brainkit.mcp.tx import (
    PublishUnavailableError,
    WriteLockBusyError,
    WriteLockUnavailableError,
    apply_locked_record_create,
    apply_locked_record_update,
    write_lock,
)
from tests.acceptance._util import (
    REMOVE,
    REPO,
    cli_env,
    git,
    git_init,
    mini_registry,
    record,
    record_path,
    registry_rules,
    run_cli,
    write,
)

TEA = {
    "type": "memory",
    "slug": "tea",
    "title": "喝茶偏好",
    "body": "喜欢乌龙茶，不加糖。",
    "source": [{"kind": "human", "ref": "验收测试"}],
}


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def _make_root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir(parents=True, exist_ok=True)
    mini_registry(root, "REC-", "FMT-")
    return root


def _junction(link: Path, target_dir: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target_dir)],
            check=True,
            capture_output=True,
        )
    else:
        link.symlink_to(target_dir, target_is_directory=True)


def _wire_propose(root: Path, args: dict) -> tuple[dict, bytes, bytes]:
    """用原始逐行 JSON-RPC stdio 客户端调用 brain_propose，返回 (result, raw_stdout, raw_stderr)。"""
    with subprocess.Popen(
        [sys.executable, "-m", "brainkit", "mcp", "--root", str(root)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=cli_env(),
    ) as proc:
        assert proc.stdin and proc.stdout and proc.stderr
        frames: list[bytes] = []

        def send(msg: dict) -> None:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", **msg}).encode("utf-8") + b"\n")
            proc.stdin.flush()

        def recv(expected_id: int) -> dict:
            line = proc.stdout.readline()
            frames.append(line)
            parsed = json.loads(line)
            assert parsed["jsonrpc"] == "2.0" and parsed["id"] == expected_id
            return parsed["result"]

        try:
            send(
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "t03b-wire", "version": "1"},
                    },
                }
            )
            assert "tools" in recv(1)["capabilities"]
            send({"method": "notifications/initialized"})
            send(
                {
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "brain_propose", "arguments": args},
                }
            )
            result = recv(2)
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise
        tail = proc.stdout.read()
        stderr = proc.stderr.read()
        assert not tail and proc.returncode == 0
        return result, b"".join(frames), stderr


def _sdk_call(root: Path, tool: str, args: dict):
    async def run():
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "brainkit", "mcp", "--root", str(root)], env=cli_env()
        )
        async with stdio_client(params) as (read, send), ClientSession(read, send) as session:
            await session.initialize()
            return await session.call_tool(tool, args)

    return asyncio.run(run())


def _spawn_lock_holder(root: Path, *, create_orphan_tmp: bool = False) -> tuple[subprocess.Popen, int]:
    script = textwrap.dedent(
        """
        import os, sys
        from pathlib import Path
        from brainkit.mcp.tx import write_lock

        root = Path(sys.argv[1])
        make_tmp = sys.argv[2] == "1"
        with write_lock(root, timeout=5.0):
            if make_tmp:
                d = root / "brain/memory"
                d.mkdir(parents=True, exist_ok=True)
                (d / f".brain-tmp.{os.getpid()}.orphan.tmp").write_bytes(b"half-written\\xff")
            print(f"LOCKED {os.getpid()}", flush=True)
            sys.stdin.readline()
        """
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(root), "1" if create_orphan_tmp else "0"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=cli_env(),
    )
    assert proc.stdout is not None
    ready = proc.stdout.readline().strip()
    assert ready.startswith("LOCKED "), f"lock holder failed: {proc.stderr.read() if proc.stderr else ''}"
    return proc, int(ready.split()[1])


# ---- B5: 真实 stdio 响应格式（无 warn / 有 warn / 校验不可用） ----


def test_b5_stdio_wire_no_warn_with_warn_and_unavailable(tmp_path):
    # 1. 无警告成功：精确等于 {"id", "path"}，无 stderr，stdout 仅 JSON-RPC 帧
    r_ok = _make_root(tmp_path / "clean")
    res_ok, stdout_ok, stderr_ok = _wire_propose(r_ok, TEA)
    assert not res_ok.get("isError")
    payload_ok = json.loads(res_ok["content"][0]["text"])
    assert payload_ok == {"id": "mem.tea", "path": "brain/memory/tea.md"}
    assert stderr_ok == b""
    assert all(json.loads(line)["jsonrpc"] == "2.0" for line in stdout_ok.splitlines())

    # 2. 有警告成功：追加 warnings，写脱敏 stderr（不含正文），stdout 仅 JSON-RPC 帧
    r_warn = tmp_path / "warn"
    rules = registry_rules("REC-", "FMT-")
    for item in rules:
        if item["id"] == "REC-003":
            item["severity"] = "warn"
    write(
        r_warn,
        "registry/rules.yaml",
        yaml.safe_dump({"version": 1, "skills": {}, "rules": rules}, allow_unicode=True, sort_keys=False),
    )
    res_w, stdout_w, stderr_w = _wire_propose(
        r_warn, {**TEA, "title": "长" * 121, "body": "SECRET-BODY-TOKEN"}
    )
    assert not res_w.get("isError")
    payload_w = json.loads(res_w["content"][0]["text"])
    assert set(payload_w) == {"id", "path", "warnings"}
    assert payload_w["warnings"][0]["rule"] == "REC-003"
    assert (r_warn / record_path("tea")).is_file()
    assert b"brain write warn: REC-003 brain/memory/tea.md:" in stderr_w
    assert b"SECRET-BODY-TOKEN" not in stderr_w
    assert all(json.loads(line)["jsonrpc"] == "2.0" for line in stdout_w.splitlines())

    # 3. 校验不可用（F8 未分类规则）：isError=True、提议失败：校验不可用、stderr 脱敏、不写文件
    r_bad = tmp_path / "unavail"
    bad_rules = registry_rules("REC-", "FMT-") + [
        {
            "id": "REC-999",
            "title": "未分类",
            "severity": "error",
            "status": "active",
            "skill": None,
            "check": "brainkit.checks.records:check_body",
            "paths": ["brain/memory/*.md"],
        }
    ]
    write(
        r_bad,
        "registry/rules.yaml",
        yaml.safe_dump({"version": 1, "skills": {}, "rules": bad_rules}, allow_unicode=True, sort_keys=False),
    )
    res_u, _, stderr_u = _wire_propose(r_bad, {**TEA, "body": "SECRET-UNAVAIL-BODY"})
    assert res_u.get("isError") is True
    assert "提议失败：校验不可用：" in res_u["content"][0]["text"]
    assert b"brain validate unavailable: unclassified_rule" in stderr_u
    assert b"SECRET-UNAVAIL-BODY" not in stderr_u
    assert not (r_bad / "brain").exists()


# ---- B8: 多进程 stdio 并发屏障竞争、锁文件不删/inode 不变、锁忙超时 ----


def _race_two_stdio_proposes(root: Path, args_a: dict, args_b: dict) -> list[dict]:
    """启动两个独立 MCP stdio 服务进程，完成 initialize 后在屏障处同时发起 brain_propose。"""
    procs = [
        subprocess.Popen(
            [sys.executable, "-m", "brainkit", "mcp", "--root", str(root)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=cli_env(),
        )
        for _ in range(2)
    ]
    barrier = threading.Barrier(2)
    results: list[dict | None] = [None, None]
    errors: list[BaseException] = []

    def worker(idx: int, proc: subprocess.Popen, tool_args: dict) -> None:
        assert proc.stdin and proc.stdout
        try:
            init = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": f"racer-{idx}", "version": "1"},
                },
            }
            proc.stdin.write(json.dumps(init).encode("utf-8") + b"\n")
            proc.stdin.flush()
            assert json.loads(proc.stdout.readline())["id"] == 1
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode() + b"\n")
            proc.stdin.flush()

            barrier.wait(timeout=15)
            call_msg = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "brain_propose", "arguments": tool_args},
            }
            proc.stdin.write(json.dumps(call_msg).encode("utf-8") + b"\n")
            proc.stdin.flush()
            resp = json.loads(proc.stdout.readline())
            assert resp["id"] == 2
            results[idx] = resp["result"]
        except Exception as exc:  # noqa: BLE001 - 收集工作线程中的任意断言或 I/O 异常
            errors.append(exc)
        finally:
            proc.stdin.close()
            proc.wait(timeout=30)

    threads = [
        threading.Thread(target=worker, args=(0, procs[0], args_a)),
        threading.Thread(target=worker, args=(1, procs[1], args_b)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=45)
    assert not errors, errors
    return [r for r in results if r is not None]


def test_b8_concurrent_same_slug_and_different_slug_stdio_processes(tmp_path):
    # 1. 同 slug 屏障竞争：恰好 1 成功 1 失败，无临时文件残留
    r_same = _make_root(tmp_path / "same")
    res_same = _race_two_stdio_proposes(
        r_same, {**TEA, "title": "版本一"}, {**TEA, "title": "版本二"}
    )
    assert len(res_same) == 2
    succeeded = [r for r in res_same if not r.get("isError")]
    failed = [r for r in res_same if r.get("isError")]
    assert len(succeeded) == 1 and len(failed) == 1
    assert "已存在" in failed[0]["content"][0]["text"] or "REC-005" in failed[0]["content"][0]["text"]
    written = (r_same / record_path("tea")).read_bytes()
    doc = parse_document(written.decode("utf-8"))
    assert doc.error is None and doc.data["title"] in {"版本一", "版本二"}
    assert not list((r_same / "brain/memory").glob(".brain-tmp.*.tmp"))

    # 2. 不同合法 slug 屏障并发：均排队成功且通过全局 lint
    r_diff = _make_root(tmp_path / "diff")
    res_diff = _race_two_stdio_proposes(
        r_diff, {**TEA, "slug": "alpha", "title": "甲"}, {**TEA, "slug": "beta", "title": "乙"}
    )
    assert len(res_diff) == 2
    assert all(not r.get("isError") for r in res_diff), res_diff
    assert (r_diff / record_path("alpha")).is_file()
    assert (r_diff / record_path("beta")).is_file()
    assert run_cli("lint", "--root", r_diff).returncode == 0


def test_b8_write_lock_persists_with_stable_file_id_and_timeout(tmp_path, monkeypatch):
    root = _make_root(tmp_path)
    assert not (root / ".brain/write.lock").exists()

    # 首次写入后建立 0 字节 .brain/write.lock，后续读写锁文件不删且 (st_dev, st_ino) 恒定
    res1 = _sdk_call(root, "brain_propose", {**TEA, "slug": "first"})
    assert not res1.is_error
    lock_file = root / ".brain/write.lock"
    assert lock_file.is_file() and lock_file.stat().st_size == 0
    st1 = lock_file.lstat()

    res2 = _sdk_call(root, "brain_propose", {**TEA, "slug": "second"})
    assert not res2.is_error
    st2 = lock_file.lstat()
    assert os.path.samestat(st1, st2) and st2.st_size == 0

    # 另一进程持锁期间：短超时返回明确可重试锁忙错误，不修改任何文件
    holder, _ = _spawn_lock_holder(root)
    try:
        with pytest.raises(WriteLockBusyError, match="仓库写锁正被其他写入占用，请稍后重试"):
            apply_locked_record_create(
                root, record_path("blocked"), record("blocked").encode("utf-8"), lock_timeout=0.15
            )
        assert not (root / record_path("blocked")).exists()

        # 通过 MCP server 工具层验证锁忙 ToolError 文案
        monkeypatch.setattr("brainkit.mcp.tx.LOCK_TIMEOUT_SECONDS", 0.15)
        monkeypatch.setattr(
            server,
            "apply_locked_record_create",
            lambda r, rel, content: apply_locked_record_create(r, rel, content, lock_timeout=0.15),
        )
        with pytest.raises(ToolError, match="提议失败：仓库写锁正被其他写入占用，请稍后重试"):
            asyncio.run(server.create_server(root).call_tool("brain_propose", {**TEA, "slug": "busy"}))
        assert not (root / record_path("busy")).exists()
    finally:
        assert holder.stdin is not None
        holder.stdin.write("\n")
        holder.stdin.flush()
        holder.wait(timeout=10)

    # 释放后 File ID 依然不变且写入恢复正常
    st3 = lock_file.lstat()
    assert os.path.samestat(st1, st3)


def test_b8_lock_infrastructure_unavailable_fails_closed_immediately(tmp_path):
    # .brain/write.lock 是目录 -> F11b
    r1 = _make_root(tmp_path / "lockdir")
    (r1 / ".brain/write.lock").mkdir(parents=True)
    t0 = time.monotonic()
    with (
        pytest.raises(WriteLockUnavailableError, match="校验不可用：仓库写锁不可用"),
        write_lock(r1, timeout=3.0),
    ):
        pass
    assert time.monotonic() - t0 < 1.0  # 非锁忙错误不得等待超时

    # .brain/write.lock 是符号链接 -> F11b
    r2 = _make_root(tmp_path / "locklink")
    ext = write(tmp_path, "outside.lock", b"")
    (r2 / ".brain").mkdir()
    (r2 / ".brain/write.lock").symlink_to(ext)
    with (
        pytest.raises(WriteLockUnavailableError, match="校验不可用：仓库写锁不可用"),
        write_lock(r2, timeout=3.0),
    ):
        pass


# ---- B9: promote 锁外单次读同源、1 字节同长度同 mtime 改动拦截、链接替换与 warn ----


def test_b9_promote_single_read_and_byte_exact_recheck_with_same_len_and_mtime(tmp_path, monkeypatch, capsys):
    root = _make_root(tmp_path)
    draft_path = write(root, record_path("tea"), record("tea", status="draft", body="原始正文AAA\n"))

    # 1. 验证 read_record_snapshot 只读盘 1 次
    reads = 0
    real_read = Path.read_bytes

    def count_read(self):
        nonlocal reads
        if self.resolve() == draft_path.resolve():
            reads += 1
        return real_read(self)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_bytes", count_read)
        rel, raw, snap = read_record_snapshot(root, "mem.tea")
    assert reads == 1 and rel == record_path("tea") and raw == draft_path.read_bytes() and snap.status == "draft"

    # 2. 确认等待期间修改 1 字节但保持文件长度与 mtime 完全不变 -> 锁内逐字节复核拦截
    orig_st = draft_path.stat()
    mutated = raw.replace(b"AAA", b"AAB")
    assert len(mutated) == len(raw)

    def mutate_during_prompt(_prompt: str) -> str:
        draft_path.write_bytes(mutated)
        os.utime(draft_path, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        return "y"

    monkeypatch.setattr(sys, "stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", mutate_during_prompt)
    assert promote.main(["mem.tea", "--root", str(root)]) == 2
    assert "确认期间记录发生变化" in capsys.readouterr().err
    assert draft_path.read_bytes() == mutated  # 未覆盖新字节


def test_b9_promote_rejects_symlink_swap_concurrent_dup_and_emits_warn_to_stderr(tmp_path, monkeypatch, capsys):
    # 1. 确认期间目标被换成符号链接 -> 拒绝且不动外部文件
    r1 = _make_root(tmp_path / "swap")
    draft1 = write(r1, record_path("tea"), record("tea", status="draft"))
    outside = write(tmp_path, "victim.md", record("tea", status="draft"))
    outside_before = outside.read_bytes()

    def swap_to_symlink(_prompt: str) -> str:
        draft1.unlink()
        draft1.symlink_to(outside)
        return "y"

    monkeypatch.setattr(sys, "stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", swap_to_symlink)
    assert promote.main(["mem.tea", "--root", str(r1)]) == 2
    assert "校验不可用" in capsys.readouterr().err
    assert outside.read_bytes() == outside_before

    # 2. 确认期间另一进程新增重复 id -> 锁内 REC-005 拦截
    r2 = _make_root(tmp_path / "dup")
    draft2 = write(r2, record_path("tea"), record("tea", status="draft"))
    before2 = draft2.read_bytes()

    def insert_dup(_prompt: str) -> str:
        write(r2, record_path("other"), record("other", id="mem.tea"))
        return "y"

    monkeypatch.setattr(sys, "stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", insert_dup)
    assert promote.main(["mem.tea", "--root", str(r2)]) == 2
    assert "REC-005" in capsys.readouterr().err
    assert draft2.read_bytes() == before2

    # 3. 缺 updated 的草稿：绝不破坏第 1 行 ---，原字节不变
    r3 = _make_root(tmp_path / "noupd")
    draft3 = write(r3, record_path("tea"), record("tea", status="draft", updated=REMOVE))
    before3 = draft3.read_bytes()
    monkeypatch.setattr(sys, "stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _: "y")
    assert promote.main(["mem.tea", "--root", str(r3)]) == 2
    assert "REC-002" in capsys.readouterr().err
    assert draft3.read_bytes() == before3

    # 4. 带 warn 规则成功升级：stdout 末行含 "已升级：mem.tea"，stderr 含警告
    r4 = tmp_path / "warn_promote"
    rules = registry_rules("REC-", "FMT-")
    for item in rules:
        if item["id"] == "REC-003":
            item["severity"] = "warn"
    write(
        r4,
        "registry/rules.yaml",
        yaml.safe_dump({"version": 1, "skills": {}, "rules": rules}, allow_unicode=True, sort_keys=False),
    )
    draft4 = write(r4, record_path("tea"), record("tea", status="draft", title="长" * 121))
    monkeypatch.setattr(sys, "stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _: "y")
    assert promote.main(["mem.tea", "--root", str(r4)]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip().splitlines()[-1] == "已升级：mem.tea"
    assert "REC-003" in captured.err
    assert "status: active" in draft4.read_text(encoding="utf-8")


# ---- B10: 进程强杀锁自动释放、残留 .tmp 隔离、只读与链接/联接目标拒绝 ----


def test_b10_killed_holder_releases_lock_and_orphan_tmp_is_isolated(tmp_path):
    root = _make_root(tmp_path)
    holder, real_pid = _spawn_lock_holder(root, create_orphan_tmp=True)
    orphan = root / f"brain/memory/.brain-tmp.{real_pid}.orphan.tmp"
    assert orphan.is_file()

    # 强杀真实持锁进程（兼容 Windows venv 启动器双进程）：OS 必须自动释放写锁，且不自动删除残留 .tmp
    if real_pid != holder.pid:
        os.kill(real_pid, signal.SIGTERM)
    holder.kill()
    holder.wait(timeout=10)

    res = _sdk_call(root, "brain_propose", TEA)
    assert not res.is_error, res.content
    assert orphan.is_file()  # 不做自动通配符清理

    # 残留 .tmp 绝不干扰 search / get / lint
    found = json.loads(_sdk_call(root, "brain_search", {"query": "乌龙", "include_drafts": True}).content[0].text)
    assert [row["id"] for row in found["results"]] == ["mem.tea"]
    got = json.loads(_sdk_call(root, "brain_get", {"id": "mem.tea"}).content[0].text)
    assert got["id"] == "mem.tea"
    lint_res = run_cli("lint", "--root", root)
    assert lint_res.returncode == 0, lint_res.stdout + lint_res.stderr


def test_b10_gitignore_ignores_write_lock_and_tmp_files(tmp_path):
    repo = tmp_path / "gitrepo"
    git_init(repo)
    write(repo, ".gitignore", (REPO / ".gitignore").read_bytes())
    write(repo, ".brain/write.lock", b"")
    write(repo, "brain/memory/.brain-tmp.123.deadbeef.tmp", b"x")
    check = git(repo, "check-ignore", ".brain/write.lock", "brain/memory/.brain-tmp.123.deadbeef.tmp")
    lines = set(check.stdout.splitlines())
    assert ".brain/write.lock" in lines
    assert "brain/memory/.brain-tmp.123.deadbeef.tmp" in lines


def test_b10_readonly_target_and_junction_refused(tmp_path):
    # 1. Windows 只读目标拒绝覆盖（保留原字节）
    if os.name == "nt":
        r_ro = _make_root(tmp_path / "ro")
        ro_file = write(r_ro, record_path("tea"), record("tea", status="draft"))
        before = ro_file.read_bytes()
        os.chmod(ro_file, stat.S_IREAD)
        try:
            with pytest.raises(PublishUnavailableError, match="只读"):
                apply_locked_record_update(
                    r_ro,
                    record_path("tea"),
                    before,
                    lambda b: b.replace(b"status: draft", b"status: active"),
                )
            assert ro_file.read_bytes() == before
        finally:
            os.chmod(ro_file, stat.S_IWRITE | stat.S_IREAD)

    # 2. 父目录为联接/符号链接指向仓库外 -> 拒绝且外部目录零写入
    r_junc = _make_root(tmp_path / "junc")
    external_dir = tmp_path / "external_memory"
    external_dir.mkdir()
    _junction(r_junc / "brain/memory", external_dir)
    res_j = _sdk_call(r_junc, "brain_propose", TEA)
    assert res_j.is_error and "校验不可用" in res_j.content[0].text
    assert list(external_dir.iterdir()) == []

    # 3. 目标文件为符号链接指向仓库外 -> 拒绝且外部文件零改动
    r_sym = _make_root(tmp_path / "sym")
    ext_file = write(tmp_path, "ext.md", "external-secret\n")
    (r_sym / "brain/memory").mkdir(parents=True)
    (r_sym / record_path("tea")).symlink_to(ext_file)
    res_s = _sdk_call(r_sym, "brain_propose", TEA)
    assert res_s.is_error and "校验不可用" in res_s.content[0].text
    assert ext_file.read_text(encoding="utf-8") == "external-secret\n"
