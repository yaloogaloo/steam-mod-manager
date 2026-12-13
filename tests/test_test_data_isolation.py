"""Diagnostics mutate only an explicit temporary root. REAL_DATA_GATE: read-only hash."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_static_diagnostics_have_no_production_fallback() -> None:
    root = ROOT / "tests"
    allow = {
        line.strip().replace("\\", "/")
        for line in (root / "allowlists" / "real_data_read_gates.txt").read_text(
            encoding="utf-8"
        ).splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    banned_calls = ("_pick_steam_card", "activate_production_context(")
    offenders: list[str] = []
    for path in root.rglob("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        if rel.startswith("tests/diagnostics/"):
            for token in banned_calls + ("default_mod_library()",):
                if token in text:
                    offenders.append(f"{rel}: {token}")
            if "require_temporary_roots" not in text and path.name.startswith("run_"):
                offenders.append(f"{rel}: missing require_temporary_roots")
        if rel in allow:
            continue
        for needle in ("data/mod_manager.db", "data/mod_backup", "data\\\\mod_backup"):
            if needle in text:
                offenders.append(f"{rel}: {needle}")
        # Exact library root used as a path, not a longer example such as E:\\mods.
        if 'Path(r"E:\\mod")' in text or 'Path(r"E:/mod")' in text:
            offenders.append(f"{rel}: production library path")
    assert offenders == []
