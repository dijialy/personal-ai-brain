"""管理 Claude Code、Codex CLI 与 Antigravity 的用户级 Brain MCP 配置。"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from brainkit.gen.cli import Backups, linked, linked_parent
from brainkit.mcp.records import resolve_root

DEFAULT_SERVER_NAME = "brain"
MCP_VENV = ".venv-mcp"
_SERVER_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_RUNTIME_PROBE_CODE = (
    "import importlib.util, json, pathlib\n"
    "spec = importlib.util.find_spec('brainkit')\n"
    "origin = None\n"
    "if spec is not None:\n"
    "    origin = spec.origin\n"
    "    if not origin and spec.submodule_search_locations:\n"
    "        origin = next(iter(spec.submodule_search_locations), None)\n"
    "if not origin:\n"
    "    print(json.dumps({'importable': False, 'origin': None}))\n"
    "else:\n"
    "    print(json.dumps({'importable': True, 'origin': pathlib.Path(origin).resolve().as_posix()}))\n"
)


@dataclass(frozen=True)
class TargetSpec:
    """单个客户端的用户级 MCP 配置文件规格。"""

    name: str
    fmt: str  # "json" | "toml"
    relative_path: str
    container_key: str  # "mcpServers" | "mcp_servers"

    def resolve_path(self, home: Path) -> Path:
        return Path(os.path.abspath(home / self.relative_path))


TARGET_SPECS: dict[str, TargetSpec] = {
    "antigravity": TargetSpec(
        name="antigravity",
        fmt="json",
        relative_path=".gemini/config/mcp_config.json",
        container_key="mcpServers",
    ),
    "claude": TargetSpec(
        name="claude",
        fmt="json",
        relative_path=".claude.json",
        container_key="mcpServers",
    ),
    "codex": TargetSpec(
        name="codex",
        fmt="toml",
        relative_path=".codex/config.toml",
        container_key="mcp_servers",
    ),
}

SUPPORTED_TARGETS: tuple[str, ...] = tuple(sorted(TARGET_SPECS))


class _UnsupportedTomlLayout(ValueError):
    """目标 TOML 使用了内联表或点分键，无法按表段安全替换。"""


class ConfigBackups(Backups):
    """覆盖已有客户端 MCP 配置前按字节复制备份，不提前移走原文件。"""

    def _ensure_folder(self) -> Path:
        if self.folder is None:
            base = self.root / ".brain" / "backups" / datetime.now().strftime("%Y%m%d-%H%M%S")
            candidate = base
            suffix = 0
            while candidate.exists():
                suffix += 1
                candidate = base.with_name(f"{base.name}-{suffix}")
            if linked_parent(candidate) or linked(candidate):
                raise ValueError("备份路径包含链接，拒绝写入")
            candidate.mkdir(parents=True)
            self.folder = candidate
        return self.folder

    def copy_bytes(self, path: Path, target: str, raw: bytes) -> Path:
        folder = self._ensure_folder()
        dest = folder / "mcp-config" / target / path.name
        if linked_parent(dest) or linked(dest):
            raise ValueError("备份目标路径包含链接，拒绝写入")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("xb") as stream:
            stream.write(raw)
        return dest


def validate_server_name(server_name: str) -> str:
    if not isinstance(server_name, str) or not _SERVER_NAME_RE.fullmatch(server_name):
        raise ValueError(f"无效的 MCP 服务名：{server_name!r}（仅允许字母、数字、下划线和连字符）")
    return server_name


def normalize_targets(targets: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    if not targets:
        return SUPPORTED_TARGETS
    unknown = sorted({t for t in targets if t not in TARGET_SPECS})
    if unknown:
        raise ValueError(f"不支持的目标客户端：{', '.join(unknown)}（可选：{', '.join(SUPPORTED_TARGETS)}）")
    return tuple(sorted(set(targets)))


def venv_python(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def resolve_python_cmd(brain_root: Path, python: Path | str | None = None) -> str:
    """解析 MCP 服务启动所用的 Python 解释器路径（POSIX 格式）。"""
    if python is not None:
        return Path(python).resolve().as_posix()
    resolved_root = brain_root.resolve()
    dedicated = venv_python(resolved_root / MCP_VENV)
    if linked_parent(dedicated) or linked(dedicated):
        raise ValueError(f"MCP 解释器路径包含链接，拒绝使用：{dedicated}")
    if dedicated.is_file():
        return dedicated.as_posix()
    for rel in (Path(".venv/Scripts/python.exe"), Path(".venv/bin/python")):
        candidate = resolved_root / rel
        if candidate.is_file():
            return candidate.as_posix()
    return Path(sys.executable).resolve().as_posix()


def build_expected_entry(brain_root: Path, python_cmd: str) -> dict[str, Any]:
    """构造预期的 Brain MCP stdio 服务配置项。"""
    root_posix = brain_root.resolve().as_posix()
    return {
        "command": python_cmd,
        "args": ["-m", "brainkit", "mcp", "--root", root_posix],
    }


def editable_install_status(python_cmd: Path | str, brain_root: Path | str) -> dict[str, Any]:
    """只读检查指定解释器在仓库外、无 PYTHONPATH 时能否导入当前仓库的 brainkit。"""
    py_path = Path(python_cmd)
    root_resolved = Path(brain_root).resolve()
    py_posix = py_path.as_posix()
    if not py_path.is_file():
        return {
            "python": py_posix,
            "python_exists": False,
            "importable": False,
            "matches_root": False,
            "origin": None,
            "ok": False,
            "detail": f"指定的 Python 解释器不存在：{py_posix}",
        }

    clean_env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
    try:
        with tempfile.TemporaryDirectory() as outside_dir:
            proc = subprocess.run(
                [str(py_path), "-c", _RUNTIME_PROBE_CODE],
                cwd=outside_dir,
                env=clean_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "python": py_posix,
            "python_exists": True,
            "importable": False,
            "matches_root": False,
            "origin": None,
            "ok": False,
            "detail": f"执行解释器探测失败：{exc}",
        }

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        return {
            "python": py_posix,
            "python_exists": True,
            "importable": False,
            "matches_root": False,
            "origin": None,
            "ok": False,
            "detail": f"解释器探测退出码 {proc.returncode}：{err or '无错误输出'}",
        }

    try:
        payload = json.loads(proc.stdout.strip())
    except json.JSONDecodeError:
        return {
            "python": py_posix,
            "python_exists": True,
            "importable": False,
            "matches_root": False,
            "origin": None,
            "ok": False,
            "detail": "解释器探测输出无法解析为 JSON",
        }

    importable = bool(payload.get("importable"))
    origin = payload.get("origin") if isinstance(payload.get("origin"), str) else None
    matches_root = False
    if importable and origin:
        try:
            matches_root = Path(origin).resolve() == root_resolved / "brainkit" / "__init__.py"
        except OSError:
            matches_root = False

    if importable and matches_root:
        detail = f"仓库外无 PYTHONPATH 可正常导入当前仓库源码（{origin}）"
    elif importable:
        detail = f"brainkit 来源与目标源码不符：{origin}（预期 {root_resolved.as_posix()}/brainkit）"
    else:
        detail = (
            "仓库外找不到 brainkit。请用 brainkit setup --check 检查专用环境。"
            "手动维护的独立环境可使用 pip install -e . --no-deps，勿安装到开发环境。"
        )

    return {
        "python": py_posix,
        "python_exists": True,
        "importable": importable,
        "matches_root": matches_root,
        "origin": origin,
        "ok": importable and matches_root,
        "detail": detail,
    }


def _entry_matches(actual: Any, expected: dict[str, Any]) -> bool:
    if not isinstance(actual, dict):
        return False
    if set(actual.keys()) != {"command", "args"}:
        return False
    command = actual.get("command")
    args = actual.get("args")
    return (
        type(command) is str
        and command == expected["command"]
        and isinstance(args, list)
        and all(type(item) is str for item in args)
        and args == expected["args"]
    )


def _format_toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _render_toml_block(server_name: str, expected: dict[str, Any]) -> list[str]:
    args_rendered = ", ".join(_format_toml_string(arg) for arg in expected["args"])
    return [
        f"[mcp_servers.{server_name}]",
        f"command = {_format_toml_string(expected['command'])}",
        f"args = [{args_rendered}]",
    ]


def _parse_toml_header_path(line: str) -> tuple[str, ...] | None:
    try:
        parsed = tomllib.loads(line)
    except tomllib.TOMLDecodeError:
        return None
    path: list[str] = []
    cur: Any = parsed
    while True:
        if isinstance(cur, dict) and len(cur) == 1:
            key, val = next(iter(cur.items()))
            path.append(key)
            cur = val
        elif isinstance(cur, list) and len(cur) == 1 and isinstance(cur[0], dict):
            cur = cur[0]
            if not cur:
                break
        else:
            break
    return tuple(path) if path else None


def _scan_toml_sections(lines: list[str]) -> list[tuple[int, tuple[str, ...]]]:
    """扫描合法 TOML 行序列，定位所有顶层表头 `(行号, 键路径)`，忽略多行字符串与数组内部。"""
    sections: list[tuple[int, tuple[str, ...]]] = []
    in_ml_basic = False
    in_ml_literal = False
    bracket_depth = 0
    brace_depth = 0

    for idx, line in enumerate(lines):
        if not in_ml_basic and not in_ml_literal and bracket_depth == 0 and brace_depth == 0:
            stripped = line.lstrip()
            if stripped.startswith("["):
                header_path = _parse_toml_header_path(line)
                if header_path is not None:
                    sections.append((idx, header_path))
                    continue

        j = 0
        length = len(line)
        while j < length:
            if in_ml_basic:
                if line[j] == "\\":
                    j += 2
                    continue
                if line[j : j + 3] == '"""':
                    k = j
                    while k < length and line[k] == '"':
                        k += 1
                    in_ml_basic = False
                    j = k
                    continue
                j += 1
            elif in_ml_literal:
                if line[j : j + 3] == "'''":
                    k = j
                    while k < length and line[k] == "'":
                        k += 1
                    in_ml_literal = False
                    j = k
                    continue
                j += 1
            else:
                ch = line[j]
                if ch == "#":
                    break
                if line[j : j + 3] == '"""':
                    in_ml_basic = True
                    j += 3
                    continue
                if line[j : j + 3] == "'''":
                    in_ml_literal = True
                    j += 3
                    continue
                if ch == '"':
                    j += 1
                    while j < length:
                        if line[j] == "\\":
                            j += 2
                            continue
                        if line[j] == '"':
                            j += 1
                            break
                        j += 1
                    continue
                if ch == "'":
                    j += 1
                    while j < length and line[j] != "'":
                        j += 1
                    j += 1
                    continue
                if ch == "[":
                    bracket_depth += 1
                elif ch == "]":
                    bracket_depth = max(0, bracket_depth - 1)
                elif ch == "{":
                    brace_depth += 1
                elif ch == "}":
                    brace_depth = max(0, brace_depth - 1)
                j += 1
    return sections


