"""规则表结构、样例与 Skill 配对的确定性检查。"""

import importlib
import json
import re

import yaml

from brainkit.api import Violation
from brainkit.registry import load_registry
from brainkit.runner import run_lint

REGISTRY = "registry/rules.yaml"
RULE_ID = re.compile(r"\b[A-Z]{3}-\d{3}\b")


def _read(ctx):
    if not (ctx.root / REGISTRY).is_file():
        return None, [], {}
    try:
        text = ctx.read_text(REGISTRY)
        data = yaml.safe_load(text)
        node = yaml.compose(text)
    except (yaml.YAMLError, ValueError, TypeError):
        return None, [], {}
    lines, skills = [], {}
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            if key.value == "rules" and isinstance(value, yaml.SequenceNode):
                for item in value.value:
                    line = 1
                    if isinstance(item, yaml.MappingNode):
                        for field, field_value in item.value:
                            if field.value == "id":
                                line = field.start_mark.line + 1
                    lines.append(line)
            if key.value == "skills" and isinstance(value, yaml.MappingNode):
                skills = {k.value: k.start_mark.line + 1 for k, v in value.value}
    return data, lines, skills


def _violation(ctx, line, key, message):
    return Violation(ctx.rule.id, REGISTRY, line, 1, message, key)


def _rules(data):
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
        return []
    return data["rules"]


def _entries(data, lines):
    return [(r, lines[i] if i < len(lines) else 1) for i, r in enumerate(_rules(data)) if isinstance(r, dict)]


def check_registry(ctx):
    if REGISTRY not in ctx.files:
        return []
    data, lines, skills = _read(ctx)
    found = []
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
        return [_violation(ctx, 1, "structure", "规则表必须是 YAML 映射，rules 必须是列表")]
    if type(data.get("version")) is not int or data["version"] != 1:
        found.append(_violation(ctx, 1, "version", "规则表 version 必须是整数 1"))
    skill_map = data.get("skills", {})
    if not isinstance(skill_map, dict):
        found.append(_violation(ctx, 1, "skills", "skills 必须是映射"))
    else:
        for name, config in skill_map.items():
            if (
                not isinstance(name, str)
                or not isinstance(config, dict)
                or type(config.get("normative")) is not bool
            ):
                found.append(
                    _violation(
                        ctx, skills.get(name, 1), f"skill:{name}", "skill 必须有布尔类型的 normative 字段"
                    )
                )
    seen = set()
    for i, rule in enumerate(data["rules"]):
        line = lines[i] if i < len(lines) else 1
        if not isinstance(rule, dict):
            found.append(_violation(ctx, line, f"entry:{i}", "规则条目必须是映射"))
            continue
        rid = rule.get("id")
        label = str(rid)
        errors = []
        if not isinstance(rid, str) or not re.fullmatch(r"[A-Z]{3}-\d{3}", rid):
            errors.append("id 必须符合 AAA-001 格式")
        if label in seen:
            errors.append("id 重复")
        seen.add(label)
        if not isinstance(rule.get("title"), str) or not rule["title"].strip():
            errors.append("title 必须是非空字符串")
        for field, choices, default in (
            ("severity", ("error", "warn"), None),
            ("status", ("active", "proposed", "retired"), None),
            ("fixtures", ("required", "acceptance"), "required"),
            ("report", ("changed", "always"), "changed"),
        ):
            if rule.get(field, default) not in choices:
                errors.append(f"{field} 取值不合法")
        if rule.get("skill") is not None and (
            not isinstance(rule["skill"], str) or not rule["skill"].strip()
        ):
            errors.append("skill 必须是非空字符串或 null")
        paths = rule.get("paths")
        if (
            not isinstance(paths, list)
            or not paths
            or any(
                not isinstance(p, str)
                or not p
                or "\\" in p
                or p.startswith("/")
                or re.match(r"^[A-Za-z]:", p)
                or ".." in p.split("/")
                for p in paths
            )
        ):
            errors.append("paths 必须是非空的相对 POSIX glob 列表")
        try:
            module, name = rule["check"].split(":")
            if not callable(getattr(importlib.import_module(module), name)):
                raise TypeError("不可调用")
        except (ImportError, AttributeError, ValueError, TypeError, KeyError):
            errors.append("check 必须指向可导入且可调用的 模块:函数")
        acceptance = rule.get("acceptance_test")
        if rule.get("fixtures", "required") == "acceptance":
            if label.split("-")[0] not in {"REG", "LNT", "BAS", "GEN"}:
                errors.append("只有 REG、LNT、BAS、GEN 域允许 acceptance 样例")
            if not isinstance(acceptance, str) or not re.fullmatch(
                r"tests/acceptance/[^:]+\.py::[A-Za-z_]\w*", acceptance
            ):
                errors.append("acceptance_test 必须指定验收测试文件和函数")
            else:
                path, function = acceptance.split("::")
                if not (ctx.root / path).is_file() or not re.search(
                    rf"\bdef {re.escape(function)}\(", ctx.read_text(path)
                ):
                    errors.append("acceptance_test 指定的文件或测试函数不存在")
        elif acceptance is not None:
            errors.append("fixtures 为 required 时 acceptance_test 必须为 null")
        for error in errors:
            found.append(_violation(ctx, line, f"{label}:{error.split()[0]}", f"{label}：{error}"))
    return sorted(found, key=Violation.sort_key)


