"""Prove the durable SMM engineering contract is present and internally consistent."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / ".cursor" / "rules" / "00-smm-core.mdc"
UI = ROOT / ".cursor" / "rules" / "10-smm-ui.mdc"
GATES = ROOT / ".cursor" / "rules" / "smm-quality-gates.mdc"
CONTRACT = ROOT / "docs" / "contracts" / "SMM_PRODUCT_CONTRACT.md"
AGENTS = ROOT / "AGENTS.md"
DOMAIN = ROOT / "docs" / "SMM_PRODUCT_CONTRACTS.md"


def _frontmatter(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), path
    _, rest = text.split("---\n", 1)
    raw, _doc = rest.split("\n---\n", 1)
    data: dict[str, str] = {}
    for line in raw.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        data[key.strip()] = value.strip().strip('"')
    return data


def test_always_apply_core_rule_is_loadable():
    meta = _frontmatter(CORE)
    assert meta.get("alwaysApply") == "true"
    text = CORE.read_text(encoding="utf-8")
    for needle in ("规则 A", "冲突分析", "已批准 UI", "验收矩阵", "NOT VERIFIED"):
        assert needle in text
    assert "docs/contracts/SMM_PRODUCT_CONTRACT.md" in text


def test_ui_rule_is_glob_scoped_not_always_on():
    meta = _frontmatter(UI)
    assert meta.get("alwaysApply") == "false"
    assert "frontend/web/**" in meta.get("globs", "")
    assert "ui/**" in meta.get("globs", "")
    text = UI.read_text(encoding="utf-8")
    assert "左右两栏" in text
    assert "100" in text


def test_quality_gates_defer_to_core_contract():
    meta = _frontmatter(GATES)
    assert meta.get("alwaysApply") == "true"
    text = GATES.read_text(encoding="utf-8")
    assert "00-smm-core.mdc" in text
    assert "SMM_PRODUCT_CONTRACT.md" in text


def test_product_contract_and_agents_index_the_rules():
    contract = CONTRACT.read_text(encoding="utf-8")
    agents = AGENTS.read_text(encoding="utf-8")
    domain = DOMAIN.read_text(encoding="utf-8")
    assert "已批准 UI 冻结" in contract
    assert "游戏固有安装规则" in contract
    assert "00-smm-core.mdc" in agents
    assert "docs/contracts/SMM_PRODUCT_CONTRACT.md" in agents
    assert "docs/contracts/SMM_PRODUCT_CONTRACT.md" in domain
    assert "不得另立冲突权威" in domain
