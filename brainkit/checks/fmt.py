"""FMT-001：文本必须使用 UTF-8 无 BOM 和 LF。"""

from brainkit.api import Context, Violation


def check_encoding(ctx: Context):
    violations = []
    for path in ctx.files:
        data = ctx.read_bytes(path)
        invalid = data.startswith(b"\xef\xbb\xbf")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            invalid = True
        if invalid:
            violations.append(Violation(ctx.rule.id, path, 1, 1, "请保存为 UTF-8 无 BOM", "encoding"))
        if b"\r" in data:
            violations.append(Violation(ctx.rule.id, path, 1, 1, "请使用 LF 换行", "eol"))
    return sorted(violations, key=lambda v: v.sort_key())