def _section_body_end(lines: list[str], start: int, end: int, *, has_next: bool) -> int:
    """定位表段正文结束行，保留下一表段前的空行和紧贴下一表段的标题注释。"""
    if not has_next:
        return end
    cmt_start = end
    while cmt_start > start + 1 and lines[cmt_start - 1].lstrip().startswith("#"):
        cmt_start -= 1
    if cmt_start < end and cmt_start > start + 1 and lines[cmt_start - 1].strip() == "":
        tail_start = cmt_start
    else:
        tail_start = end
    while tail_start > start + 1 and lines[tail_start - 1].strip() == "":
        tail_start -= 1
    return tail_start


def _values_equal(left: Any, right: Any) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, float):
        if math.isnan(left) and math.isnan(right):
            return True
        return left == right
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return False
        return all(_values_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(_values_equal(a, b) for a, b in zip(left, right))
    return left == right


def _strip_toml_server(data: dict[str, Any], server_name: str, *, had_table: bool) -> dict[str, Any]:
    copied = copy.deepcopy(data)
    servers = copied.get("mcp_servers")
    if isinstance(servers, dict):
        servers.pop(server_name, None)
        if not had_table and not servers:
            copied.pop("mcp_servers", None)
    return copied


def _render_updated_toml(
    existing_text: str | None,
    old_data: dict[str, Any] | None,
    server_name: str,
    expected: dict[str, Any],
    *,
    replace_existing: bool,
) -> bytes:
    block_lines = _render_toml_block(server_name, expected)
    block_text = "\n".join(block_lines)

    if existing_text is None:
        rendered = block_text + "\n"
        parsed = tomllib.loads(rendered)
        if not _entry_matches(parsed.get("mcp_servers", {}).get(server_name), expected):
            raise _UnsupportedTomlLayout("新生成的 TOML 校验未通过")
        return rendered.encode("utf-8")

    normalized = existing_text.replace("\r\n", "\n").replace("\r", "\n")
    assert old_data is not None
    had_table = "mcp_servers" in old_data

    if not replace_existing:
        if not normalized.strip():
            rendered = block_text + "\n"
        else:
            rendered = normalized.rstrip("\n") + "\n\n" + block_text + "\n"
    else:
        lines = normalized.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        sections = _scan_toml_sections(lines)
        target_prefix = ("mcp_servers", server_name)
        matching = [
            idx
            for idx, (_, key_path) in enumerate(sections)
            if len(key_path) >= 2 and key_path[:2] == target_prefix
        ]
        if not matching:
            raise _UnsupportedTomlLayout(
                f"mcp_servers.{server_name} 不是独立表段定义（可能为内联表或点分键），拒绝覆盖"
            )
        exact = [idx for idx in matching if sections[idx][1] == target_prefix]
        primary_idx = exact[0] if exact else matching[0]
        matching_set = set(matching)

        out: list[str] = []
        cursor = 0
        for idx, (start, _) in enumerate(sections):
            if idx not in matching_set:
                continue
            end = sections[idx + 1][0] if idx + 1 < len(sections) else len(lines)
            has_next = idx + 1 < len(sections)
            out.extend(lines[cursor:start])
            tail_start = _section_body_end(lines, start, end, has_next=has_next)
            tail = lines[tail_start:end]
            if idx == primary_idx:
                out.extend(block_lines)
                out.extend(tail)
            else:
                has_comment = any(line.strip() != "" for line in tail)
                if has_comment:
                    trimmed_tail = list(tail)
                    while trimmed_tail and trimmed_tail[0].strip() == "" and (not out or out[-1].strip() == ""):
                        trimmed_tail.pop(0)
                    out.extend(trimmed_tail)
                elif has_next and out and out[-1].strip() != "":
                    out.append("")
                elif not out:
                    pass
            cursor = end
        out.extend(lines[cursor:])
        while out and out[-1].strip() == "":
            out.pop()
        rendered = "\n".join(out) + "\n"

    try:
        new_data = tomllib.loads(rendered)
    except tomllib.TOMLDecodeError as exc:
        raise _UnsupportedTomlLayout(f"合并后 TOML 语法无效（可能存在内联表冲突）：{exc}") from exc

    servers = new_data.get("mcp_servers")
    if not isinstance(servers, dict) or not _entry_matches(servers.get(server_name), expected):
        raise _UnsupportedTomlLayout(f"合并后 mcp_servers.{server_name} 校验未通过（可能存在重复定义）")

    stripped_old = _strip_toml_server(old_data, server_name, had_table=had_table)
    stripped_new = _strip_toml_server(new_data, server_name, had_table=had_table)
    if not _values_equal(stripped_old, stripped_new):
        raise _UnsupportedTomlLayout("合并前后其余 TOML 配置发生意外变化，拒绝写入")

    return rendered.encode("utf-8")


def _render_updated_json(
    old_data: dict[str, Any] | None,
    server_name: str,
    expected: dict[str, Any],
) -> bytes:
    data = {} if old_data is None else copy.deepcopy(old_data)
    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    servers[server_name] = copy.deepcopy(expected)
    rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    reparsed = json.loads(rendered)
    if not isinstance(reparsed, dict) or not _entry_matches(
        reparsed.get("mcpServers", {}).get(server_name), expected
    ):
        raise ValueError("生成的 JSON 校验未通过")
    return rendered.encode("utf-8")


def _inspect_target(
    spec: TargetSpec,
    path: Path,
    server_name: str,
    expected: dict[str, Any],
) -> tuple[str, str, bytes | None, str | None, dict[str, Any] | None]:
    """只读检查单个目标配置文件，返回 `(status, detail, raw, text, parsed)`。"""
    if linked_parent(path) or linked(path):
        return ("unmanaged", "路径或父目录包含符号链接或联接", None, None, None)
    if not path.exists():
        return ("missing", "配置文件不存在", None, None, None)
    if not path.is_file():
        return ("unmanaged", "目标路径不是普通文件", None, None, None)

    raw = path.read_bytes()
    if spec.fmt == "json":
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return ("unmanaged", "配置文件不是有效的 UTF-8 编码", raw, None, None)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            return ("unmanaged", f"JSON 语法无效：{exc.msg}", raw, text, None)
        if not isinstance(data, dict):
            return ("unmanaged", "JSON 顶层不是对象", raw, text, None)
    else:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return ("unmanaged", "配置文件不是有效的 UTF-8 编码", raw, None, None)
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            return ("unmanaged", f"TOML 语法无效：{exc}", raw, text, None)

    container_key = spec.container_key
    if container_key not in data:
        return ("missing", f"配置文件存在，尚未包含 {container_key}.{server_name}", raw, text, data)
    container = data[container_key]
    if not isinstance(container, dict):
        return ("unmanaged", f"{container_key} 字段不是对象", raw, text, data)
    if server_name not in container:
        return ("missing", f"配置文件存在，尚未配置 {server_name} 条目", raw, text, data)
    actual = container[server_name]
    if _entry_matches(actual, expected):
        return ("ok", "已配置且与预期一致", raw, text, data)
    return ("different", f"已存在 {server_name} 条目但配置与预期不同", raw, text, data)


def _atomic_write(path: Path, data: bytes) -> None:
    if linked_parent(path) or linked(path):
        raise ValueError(f"目标路径或其父目录包含链接，拒绝写入：{path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if linked_parent(path) or linked(path):
        raise ValueError(f"目标路径或其父目录包含链接，拒绝写入：{path}")

    existing_mode: int | None = None
    if path.exists():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"目标路径不是普通文件，拒绝写入：{path}")
        existing_mode = stat.S_IMODE(info.st_mode)

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if existing_mode is not None and os.name != "nt":
            os.chmod(tmp_path, existing_mode)
        if linked_parent(path) or linked(path):
            raise ValueError(f"写入前检测到链接变化，拒绝替换：{path}")
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def manage_mcp_configs(
    *,
    root: Path | str | None = None,
    target_root: Path | str | None = None,
    python: Path | str | None = None,
    targets: list[str] | tuple[str, ...] | None = None,
    server_name: str = DEFAULT_SERVER_NAME,
    write: bool = False,
    force: bool = False,
    verify_runtime: bool = False,
) -> dict[str, Any]:
    """检查或安全合并目标客户端的用户级 Brain MCP 配置。"""
    if force and not write:
        raise ValueError("--force 只能与 --write 同用")

    validated_server = validate_server_name(server_name)
    selected_targets = normalize_targets(targets)
    brain_root = resolve_root(root)
    home = Path(target_root).absolute() if target_root is not None else Path.home()
    python_cmd = resolve_python_cmd(brain_root, python)
    expected = build_expected_entry(brain_root, python_cmd)

    backups = ConfigBackups(brain_root)
    items: list[dict[str, str]] = []

    for target_name in selected_targets:
        spec = TARGET_SPECS[target_name]
        path = spec.resolve_path(home)
        status, detail, raw, text, parsed = _inspect_target(spec, path, validated_server, expected)

        if write and status != "ok":
            if status == "unmanaged":
                status = "refused"
                detail = f"{detail}，拒绝写入"
            elif status == "different" and not force:
                status = "refused"
                detail = f"{detail}，未指定 --force 拒绝覆盖"
            else:
                replace_existing = status == "different"
                try:
                    if spec.fmt == "json":
                        payload = _render_updated_json(parsed, validated_server, expected)
                    else:
                        payload = _render_updated_toml(
                            text,
                            parsed,
                            validated_server,
                            expected,
                            replace_existing=replace_existing,
                        )
                except _UnsupportedTomlLayout as exc:
                    status = "refused"
                    detail = str(exc)
                else:
                    if raw is not None:
                        backups.copy_bytes(path, target_name, raw)
                    _atomic_write(path, payload)
                    post_status, post_detail, _, _, _ = _inspect_target(
                        spec, path, validated_server, expected
                    )
                    status = post_status
                    if post_status == "ok":
                        detail = "已备份并更新且校验通过" if raw is not None else "已写入并校验通过"
                    else:
                        detail = f"写入后复检未通过：{post_detail}"

        items.append(
            {
                "target": target_name,
                "format": spec.fmt,
                "path": str(path),
                "status": status,
                "detail": detail,
            }
        )

    result: dict[str, Any] = {
        "version": 1,
        "server": validated_server,
        "command": expected["command"],
        "args": expected["args"],
        "items": items,
    }
    if verify_runtime:
        result["runtime"] = editable_install_status(python_cmd, brain_root)
    return result
