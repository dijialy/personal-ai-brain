"""LNT-001：静态检查导入白名单。"""

import ast

from brainkit.api import Context, Violation

ALLOWED = {
    "re",
    "pathlib",
    "dataclasses",
    "typing",
    "collections",
    "itertools",
    "functools",
    "json",
    "hashlib",
    "datetime",
    "fnmatch",
    "unicodedata",
    "string",
    "enum",
    "ast",
    "tokenize",
    "io",
    "codecs",
    "textwrap",
    "importlib",
    "tomllib",
    "yaml",
    "brainkit",
}


def check_imports(ctx: Context):
    violations = []
    for path in ctx.files:
        tree = ast.parse(ctx.read_text(path), filename=path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = ["brainkit." + (node.module or "") if node.level else node.module or ""]
            else:
                continue
            for module in modules:
                if module.split(".")[0] not in ALLOWED:
                    violations.append(
                        Violation(
                            ctx.rule.id,
                            path,
                            node.lineno,
                            node.col_offset + 1,
                            f"不允许导入 {module}；请仅使用检查模块白名单",
                            module,
                        )
                    )
    return sorted(violations, key=lambda v: v.sort_key())
