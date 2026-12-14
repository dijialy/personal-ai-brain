"""基线序列化与稳定指纹。"""

import hashlib
import json
from collections import Counter
from pathlib import Path

BASELINE_PATH = ".brain/baseline.json"


def fingerprint(rule: str, path: str, key: str) -> str:
    return hashlib.sha256(f"{rule}\0{path}\0{key}".encode()).hexdigest()[:16]


def parse_baseline(text: str) -> list[dict]:
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("entries"), list):
        raise ValueError("基线必须包含 version: 1 和 entries 列表")
    seen = set()
    for entry in data["entries"]:
        if not isinstance(entry, dict) or any(
            not isinstance(entry.get(field), str) for field in ("rule", "path", "key", "fingerprint")
        ):
            raise ValueError("基线条目缺少字符串字段")
        count = entry.get("count")
        if type(count) is not int or count < 1:
            raise ValueError("基线 count 必须是正整数")
        fp = fingerprint(entry["rule"], entry["path"], entry["key"])
        if entry["fingerprint"] != fp or fp in seen:
            raise ValueError("基线指纹不正确或重复")
        seen.add(fp)
    return data["entries"]


def load_baseline(root: Path) -> list[dict]:
    path = root / BASELINE_PATH
    return parse_baseline(path.read_bytes().decode("utf-8")) if path.exists() else []


def save_baseline(root: Path, entries: list[dict]) -> None:
    path = root / BASELINE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"version": 1, "entries": sorted(entries, key=lambda e: (e["path"], e["rule"], e["key"]))}
    path.write_bytes((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def entries_from_violations(violations: list[dict]) -> list[dict]:
    counts = Counter(v["fingerprint"] for v in violations)
    unique = {v["fingerprint"]: v for v in violations}
    return [
        {**{field: unique[fp][field] for field in ("rule", "path", "key", "fingerprint")}, "count": count}
        for fp, count in counts.items()
    ]
