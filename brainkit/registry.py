"""加载规则表；规则的语义合法性由 REG-001 检查。"""

from dataclasses import dataclass
from pathlib import Path

import yaml

from brainkit.api import Rule


@dataclass
class Registry:
    path: Path
    raw: dict
    rules: list[Rule]

    @property
    def skills(self) -> dict:
        return self.raw.get("skills", {})


def load_registry(path: Path | str) -> Registry:
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_bytes().decode("utf-8-sig"))
    except yaml.YAMLError as exc:
        raise ValueError(f"规则表 YAML 无法解析：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
        raise TypeError("规则表必须是映射，且 rules 必须是列表")
    if any(not isinstance(item, dict) for item in data["rules"]):
        raise ValueError("rules 的每个条目必须是映射")
    return Registry(path, data, [Rule.from_dict(item) for item in data["rules"]])
