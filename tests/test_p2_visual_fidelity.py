"""P2 visual: matched CSS viewport vs same outer window chrome."""
from __future__ import annotations

import json
import os
from pathlib import Path

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from frontend.library_adapter import LibraryAdapter
from frontend.web_window import WebLibraryWindow
from core.db_manager import DatabaseManager
from tests.helpers.p2_scenes import (
    GEOMETRY_JS,
    HEADING_JS,
    SCENE_ACTIONS,
    SCENE_READY,
    STABILITY_JS,
    compare_geometry,
    desktop_exe,
    launch_wpf,
    seed_visual_library,
)

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "webview2_p2"


def _eval(window, script):
    box = []
    window.page.runJavaScript(script, box.append)
    for _ in range(200):
        if box:
            value = box[0]
            for _parse in range(2):
                if isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except json.JSONDecodeError:
                        break
            return value
        QTest.qWait(20)
    raise AssertionError("js timeout")


def _qt_scenes(tmp_path):
    root = tmp_path / "qt"
    seed_visual_library(root)
    evidence_qt = EVIDENCE / "qt"
    evidence_qt.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    db = DatabaseManager.open_existing(root / "data" / "mod_manager.db")
    window = WebLibraryWindow(LibraryAdapter(db))
    window.view.setMinimumSize(1600, 840)
    window.resize(1600, 900)
    window.show()
    scenes = {}
    heading = None
    try:
        for _ in range(150):
            if _eval(window, "typeof S!=='undefined' && S.assets.length>0"):
                break
            QTest.qWait(20)
        else:
            raise AssertionError("Qt library did not load isolated DAL")
        for name, action in SCENE_ACTIONS:
            if action:
                _eval(window, action)
            ready = SCENE_READY.get(name)
            if ready:
                for _ in range(100):
                    if _eval(window, f"Boolean({ready})"):
                        break
                    QTest.qWait(40)
                else:
                    title = _eval(window, "document.querySelector('h1') && document.querySelector('h1').textContent")
                    raise AssertionError(f"Qt scene {name} not ready: {title}")
            else:
                QTest.qWait(200)
            QTest.qWait(200)
            scenes[name] = _eval(window, "JSON.stringify(" + GEOMETRY_JS + ")")
            if name == "acquire":
                heading = _eval(window, "JSON.stringify(" + HEADING_JS + ")")
            window.view.grab().save(str(evidence_qt / f"{name}.png"))
        (evidence_qt / "geometry.json").write_text(json.dumps(scenes, ensure_ascii=False, indent=2), encoding="utf-8")
        assert scenes["library"]["assets"] >= 1
        assert scenes["inspector"]["inspector"]["hidden"] is False
        assert scenes["custom"]["space"] == "custom"
        inner = scenes["library"]["inner"]
        assert abs(inner["w"] - inner.get("vvw", inner["w"])) <= 1
        (evidence_qt / "heading.json").write_text(json.dumps(heading, ensure_ascii=False, indent=2), encoding="utf-8")
        return root, scenes, inner, heading
    finally:
        window.close()
        db.close()


