"""单命令初始化与检查 Brain MCP 运行环境、全局规则/技能、三端 MCP 配置与项目桥接。"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import sysconfig
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from brainkit.gen.cli import generate, linked, linked_parent
from brainkit.mcp.records import SearchableRecord, resolve_root, scan_searchable
from brainkit.mcp.tx import PublishUnavailableError, WriteLockBusyError, WriteLockUnavailableError
from brainkit.mcp_config.config import MCP_VENV, manage_mcp_configs, venv_python
from brainkit.project.context import match_project_by_cwd
from brainkit.project.sync import init_project_record, sync_project

_SYNC_OK_STATUSES = frozenset({"ok", "orphan", "skipped_no_agents"})
_GEN_OK_STATUSES = frozenset({"ok", "orphan"})


def _venv_site_packages(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Lib" / "site-packages"
    return next(
        venv_dir.glob("lib/python*/site-packages"),
        venv_dir / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages",
    )


def _resolve_dev_site_packages(brain_root: Path) -> Path:
    candidate = _venv_site_packages(brain_root / ".venv")
    if not candidate.is_dir():
        prefix_site = _venv_site_packages(Path(sys.prefix).resolve())
        if prefix_site.is_dir():
            candidate = prefix_site
        else:
            purelib = sysconfig.get_path("purelib")
            candidate = Path(purelib) if purelib else prefix_site
    return candidate.resolve() if candidate.exists() else candidate


def ensure_mcp_venv(brain_root: Path, venv_dir: Path, *, apply: bool) -> dict[str, str]:
    """检查或离线创建专用 MCP venv（--without-pip + .pth），不跟随任何链接。"""
    abs_venv = Path(os.path.abspath(venv_dir))
    if linked(abs_venv) or linked_parent(abs_venv):
        raise ValueError(f"MCP venv 路径包含符号链接或目录联接，拒绝操作：{venv_dir}")

    resolved_brain = Path(brain_root).resolve()
    resolved_venv = abs_venv.resolve()
    dev_site_packages = _resolve_dev_site_packages(resolved_brain)

    def _expected_pth_bytes(site_pkg: Path) -> bytes:
        lines = [str(resolved_brain)]
        if dev_site_packages.is_dir():
            resolved_target_site = site_pkg.resolve() if site_pkg.exists() else site_pkg
            if dev_site_packages != resolved_target_site:
                lines.append(str(dev_site_packages))
                lines.append(f"import site; site.addsitedir({json.dumps(str(dev_site_packages))})")
        return ("\n".join(lines) + "\n").encode("utf-8")

    def _inspect() -> tuple[str, Path, Path, Path]:
        py_path = venv_python(resolved_venv)
        site_packages = _venv_site_packages(resolved_venv)
        pth_path = site_packages / "brainkit_mcp.pth"
        if linked_parent(py_path) or linked(py_path) or linked_parent(pth_path) or linked(pth_path):
            raise ValueError(f"MCP venv 内部包含链接，拒绝操作：{resolved_venv}")
        if not py_path.is_file():
            return "missing", py_path, site_packages, pth_path
        expected = _expected_pth_bytes(site_packages)
        if not pth_path.is_file():
            return "stale", py_path, site_packages, pth_path
        try:
            current = pth_path.read_bytes()
        except OSError:
            return "stale", py_path, site_packages, pth_path
        if current != expected:
            return "stale", py_path, site_packages, pth_path
        return "ok", py_path, site_packages, pth_path

    status, py_path, site_packages, pth_path = _inspect()
    if apply and status != "ok":
        if not py_path.is_file():
            subprocess.run(
                [sys.executable, "-m", "venv", "--copies", "--without-pip", str(resolved_venv)],
                check=True,
                capture_output=True,
            )
            site_packages = _venv_site_packages(resolved_venv)
            pth_path = site_packages / "brainkit_mcp.pth"
        if linked(site_packages) or linked_parent(pth_path) or linked(pth_path):
            raise ValueError(f"MCP venv 目标路径包含链接，拒绝写入：{pth_path}")
        site_packages.mkdir(parents=True, exist_ok=True)
        pth_path.write_bytes(_expected_pth_bytes(site_packages))
        status, py_path, site_packages, pth_path = _inspect()

    return {
        "status": status,
        "venv": resolved_venv.as_posix(),
        "python": py_path.as_posix(),
        "pth": pth_path.as_posix(),
    }


def probe_mcp_handshake(python_cmd: Path, brain_root: Path) -> dict[str, Any]:
    """在仓库外无 PYTHONPATH 环境中通过真实 stdio JSON-RPC 探测 brain_list_projects。"""
    py_path = Path(python_cmd)
    resolved_brain = Path(brain_root).resolve()
    if not py_path.is_file():
        return {"ok": False, "projects_count": 0, "detail": f"解释器不存在：{py_path.as_posix()}"}

    clean_env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
    try:
        with tempfile.TemporaryDirectory() as outside_dir, tempfile.TemporaryFile() as stderr:
            proc = subprocess.Popen(
                [str(py_path), "-m", "brainkit", "mcp", "--root", str(resolved_brain)],
                cwd=outside_dir,
                env=clean_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
            )
            assert proc.stdin is not None and proc.stdout is not None
            timed_out = False

            def _kill_on_timeout() -> None:
                nonlocal timed_out
                timed_out = True
                proc.kill()

            timer = threading.Timer(15.0, _kill_on_timeout)
            timer.start()
            protocol_error: str | None = None
            init_result: dict[str, Any] = {}
            call_result: dict[str, Any] = {}
            try:
                def _send(message: dict[str, Any]) -> None:
                    proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode("utf-8") + b"\n")
                    proc.stdin.flush()

                def _receive(expected_id: int) -> dict[str, Any]:
                    line = proc.stdout.readline()
                    if not line:
                        raise ValueError(f"MCP 服务提前关闭输出（期望 id={expected_id}）")
                    response = json.loads(line.decode("utf-8"))
                    if response.get("jsonrpc") != "2.0" or response.get("id") != expected_id:
                        raise ValueError(f"MCP 响应 id 不匹配：{response!r}")
                    if "error" in response:
                        raise ValueError(f"MCP 返回错误：{response['error']}")
                    result = response.get("result")
                    if not isinstance(result, dict):
                        raise TypeError("MCP 响应缺少 result 对象")
                    return result

                _send(
                    {
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-11-25",
                            "capabilities": {},
                            "clientInfo": {"name": "brain-setup", "version": "1"},
                        },
                    }
                )
                init_result = _receive(1)
                if "tools" not in init_result.get("capabilities", {}):
                    protocol_error = "MCP initialize 未声明 tools 能力"
                else:
                    _send({"method": "notifications/initialized"})
                    _send(
                        {
                            "id": 2,
                            "method": "tools/call",
                            "params": {"name": "brain_list_projects", "arguments": {}},
                        }
                    )
                    call_result = _receive(2)
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                protocol_error = f"MCP 握手失败：{exc}"
            finally:
                timer.cancel()
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    proc.kill()
                    proc.wait(timeout=5)
                proc.stdout.close()

            if timed_out:
                return {"ok": False, "projects_count": 0, "detail": "MCP 握手超时（>15s）"}
            if protocol_error or proc.returncode:
                size = stderr.seek(0, os.SEEK_END)
                stderr.seek(max(0, size - 4096))
                tail = stderr.read().decode("utf-8", errors="replace").strip()
                detail = protocol_error or f"MCP 进程退出码 {proc.returncode}"
                if tail:
                    detail += f"\n{tail}"
                return {"ok": False, "projects_count": 0, "detail": detail}
            if call_result.get("isError"):
                return {"ok": False, "projects_count": 0, "detail": "brain_list_projects 返回 isError"}
            content = call_result.get("content")
            if not isinstance(content, list) or not content or not isinstance(content[0], dict):
                return {"ok": False, "projects_count": 0, "detail": "brain_list_projects 返回内容为空"}
            payload = json.loads(content[0].get("text", ""))
            if not isinstance(payload, dict) or not isinstance(payload.get("projects"), list):
                return {"ok": False, "projects_count": 0, "detail": "brain_list_projects 缺少 projects 列表"}
            result = {
                "ok": True,
                "projects_count": len(payload["projects"]),
                "detail": "跨目录无 PYTHONPATH 真实 MCP 握手通过",
            }
            if payload.get("partial"):
                result.update(partial=True, diagnostics=payload["diagnostics"])
                result["detail"] += f"，部分记录未能读取 {payload['diagnostics']}"
            return result
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        return {"ok": False, "projects_count": 0, "detail": f"MCP 握手失败：{exc}"}


def _load_registered_projects(brain_root: Path) -> list[SearchableRecord]:
    return [
        item
        for item in scan_searchable(brain_root)
        if isinstance(item, SearchableRecord) and item.type == "project" and item.status != "deprecated"
    ]


def run_setup(
    root: Path | str | None = None,
    target_root: Path | str | None = None,
    mcp_venv: Path | str | None = None,
    projects: list[str] | tuple[str, ...] = (),
    apply: bool = False,
    adopt: bool = False,
    force: bool = False,
    verify_handshake: bool = True,
) -> dict[str, Any]:
    """执行只读检查（apply=False）或一站式安装/修复（apply=True）。"""
    if not apply and (adopt or force):
        raise ValueError("--adopt 和 --force 只能与 --apply 同用")

    brain_root = resolve_root(root)
    venv_path = Path(mcp_venv) if mcp_venv is not None else brain_root / MCP_VENV
    venv_info = ensure_mcp_venv(brain_root, venv_path, apply=apply)

    gen_items = generate(
        SimpleNamespace(
            root=str(brain_root),
            target_root=str(target_root) if target_root is not None else None,
            write=apply,
            adopt=adopt,
            force=force,
        )
    )

    mcp_result = manage_mcp_configs(
        root=brain_root,
        target_root=target_root,
        python=venv_info["python"],
        write=apply,
        force=force,
        verify_runtime=verify_handshake and venv_info["status"] == "ok",
    )

    project_results: list[dict[str, Any]] = []
    if projects:
        registered_projects = _load_registered_projects(brain_root)
        for proj_dir in projects:
            proj_input = Path(os.path.abspath(proj_dir))
            sync_items = sync_project(proj_input, write=apply)
            proj_path = proj_input.resolve()
            matched = match_project_by_cwd(registered_projects, str(proj_path))
            registered = matched is not None
            if not registered and apply:
                init_project_record(brain_root, proj_path, status="draft")
                registered = True
                registered_projects = _load_registered_projects(brain_root)
            project_results.append(
                {
                    "path": str(proj_path),
                    "registered": registered,
                    "sync_items": sync_items,
                }
            )

    if not verify_handshake:
        handshake = {"ok": False, "skipped": True, "detail": "已跳过 MCP 握手校验"}
    elif venv_info["status"] == "missing":
        handshake = {"ok": False, "detail": "专用 .venv-mcp 尚未创建"}
    elif venv_info["status"] != "ok":
        handshake = {"ok": False, "detail": "专用 .venv-mcp 尚未就绪"}
    elif not mcp_result["runtime"]["ok"]:
        handshake = {"ok": False, "detail": mcp_result["runtime"]["detail"]}
    else:
        handshake = probe_mcp_handshake(Path(venv_info["python"]), brain_root)

    ok = (
        venv_info["status"] == "ok"
        and all(item["status"] in _GEN_OK_STATUSES for item in gen_items)
        and all(item["status"] == "ok" for item in mcp_result["items"])
        and all(
            proj["registered"]
            and all(sync_item["status"] in _SYNC_OK_STATUSES for sync_item in proj["sync_items"])
            for proj in project_results
        )
        and (handshake["ok"] if verify_handshake else True)
    )

    return {
        "version": 1,
        "mode": "apply" if apply else "check",
        "ok": ok,
        "venv": venv_info,
        "gen": gen_items,
        "mcp_config": mcp_result["items"],
        "projects": project_results,
        "handshake": handshake,
    }


def _print_text(result: dict[str, Any]) -> None:
    label = "三端接入检查" if result["mode"] == "check" else "三端接入"
    status = "通过" if result["ok"] else "需要处理"
    hs = result["handshake"]
    if hs.get("skipped"):
        status += "，已跳过握手"
    elif hs.get("partial"):
        status += "，记录扫描不完整"
    print(f"{label} · {status}")
    venv = result["venv"]
    print(f"专用解释器 [{venv['status']}] {venv['python']}")
    gen = result["gen"]
    configs = result["mcp_config"]
    current = sum(i["status"] == "ok" for i in gen)
    configured = sum(i["status"] == "ok" for i in configs)
    print(f"规则和技能已同步 {current}/{len(gen)} 项，MCP 配置一致 {configured}/{len(configs)} 项")
    reasons = {
        "drift": "检测到本地改动，请先核对差异",
        "stale": "仓库源文件已更新",
        "missing": "尚未生成",
        "unmanaged": "目标未由 Brain 管理",
        "refused": "为保护现有文件，已拒绝覆盖",
        "orphan": "仓库已无对应技能，保留本地副本",
    }
    for item in gen:
        state = item["status"]
        if state != "ok":
            print(f"- {item['target']} [{state}] {reasons[state]}  {item['path']}")
    for item in configs:
        if item["status"] != "ok":
            print(f"- {item['target']} [{item['status']}] {item['detail']}  {item['path']}")
    for proj in result["projects"]:
        reg_text = "已注册" if proj["registered"] else "未注册"
        print(f"项目 [{reg_text}] {proj['path']}")
        for sync_item in proj["sync_items"]:
            if sync_item["status"] != "ok":
                print(f"  桥接 [{sync_item['status']}] {sync_item['path']}")
    hs_status = "ok" if hs["ok"] else ("skipped" if hs.get("skipped") else "fail")
    count = f"，读到 {hs['projects_count']} 个项目" if hs["ok"] else ""
    print(f"handshake {hs_status} ({hs['detail']}{count})")
    print(f"overall {'ok' if result['ok'] else 'fail'}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="brainkit setup",
        description="一站式检查或配置 Brain MCP 专用环境、全局规则/技能、三端 MCP 与项目桥接",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="只读检查当前配置与运行环境状态")
    mode.add_argument("--apply", action="store_true", help="离线创建/更新配置并执行真实握手校验")
    parser.add_argument("--root", help="Brain 仓库根目录（默认向上查找 brain.toml）")
    parser.add_argument("--target-root", help="替换用户家目录 ~（测试与沙箱隔离使用）")
    parser.add_argument("--mcp-venv", help="指定专用 MCP venv 路径（默认 <root>/.venv-mcp）")
    parser.add_argument(
        "--projects",
        nargs="*",
        default=(),
        help="可选：需要检查/注册并同步桥接文件的项目目录列表",
    )
    parser.add_argument("--adopt", action="store_true", help="与 --apply 同用，接管已有规则/技能目标")
    parser.add_argument("--force", action="store_true", help="与 --apply 同用，覆盖漂移规则或差异 MCP 条目")
    parser.add_argument("--skip-handshake", action="store_true", help="跳过仓库外 stdio MCP 握手探测")
    parser.add_argument("--format", choices=("text", "json"), default="text", help="输出格式")
    return parser


def main(argv: list[str]) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.check and (args.adopt or args.force):
        parser.error("--adopt 和 --force 只能与 --apply 同用")

    try:
        result = run_setup(
            root=args.root,
            target_root=args.target_root,
            mcp_venv=args.mcp_venv,
            projects=args.projects,
            apply=args.apply,
            adopt=args.adopt,
            force=args.force,
            verify_handshake=not args.skip_handshake,
        )
    except (
        OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError,
        WriteLockBusyError, WriteLockUnavailableError, PublishUnavailableError,
    ) as exc:
        print(f"setup 失败：{exc}", file=sys.stderr)
        return 2

    if args.format == "json":
        print(json.dumps(result, ensure_ascii=False))
    else:
        _print_text(result)
    return 0 if result["ok"] else 1
