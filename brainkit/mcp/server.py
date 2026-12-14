"""通过 stdio 提供记录查询与草稿提议。"""

import argparse
import json
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import date
from typing import Any

import yaml
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from brainkit.mcp.records import (
    TYPES,
    ReadError,
    ScanIssue,
    ValidationRejectedError,
    VerificationUnavailableError,
    get_json_record,
    resolve_root,
    scan_searchable,
    target,
)
from brainkit.mcp.tx import (
    PublishUnavailableError,
    TargetExistsError,
    WriteLockBusyError,
    WriteLockUnavailableError,
    apply_locked_record_create,
)
from brainkit.project.context import build_project_context, list_projects


def _log_unavailable(code: str, detail: str) -> None:
    safe_detail = json.dumps(detail, ensure_ascii=True)
    print(f"brain validate unavailable: {code} {safe_detail}", file=sys.stderr)


def create_server(root):
    server = MCPServer("Personal AI Brain", log_level="WARNING")

    @server.tool()
    def brain_search(
        query: str,
        type: str | None = None,
        project: str | None = None,
        include_drafts: bool = True,
        limit: int = 10,
    ) -> dict:
        """按所有关键词搜索记录，默认返回 active 与 draft 记录；传 include_drafts=False 仅返回 active。"""
        if type is not None and type not in TYPES:
            raise ToolError("搜索失败：type 必须是 memory、knowledge、experience 或 project")
        if limit < 1:
            raise ToolError("搜索失败：limit 必须大于零")
        terms = query.casefold().split()
        if not terms:
            raise ToolError("搜索失败：query 必须包含至少一个非空白字符")
        hits = []
        counts = Counter()
        try:
            for item in scan_searchable(root):
                if isinstance(item, ScanIssue):
                    counts[item.kind] += 1
                    continue
                if item.status not in ({"active", "draft"} if include_drafts else {"active"}):
                    continue
                if type is not None and item.type != type:
                    continue
                if project is not None and project not in item.projects:
                    continue
                text = "\n".join([item.id, item.title, " ".join(item.tags), item.body])
                folded = text.casefold()
                if not all(term in folded for term in terms):
                    continue
                # 用原始字符串的字符位置截取，兼容大小写折叠后长度变化的字符。
                offset = min((folded.find(t) for t in terms), default=0)
                position, consumed = 0, 0
                for i, character in enumerate(text):
                    if consumed >= offset:
                        position = i
                        break
                    consumed += len(character.casefold())
                start = max(0, position - 40)
                row = {
                    "id": item.id,
                    "type": item.type,
                    "title": item.title,
                    "status": item.status,
                    "updated": item.updated,
                    "path": item.path,
                    "snippet": text[start : start + 160],
                }
                hits.append((any(t in item.title.casefold() for t in terms), row))
        except ReadError as exc:
            raise ToolError(f"搜索失败：{exc}") from exc
        hits.sort(key=lambda hit: hit[1]["id"])
        hits.sort(key=lambda hit: hit[1]["updated"] or "", reverse=True)
        hits.sort(key=lambda hit: hit[0], reverse=True)
        result = {"results": [row for _, row in hits[: min(limit, 50)]]}
        if counts:
            result.update(partial=True, diagnostics=dict(counts))
        return result

    @server.tool()
    def brain_get(id: str) -> dict:
        """读取指定 id 的完整记录；不存在时明确报错。"""
        try:
            record = get_json_record(root, id, allow_partial=True)
        except ReadError as exc:
            raise ToolError(f"读取失败：{exc}") from exc
        return {
            "id": record.id,
            "path": record.path,
            "frontmatter": record.frontmatter,
            "body": record.body,
        }

    @server.tool()
    def brain_propose(
        type: str,
        slug: str,
        title: str,
        body: str,
        source: list[dict],
        confidence: str = "unverified",
        projects: Sequence[str] = (),
        tags: Sequence[str] = (),
        applies_when: str | None = None,
        root: str | None = None,
        status: str | None = None,
    ) -> dict:
        """检查后新增 draft 记录；status 参数不影响草稿状态，拒绝覆盖。"""
        try:
            id, relative = target(type, slug)
            today = date.today().isoformat()
            payload = {
                "id": id,
                "type": type,
                "title": title,
                "status": "draft",
                "created": today,
                "updated": today,
                "confidence": confidence,
                "source": source,
                "projects": list(projects),
                "tags": list(tags),
            }
            if applies_when is not None:
                payload["applies_when"] = applies_when
            if root is not None:
                payload["root"] = root
            text = "---\n" + yaml.safe_dump(payload, allow_unicode=True, sort_keys=False) + "---\n\n" + body
            content = (text.rstrip() + "\n").replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
            report = apply_locked_record_create(repository_root, relative, content)
            response: dict[str, Any] = {"id": id, "path": relative}
            if report.warnings:
                response["warnings"] = [
                    {
                        "rule": w.rule,
                        "path": w.path,
                        "line": w.line,
                        "col": w.col,
                        "message": w.message,
                    }
                    for w in report.warnings
                ]
                for w in report.warnings:
                    print(f"brain write warn: {w.rule} {w.path}:{w.line}:{w.col}", file=sys.stderr)
            return response
        except VerificationUnavailableError as exc:
            detail = exc.failure.rule or exc.failure.path or exc.failure.code
            _log_unavailable(exc.failure.code, detail)
            raise ToolError(f"提议失败：{exc}") from exc
        except (WriteLockUnavailableError, PublishUnavailableError) as exc:
            _log_unavailable(exc.code, exc.detail)
            raise ToolError(f"提议失败：{exc}") from exc
        except WriteLockBusyError as exc:
            raise ToolError(f"提议失败：{exc}") from exc
        except (
            ValidationRejectedError,
            TargetExistsError,
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
        ) as exc:
            raise ToolError(f"提议失败：{exc}") from exc

    @server.tool()
    def brain_list_projects() -> dict:
        """列出所有已注册的非废弃项目及其关联记录数和本地技能数。"""
        try:
            return list_projects(repository_root)
        except (ReadError, ValueError, OSError) as exc:
            raise ToolError(f"列举项目失败：{exc}") from exc

    @server.tool()
    def brain_project_context(
        project: str | None = None,
        cwd: str | None = None,
        include_drafts: bool = True,
        limit: int = 20,
        compact: bool = False,
    ) -> dict:
        """按项目 id 或目录获取档案、关联记录和技能。compact=True 只取摘要，可用 brain_get 按 id 读全文。"""
        try:
            return build_project_context(
                repository_root,
                project=project,
                cwd=cwd,
                include_drafts=include_drafts,
                limit=limit,
                compact=compact,
            )
        except (ReadError, ValueError, OSError) as exc:
            raise ToolError(f"获取项目上下文失败：{exc}") from exc

    repository_root = root
    return server


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="通过 stdio 提供 Brain MCP 服务")
    parser.add_argument("--root")
    args = parser.parse_args(argv)
    try:
        create_server(resolve_root(args.root)).run(transport="stdio")
        return 0
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        print(f"MCP 服务失败：{exc}", file=sys.stderr)
        return 2