def check_fixtures(ctx):
    if REGISTRY not in ctx.files:
        return []
    data, lines, _ = _read(ctx)
    registry = load_registry(ctx.root / REGISTRY)
    found = []
    for rule, line in _entries(data, lines):
        if rule.get("status") != "active" or rule.get("fixtures", "required") != "required":
            continue
        rid = rule.get("id")
        for kind in ("pass", "fail"):
            folder = ctx.root / "tests/rules" / str(rid) / kind
            cases = sorted(p for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []
            if not cases:
                rel = folder.relative_to(ctx.root).as_posix()
                found.append(_violation(ctx, line, f"{rid}:{kind}", f"{rid} 样例目录 {rel} 缺少用例"))
            for case in cases:
                rel = case.relative_to(ctx.root).as_posix()
                try:
                    if rid == ctx.rule.id:
                        raise ValueError("REG-002 必须使用 acceptance，不能递归执行自身样例")
                    result = run_lint(case, registry, rule_ids=[rid])
                    violations = [v for v in result.violations if v["rule"] == rid]
                    if bool(violations) != (kind == "fail"):
                        raise ValueError("正反样例的违规数量不符合预期")
                    expectation = case / "expect.json"
                    if expectation.is_file():
                        expected = json.loads(expectation.read_bytes().decode("utf-8"))
                        actual = [{"path": v["path"], "line": v["line"]} for v in violations]
                        if expected != {"violations": actual}:
                            raise ValueError("expect.json 与实际违规路径、行号不一致")
                except (RuntimeError, ValueError, TypeError, OSError) as exc:
                    found.append(_violation(ctx, line, f"{rid}:{rel}", f"{rid} 样例 {rel} 检查失败：{exc}"))
    return sorted(found, key=Violation.sort_key)


def check_skill_mentions(ctx):
    if REGISTRY not in ctx.files:
        return []
    data, lines, _ = _read(ctx)
    found = []
    for rule, line in _entries(data, lines):
        if rule.get("status") != "active" or rule.get("skill") is None:
            continue
        rid, skill = str(rule.get("id")), rule["skill"]
        path = f"brain/skills/{skill}/SKILL.md"
        if not (ctx.root / path).is_file() or rid not in RULE_ID.findall(ctx.record(path).body):
            found.append(
                _violation(ctx, line, f"{rid}:{skill}", f"{rid} 指向的 {path} 必须存在且正文包含该编号")
            )
    return sorted(found, key=Violation.sort_key)


def check_unknown_mentions(ctx):
    data, lines, _ = _read(ctx)
    if data is None:
        return []
    entries = _entries(data, lines)
    valid = {r.get("id") for r, _ in entries if isinstance(r.get("id"), str) and r.get("status") != "retired"}
    locations = {str(r.get("id")): line for r, line in entries}
    found = []
    for path in ctx.files:
        for rid in sorted(set(RULE_ID.findall(ctx.record(path).body)) - valid):
            found.append(
                _violation(
                    ctx,
                    locations.get(rid, 1),
                    f"{path}:{rid}",
                    f"{path} 正文引用的 {rid} 必须在规则表中且未作废",
                )
            )
    return sorted(found, key=Violation.sort_key)


def check_normative(ctx):
    if REGISTRY not in ctx.files:
        return []
    data, lines, _ = _read(ctx)
    if not isinstance(data, dict) or not isinstance(data.get("skills", {}), dict):
        return []
    referenced = [r.get("skill") for r, _ in _entries(data, lines) if r.get("status") == "active"]
    found = []
    for skill, config in data.get("skills", {}).items():
        if isinstance(config, dict) and config.get("normative") is True and skill not in referenced:
            found.append(
                _violation(ctx, 1, f"skill:{skill}", f"规范性 skill {skill} 必须被至少一条 active 规则引用")
            )
    return sorted(found, key=Violation.sort_key)
