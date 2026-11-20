"""WebView2 runtime: closed dialogs must not leak across workspaces or enter flow."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from services import deployment_record
from tools.web_order_sandbox import initialize

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "modal_isolation"
HOST_DIR = EVIDENCE / "host"
WH3 = 1142710


def _not_verified(reason: str) -> None:
    """Env/host unavailable must not look like a green PASS."""
    pytest.fail(f"NOT VERIFIED: WebView2 modal-isolation gate unavailable — {reason}")


def _ensure_host() -> Path:
    try:
        from desktop.webview2_dev_launch import ensure_host_executable
    except Exception as exc:  # pragma: no cover - import path
        _not_verified(f"cannot import host builder: {exc}")
    HOST_DIR.mkdir(parents=True, exist_ok=True)
    try:
        return ensure_host_executable(output_dir=HOST_DIR)
    except Exception as exc:
        _not_verified(str(exc))


def _seed(root: Path) -> None:
    resources = initialize(root)
    deployed = [
        int(row["mod_id"])
        for row in resources.db._conn.execute(
            "SELECT mod_id FROM mods WHERE app_id=? AND deploy_status='deployed'",
            (WH3,),
        )
    ]
    assert deployed
    deployment_record.create_or_update_record(
        WH3, "隔离验收快照", mod_ids=deployed, db=resources.db
    )


def _run_probe(tmp_path: Path, *, width: int, height: int, label: str) -> dict:
    _ensure_host()
    root = tmp_path / f"sandbox-{label}"
    _seed(root)
    evidence = EVIDENCE / label
    if evidence.exists():
        shutil.rmtree(evidence, ignore_errors=True)
    evidence.mkdir(parents=True, exist_ok=True)

    env = {
        **os.environ,
        "SMM_PYTHON": sys.executable,
        "SMM_WEBVIEW2_HOST_DIR": str(HOST_DIR),
    }
    env.pop("PYTEST_CURRENT_TEST", None)

    try:
        completed = subprocess.run(
            [
                sys.executable,
                str(REPO / "main.py"),
                "--host",
                "webview2",
                "--isolated-root",
                str(root),
                "--writable",
                "--evidence",
                str(evidence),
                "--probe",
                "--scenario",
                "modal-isolation",
                "--user-data",
                str(tmp_path / f"wv2-{label}"),
                "--client-width",
                str(width),
                "--client-height",
                str(height),
            ],
            cwd=str(REPO),
            env=env,
            timeout=420,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired as exc:
        _not_verified(f"probe timed out: {exc}")

    probe_path = evidence / "probe.json"
    combined = (completed.stdout or "") + "\n" + (completed.stderr or "")
    if not probe_path.is_file():
        lower = combined.lower()
        if any(
            token in lower
            for token in (
                "dotnet",
                "webview2",
                "smmdesktop",
                "webview2loader",
                "cannot build",
                "dotnet sdk",
                "not found",
            )
        ):
            _not_verified(combined[-4000:])
        pytest.fail("modal-isolation probe.json missing:\n" + combined[-4000:])
    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    (evidence / "acceptance-summary.json").write_text(
        json.dumps({"returncode": completed.returncode, "probe": probe}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    if completed.returncode != 0:
        lower = combined.lower()
        if any(
            token in lower
            for token in ("webview2", "dotnet", "cannot build", "smmdesktop", "not found")
        ):
            _not_verified(combined[-4000:])
        pytest.fail(combined[-4000:])
    return probe


def _assert_closed(node: dict, label: str) -> None:
    assert node.get("exists") is True, label
    assert node.get("open") is False, (label, node)
    assert node.get("display") == "none", (label, node)
    assert node.get("inFlow") is False, (label, node)


def test_modal_isolation_1280x720(tmp_path):
    probe = _run_probe(tmp_path, width=1280, height=720, label="vp1280")
    scenario = probe.get("scenario") or {}
    assert probe.get("ok") is True, scenario
    assert scenario.get("ok") is True, scenario
    _assert_closed(scenario.get("closedOnSnapshot") or {}, "on snapshot")
    _assert_closed(scenario.get("closedAfterUpdate") or {}, "after update cancel")
    update = scenario.get("afterSnapshotUpdateCancel") or {}
    assert update.get("ran") is True
    assert update.get("batchOpen") is False
    opened = scenario.get("openedFromAcquire") or {}
    assert opened.get("open") is True
    assert opened.get("topLayer") is True
    assert opened.get("centered") is True
    _assert_closed(scenario.get("closedAfterBatch") or {}, "after batch close")
    _assert_closed(scenario.get("closedBackOnSnapshot") or {}, "back on snapshot")
    for name in (
        "modal_isolation_snapshot_closed.png",
        "modal_isolation_after_snapshot_update.png",
        "modal_isolation_batch_open.png",
        "modal_isolation_back_snapshot.png",
    ):
        assert (EVIDENCE / "vp1280" / "scenes" / name).is_file(), name


def test_modal_isolation_1672x941(tmp_path):
    probe = _run_probe(tmp_path, width=1672, height=941, label="vp1672")
    scenario = probe.get("scenario") or {}
    assert probe.get("ok") is True, scenario
    assert scenario.get("ok") is True, scenario
    _assert_closed(scenario.get("closedOnSnapshot") or {}, "on snapshot 1672")
    opened = scenario.get("openedFromAcquire") or {}
    assert opened.get("topLayer") is True and opened.get("centered") is True
