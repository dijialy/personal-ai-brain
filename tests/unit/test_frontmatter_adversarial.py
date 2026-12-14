"""对抗性 front matter 解析测试：确保 PyYAML 隐式解析与显式标签异常都在 parse_document 内收口。"""

import pytest

from brainkit.frontmatter import parse_document
from brainkit.registry import load_registry
from brainkit.runner import run_lint
from tests.acceptance._util import mini_registry, record_path, write


@pytest.mark.parametrize(
    "payload",
    [
        "---\nfield: !!bool typo\n---\n正文\n",
        "---\nfield: !!timestamp nope\n---\n正文\n",
        "---\nfield: !!int ''\n---\n正文\n",
        "---\nfield: !!float not-a-number\n---\n正文\n",
        "---\nfield: !!binary not-base64!!!\n---\n正文\n",
        "---\nfield: " + "[" * 1500 + "]" * 1500 + "\n---\n正文\n",
    ],
)
def test_parse_document_catches_adversarial_yaml_without_crashing(payload):
    doc = parse_document(payload)
    assert doc.has_frontmatter is True
    assert doc.data is None
    assert doc.error is not None and "front matter" in doc.error


def test_parse_document_preserves_invalid_date_as_string_for_rec_003():
    doc = parse_document("---\nupdated: 2026-02-30\n---\n正文\n")
    assert doc.error is None
    assert doc.data == {"updated": "2026-02-30"}


@pytest.mark.parametrize(
    "payload",
    [
        "---\nfield: !!bool typo\n---\n正文\n",
        "---\nfield: !!timestamp nope\n---\n正文\n",
        "---\nfield: !!int ''\n---\n正文\n",
        "---\nfield: " + "[" * 1500 + "]" * 1500 + "\n---\n正文\n",
    ],
)
def test_brainkit_lint_reports_rec_001_instead_of_crashing_on_adversarial_yaml(tmp_path, payload):
    mini_registry(tmp_path, "REC-001")
    write(tmp_path, record_path("adversarial"), payload)
    registry = load_registry(tmp_path / "registry/rules.yaml")
    result = run_lint(tmp_path, registry, rule_ids=["REC-001"], use_baseline=False)
    assert len(result.violations) == 1
    assert result.violations[0]["rule"] == "REC-001"
    assert result.violations[0]["path"] == record_path("adversarial")
