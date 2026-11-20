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


def test_dialog_modal_isolation_gate_is_indexed_and_runnable():
    """Dialog leak gate must stay in the same AGENTS/Cursor execution path as other UI gates.

    Documentation alone is not enough — governance fails if the entry or test files vanish.
    Unexecuted WebView2 runtime checks must be reported NOT VERIFIED, never Agent-declared PASS.
    """
    agents = AGENTS.read_text(encoding="utf-8")
    ui = UI.read_text(encoding="utf-8")
    gates = GATES.read_text(encoding="utf-8")
    static = ROOT / "tests" / "test_dialog_display_isolation_static.py"
    runtime = ROOT / "tests" / "test_modal_isolation_webview2.py"
    assert static.is_file(), static
    assert runtime.is_file(), runtime
    assert "DIALOG / MODAL ISOLATION REGRESSION GATE" in agents
    assert "tests/test_dialog_display_isolation_static.py" in agents
    assert "tests/test_modal_isolation_webview2.py" in agents
    assert "NOT VERIFIED" in agents
    assert "test_dialog_display_isolation_static.py" in ui
    assert "test_modal_isolation_webview2.py" in ui
    assert "dialog" in gates.lower() or "弹窗" in gates
    assert "test_dialog_display_isolation_static.py" in gates
