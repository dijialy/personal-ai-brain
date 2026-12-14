"""真实 stdio 会话及协议字节；分别验证 SDK 与逐行 JSON-RPC 客户端。"""

import asyncio
import json
import subprocess
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.acceptance._util import cli_env, record, record_path, write


async def sdk_search(root, stderr):
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "brainkit", "mcp", "--root", str(root)], env=cli_env()
    )
    async with stdio_client(params, errlog=stderr) as (read, send), ClientSession(read, send) as session:
        await session.initialize()
        result = await session.call_tool("brain_search", {"query": "测试"})
        assert not result.is_error
        return json.loads(result.content[0].text)


def wire_search(root, stdout_path, stderr_path):
    # 每次读取一条完整响应后才发送下一条请求，保存未经重编码的协议字节。
    with (
        stdout_path.open("wb") as transcript,
        stderr_path.open("wb") as stderr,
        subprocess.Popen(
            [sys.executable, "-m", "brainkit", "mcp", "--root", str(root)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            env=cli_env(),
        ) as proc,
    ):

        def send(message):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
            proc.stdin.flush()

        def receive(expected_id):
            line = proc.stdout.readline()
            transcript.write(line)
            response = json.loads(line)
            assert response["jsonrpc"] == "2.0" and response["id"] == expected_id
            return response["result"]

        try:
            send(
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "brain-acceptance", "version": "1"},
                    },
                }
            )
            assert "tools" in receive(1)["capabilities"]
            send({"method": "notifications/initialized"})
            send(
                {
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "brain_search", "arguments": {"query": "测试"}},
                }
            )
            result = receive(2)
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise
        tail = proc.stdout.read()
        transcript.write(tail)
        assert not tail and proc.returncode == 0
        assert not result.get("isError")
        return json.loads(result["content"][0]["text"])


@pytest.mark.parametrize("state", ["normal", "partial", "all_bad"])
def test_stdio_scan(tmp_path, state):
    root = tmp_path / "fixture"
    files = []
    if state != "all_bad":
        files.append(write(root, record_path("good"), record("good")))
    if state != "normal":
        files.append(write(root, record_path("secret-draft"), b"---\nprivate: [SECRET-CONTENT\n---\n"))
    before = {path: path.read_bytes() for path in files}
    with (tmp_path / "sdk.stderr.log").open("wb") as log:
        result = asyncio.run(sdk_search(root, log))
    stdout, stderr = tmp_path / "wire.stdout.jsonl", tmp_path / "wire.stderr.log"
    assert wire_search(root, stdout, stderr) == result
    rows = (
        []
        if state == "all_bad"
        else [
            {
                "id": "mem.good",
                "title": "测试记录 good",
                "status": "active",
                "type": "memory",
                "updated": "2026-12-02",
                "path": record_path("good"),
                "snippet": "mem.good\n测试记录 good\n\n\n正文内容。\n",
            }
        ]
    )
    expected = {"results": rows}
    if state != "normal":
        expected.update(partial=True, diagnostics={"invalid": 1})
    assert result == expected
    assert b"secret-draft" not in stdout.read_bytes() and b"SECRET-CONTENT" not in stdout.read_bytes()
    for log in (stderr, tmp_path / "sdk.stderr.log"):
        detail = log.read_bytes()
        assert detail.count(b"brain scan: invalid") == (0 if state == "normal" else 1)
        if state != "normal":
            assert record_path("secret-draft").encode() in detail and b"line=" in detail
        assert b"SECRET-CONTENT" not in detail
    assert {path: path.read_bytes() for path in root.rglob("*.md")} == before
