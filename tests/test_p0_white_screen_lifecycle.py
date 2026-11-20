"""P0: packaged host must paint a dark page, not a white client area."""
from __future__ import annotations

import json
import os
from pathlib import Path

from tests.helpers.p2_business_fixture import PRODUCTION_MARKERS, seed_writable_business
from tests.helpers.p2_scenes import desktop_exe, launch_packaged

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "webview2_p0"
PRODUCTION_DB = (REPO / "data" / "mod_manager.db").resolve()
PAYLOAD = REPO / "_tmp" / "agent_runs" / "webview2_p3" / "payload"


def _exe() -> Path:
    installed = REPO / "_tmp" / "agent_runs" / "webview2_p4" / "installed" / "SmmDesktop.exe"
    for path in (PAYLOAD / "SmmDesktop.exe", installed):  # payload first so P0 cannot pass on a stale install
        if path.is_file() and (path.parent / "SmmRuntime.exe").is_file():
            return path
    exe = desktop_exe()
    if not (exe.parent / "SmmRuntime.exe").is_file():
        raise AssertionError("packaged SmmRuntime.exe missing")
    return exe


def _assert_isolated(root: Path) -> None:
    root = root.resolve()
    assert "_tmp" in root.parts
    assert not str(root).startswith(str(PRODUCTION_DB.parent.resolve()))
    for marker in PRODUCTION_MARKERS:
        if marker.exists():
            resolved = marker.resolve()
            assert root != resolved


def _lifecycle_stages(evidence: Path) -> list[str]:
    path = evidence / "host-lifecycle.jsonl"
    assert path.is_file(), "host-lifecycle.jsonl missing; diagnostics must start before navigation"
    return [json.loads(line)["stage"] for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_p0_packaged_library_is_not_white(tmp_path):
    root = tmp_path / "p0"
    seed_writable_business(root)
    _assert_isolated(root)
    before = PRODUCTION_DB.read_bytes() if PRODUCTION_DB.is_file() else None
    evidence = EVIDENCE / "library"
    completed = launch_packaged(
        _exe(), root, evidence,
        ["--writable", "--probe", "--user-data", str(tmp_path / "wv2")],
        os.environ.copy(),
        timeout=240,
    )
    probe_path = evidence / "probe.json"
    assert probe_path.is_file(), (
        f"exit={completed.returncode} stdout={completed.stdout[:800] if completed.stdout else ''} "
        f"stderr={completed.stderr[:2000] if completed.stderr else ''} "
        f"files={list(evidence.glob('*'))}"
    )
    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    assert completed.returncode == 0, probe
    assert probe.get("ok") is True
    assert probe.get("bgEnv") == "FF171E22"
    ratio = probe.get("whiteRatio")
    assert ratio is not None
    assert ratio < 0.08, ratio
    assert str(probe.get("source") or "").startswith("https://smm.local/")
    stages = _lifecycle_stages(evidence)
    for required in ("corewebview2", "virtual-host", "nav-request", "nav-complete", "hello-ok", "dom-loaded"):
        assert required in stages, stages
    complete = [
        json.loads(line)
        for line in (evidence / "host-lifecycle.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip() and json.loads(line).get("stage") == "nav-complete"
    ]
    assert complete and complete[-1].get("ok") is True, complete
    if before is not None:
        assert PRODUCTION_DB.read_bytes() == before


def test_p0_render_crash_does_not_replay_commands(tmp_path):
    root = tmp_path / "crash"
    seed_writable_business(root)
    evidence = EVIDENCE / "crash"
    completed = launch_packaged(
        _exe(), root, evidence,
        ["--writable", "--probe", "--scenario", "crash", "--user-data", str(tmp_path / "wv2-crash")],
        os.environ.copy(),
        timeout=180,
    )
    probe = json.loads((evidence / "probe.json").read_text(encoding="utf-8"))
    assert probe.get("processFailed")
    assert probe.get("replay") is not True
    stages = _lifecycle_stages(evidence)
    assert "process-failed" in stages
    assert "render-reload" not in stages
    assert completed.returncode == 0 or probe.get("ok") is True