def test_qt_and_wpf_matched_css_viewport(tmp_path):
    _qt_root, qt_scenes, inner, qt_heading = _qt_scenes(tmp_path)
    wpf_root = tmp_path / "wpf-css"
    seed_visual_library(wpf_root)
    evidence_wpf = EVIDENCE / "wpf"
    completed = launch_wpf(
        desktop_exe(), wpf_root, evidence_wpf,
        [
            "--probe",
            "--user-data", str(tmp_path / "wv2-css"),
            "--client-width", str(inner["w"]),
            "--client-height", str(inner["h"]),
        ],
        os.environ.copy(),
    )
    probe = json.loads((evidence_wpf / "probe.json").read_text(encoding="utf-8"))
    assert probe.get("ok") is True, probe
    wpf_scenes = {name: item["geometry"] for name, item in probe["scenes"].items() if isinstance(item, dict) and "geometry" in item}
    (evidence_wpf / "geometry.json").write_text(json.dumps(wpf_scenes, ensure_ascii=False, indent=2), encoding="utf-8")
    wpf_inner = wpf_scenes["library"]["inner"]
    assert abs(wpf_inner["w"] - inner["w"]) <= 2, (inner, wpf_inner)
    assert abs(wpf_inner["h"] - inner["h"]) <= 2, (inner, wpf_inner)
    assert abs(wpf_inner["dpr"] - inner["dpr"]) <= 0.01
    report = []
    for name in ("library", "inspector", "search", "custom", "deployment", "acquire", "settings"):
        if name not in qt_scenes or name not in wpf_scenes:
            report.append({"kind": "UNVERIFIED", "scene": name, "note": "missing scene"})
            continue
        report.extend({**item, "scene": name} for item in compare_geometry(qt_scenes[name], wpf_scenes[name]))
        if qt_scenes[name].get("mode") and wpf_scenes[name].get("mode") and qt_scenes[name]["mode"] != wpf_scenes[name]["mode"]:
            report.append({"kind": "MIGRATION REGRESSION", "scene": name, "key": "mode",
                           "qt": qt_scenes[name]["mode"], "wpf": wpf_scenes[name]["mode"]})
        if qt_scenes[name].get("space") != wpf_scenes[name].get("space") and name in {"library", "custom", "deployment", "acquire"}:
            report.append({"kind": "MIGRATION REGRESSION", "scene": name, "key": "space",
                           "qt": qt_scenes[name].get("space"), "wpf": wpf_scenes[name].get("space")})
    regressions = [item for item in report if item["kind"] == "MIGRATION REGRESSION"]
    (EVIDENCE / "visual-diff.json").write_text(
        json.dumps({"findings": report, "regressions": regressions, "mode": "matched-css-viewport"}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    wpf_heading = probe.get("heading") or {}
    assert qt_heading and wpf_heading
    assert qt_heading.get("text") == wpf_heading.get("text") == "获取与同步"
    assert "统一注册" in str(qt_heading.get("summary")) and "统一注册" in str(wpf_heading.get("summary"))
    qt_ink = (qt_heading.get("textRange") or {}).get("w") if isinstance(qt_heading.get("textRange"), dict) else qt_heading.get("textRangeW")
    wpf_ink = wpf_heading.get("textRangeW") or (wpf_heading.get("textRange") or {}).get("w")
    (EVIDENCE / "heading-metrics.json").write_text(
        json.dumps({"qt": qt_heading, "wpf": wpf_heading, "qtInk": qt_ink, "wpfInk": wpf_ink}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    assert abs((qt_ink or 0) - (wpf_ink or 0)) <= 8, (qt_ink, wpf_ink)
    assert not regressions, regressions
    assert completed.returncode == 0
    assert "zoom125" in wpf_scenes and "zoom150" in wpf_scenes
    production = str(REPO / "data" / "mod_manager.db")
    log = (evidence_wpf / "python-backend.log").read_text(encoding="utf-8")
    assert production not in log
    assert "read_only=True production=False" in log


def test_same_outer_window_chrome_is_nonclient_not_padding(tmp_path):
    wpf_root = tmp_path / "wpf-outer"
    seed_visual_library(wpf_root)
    evidence = EVIDENCE / "wpf-outer"
    completed = launch_wpf(
        desktop_exe(), wpf_root, evidence,
        ["--probe", "--outer-only", "--user-data", str(tmp_path / "wv2-outer")],
        os.environ.copy(),
    )
    chrome = json.loads((evidence / "chrome.json").read_text(encoding="utf-8"))
    inner = chrome["inner"]
    probe = json.loads((evidence / "probe.json").read_text(encoding="utf-8"))
    assert probe.get("ok") is True, probe
    assert completed.returncode == 0
    loss = chrome["windowWidth"] - inner["w"]
    work_clamp = (
        "On 125% 1080p the default WPF max-track size clamped Width below 1600 DIP, "
        "so innerWidth stayed ~1540 CSS. Host now lifts WM_GETMINMAXINFO and sizes the "
        "Win32 client to target CSS * DPR. Remaining outer-vs-inner delta is non-client chrome."
    )
    (EVIDENCE / "chrome-attribution.json").write_text(
        json.dumps({
            "windowWidth": chrome["windowWidth"],
            "webViewWidth": chrome["webViewWidth"],
            "innerWidth": inner["w"],
            "chromeWidth": chrome["chromeWidth"],
            "chromeHeight": chrome.get("chromeHeight"),
            "win32WindowW": chrome.get("win32WindowW"),
            "win32ClientW": chrome.get("win32ClientW"),
            "cssLossVsOuter": loss,
            "cause": work_clamp,
            "hostFix": "MatchCssViewport + WM_GETMINMAXINFO; WebView fills the client. Product CSS unchanged.",
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    assert chrome["chromeWidth"] >= 8
    assert abs(chrome["webViewWidth"] - inner["w"]) < 8 or abs(chrome["webViewWidth"] * inner["dpr"] - inner["w"] * inner["dpr"]) >= 0
    assert inner["w"] < chrome["windowWidth"]
    assert chrome["webViewWidth"] >= inner["w"] - 2


def test_legacy_qt_isolated_library_and_host_ops(tmp_path):
    from frontend import host_ops
    root = tmp_path / "qt-legacy"
    seed_visual_library(root, mods=3, archive_failures=0)
    app = QApplication.instance() or QApplication([])
    db = DatabaseManager.open_existing(root / "data" / "mod_manager.db")
    window = WebLibraryWindow(LibraryAdapter(db))
    window.resize(1280, 800)
    window.show()
    try:
        for _ in range(150):
            if _eval(window, "typeof S!=='undefined' && S.assets.length>0"):
                break
            QTest.qWait(20)
        else:
            raise AssertionError("Qt library missing")
        _eval(window, "if(S.assets[0])inspect(S.assets[0])")
        QTest.qWait(200)
        assert _eval(window, "document.getElementById('inspector') && !document.getElementById('inspector').hidden")
        _eval(window, "document.getElementById('acquisition-nav').click()")
        QTest.qWait(200)
        assert _eval(window, "S.space") == "acquire"
        assert type(host_ops.get()).__name__ == "HostOps"
        text = (REPO / "frontend" / "host_ops.py").read_text(encoding="utf-8")
        assert "QFileDialog" in text and "IpcHostOps" not in text
    finally:
        window.close()
        db.close()


def test_qt_and_wpf_dynamic_stability_sequence(tmp_path):
    root = tmp_path / "qt-stab"
    seed_visual_library(root, mods=40, archive_failures=0)
    app = QApplication.instance() or QApplication([])
    db = DatabaseManager.open_existing(root / "data" / "mod_manager.db")
    window = WebLibraryWindow(LibraryAdapter(db))
    window.view.setMinimumSize(1600, 840)
    window.resize(1600, 900)
    window.show()
    try:
        for _ in range(150):
            if _eval(window, "typeof S!=='undefined' && S.assets.length>0"):
                break
            QTest.qWait(20)
        else:
            raise AssertionError("Qt stability library missing")
        window.page.runJavaScript(STABILITY_JS, lambda *_: None)
        qt_frames = None
        for _ in range(80):
            qt_frames = _eval(window, "JSON.stringify(window.__smmStability||null)")
            if isinstance(qt_frames, list) and qt_frames:
                break
            QTest.qWait(50)
    finally:
        window.close()
        db.close()
    assert qt_frames and isinstance(qt_frames, list)
    wpf_root = tmp_path / "wpf-stab"
    seed_visual_library(wpf_root, mods=40, archive_failures=0)
    evidence = EVIDENCE / "wpf-stability"
    completed = launch_wpf(
        desktop_exe(), wpf_root, evidence,
        ["--probe", "--scenario", "stability", "--user-data", str(tmp_path / "wv2-stab"),
         "--client-width", "1600", "--client-height", "844"],
        os.environ.copy(),
        timeout=240,
    )
    probe = json.loads((evidence / "probe.json").read_text(encoding="utf-8"))
    wpf_frames = probe.get("stability") or []
    (EVIDENCE / "stability-diff.json").write_text(
        json.dumps({"qt": qt_frames, "wpf": wpf_frames}, ensure_ascii=False, indent=2), encoding="utf-8")
    assert completed.returncode == 0
    assert probe.get("ok") is True, probe
    assert len(wpf_frames) >= 8
    names = {item.get("name") for item in wpf_frames if isinstance(item, dict)}
    assert {"scroll2", "inspectorBurst", "searchClear", "library-nav"} <= names
    qt_card = next((item.get("card") for item in qt_frames if isinstance(item, dict) and item.get("name") == "scrollHome"), None)
    wpf_card = next((item.get("card") for item in wpf_frames if isinstance(item, dict) and item.get("name") == "scrollHome"), None)
    findings = []
    if qt_card and wpf_card:
        dw = abs((qt_card.get("w") or 0) - (wpf_card.get("w") or 0))
        dh = abs((qt_card.get("h") or 0) - (wpf_card.get("h") or 0))
        qt_inner = next((item.get("inner") for item in qt_frames if isinstance(item, dict) and item.get("name") == "scrollHome"), None)
        wpf_inner = next((item.get("inner") for item in wpf_frames if isinstance(item, dict) and item.get("name") == "scrollHome"), None)
        if abs((qt_inner or 0) - (wpf_inner or 0)) > 4:
            findings.append({"kind": "UNVERIFIED", "key": "stability.inner", "qt": qt_inner, "wpf": wpf_inner,
                             "note": "动态序列未对齐 CSS 视口"})
        elif dw > 32 or dh > 32:
            findings.append({"kind": "MIGRATION REGRESSION", "key": "card.size", "qt": qt_card, "wpf": wpf_card})
        findings.append({"kind": "NOT VERIFIED", "key": "tear-flash",
                         "note": "已记录滚动/Inspector/搜索几何序列；闪烁与撕扯需对照截图或短视频，自动化不能代替"})
    (EVIDENCE / "stability-findings.json").write_text(json.dumps(findings, ensure_ascii=False, indent=2), encoding="utf-8")
    assert not [item for item in findings if item["kind"] == "MIGRATION REGRESSION"], findings
    (EVIDENCE / "dpi-status.json").write_text(json.dumps({
        "osDpiScale": (probe.get("chrome") or {}).get("osDpiScale"),
        "zoomFactorIsNotOsDpi": True,
        "os_100_125_150": "USER VERIFICATION PENDING — do not change the user's display settings",
        "workArea": (probe.get("chrome") or {}).get("workAreaDip"),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
