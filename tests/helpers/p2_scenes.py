"""Shared P2 scene scripts and geometry comparison. Does not change product CSS."""
from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from core.db_manager import DatabaseManager
from services.custom_features.archive_records import ArchiveStore, records_path_for
from tests.helpers.ui_layout_contract import Rect, contained_in, horizontal_overflow

HEADING_JS = r"""
(() => {
  const el = document.querySelector('.page-heading h1') || document.querySelector('h1');
  if (!el) return null;
  const s = getComputedStyle(el);
  const r = el.getBoundingClientRect();
  const parent = el.parentElement ? el.parentElement.getBoundingClientRect() : null;
  const summary = document.getElementById('summary');
  const sr = summary ? summary.getBoundingClientRect() : null;
  const range = document.createRange();
  range.selectNodeContents(el);
  const tr = range.getBoundingClientRect();
  const fonts = [...(document.fonts ? document.fonts : [])].slice(0, 12).map(f => ({
    family: f.family, status: f.status, weight: String(f.weight), size: f.size
  }));
  return {
    text: el.textContent,
    textJson: JSON.stringify(el.textContent),
    summary: summary ? summary.textContent : '',
    tag: el.tagName, id: el.id, className: el.className,
    display: s.display, position: s.position, whiteSpace: s.whiteSpace,
    fontFamily: s.fontFamily, fontSize: s.fontSize, fontWeight: s.fontWeight,
    letterSpacing: s.letterSpacing, fontStretch: s.fontStretch, lineHeight: s.lineHeight,
    zoom: s.zoom, transform: s.transform, writingMode: s.writingMode,
    dpr: devicePixelRatio, inner: innerWidth, vvScale: visualViewport ? visualViewport.scale : 1,
    element: {x: r.x, y: r.y, w: r.width, h: r.height},
    offsetWidth: el.offsetWidth, scrollWidth: el.scrollWidth, clientWidth: el.clientWidth,
    textRange: {x: tr.x, y: tr.y, w: tr.width, h: tr.height},
    parent: parent ? {w: parent.width, h: parent.height} : null,
    summaryBox: sr ? {w: sr.width, h: sr.height} : null,
    fontsReady: !!(document.fonts && document.fonts.status === 'loaded'),
    fonts
  };
})()
"""

GEOMETRY_JS = r"""
(() => {
  const box = (sel) => {
    const nodes = [...document.querySelectorAll(sel)];
    const el = nodes.find(n => { const r = n.getBoundingClientRect(); return r.width>0 && r.height>0; }) || nodes[0];
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    let textW = r.width, textH = r.height;
    try {
      const range = document.createRange();
      range.selectNodeContents(el);
      const tr = range.getBoundingClientRect();
      if (tr.width > 0) { textW = tr.width; textH = tr.height; }
    } catch (e) {}
    return {
      sel, x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height),
      textW: Math.round(textW), textH: Math.round(textH),
      hidden: !!(el.hidden || s.display === 'none' || s.visibility === 'hidden'),
      overflowY: s.overflowY, color: s.color, bg: s.backgroundColor, fontSize: s.fontSize,
      fontFamily: s.fontFamily, fontWeight: s.fontWeight, letterSpacing: s.letterSpacing,
      text: (el.innerText || '').slice(0, 180)
    };
  };
  return {
            inner: {
              w: innerWidth, h: innerHeight, dpr: devicePixelRatio, href: location.href,
              vvw: visualViewport ? visualViewport.width : innerWidth,
              vvh: visualViewport ? visualViewport.height : innerHeight,
              scale: visualViewport ? visualViewport.scale : 1
            },
    mode: document.querySelector('.mode')?.textContent || '',
    h1: box('.page-heading h1'),
    rail: box('.rail'),
    querybar: box('.querybar'),
    viewport: box('#viewport'),
    grid: box('#grid'),
    card: box('.card'),
    cardTitle: box('.card-title'),
    inspector: box('#inspector'),
    inspectorFacts: box('.inspector-scroll'),
    custom: box('#custom-space'),
    archiveLog: box('#archive-log'),
    archiveProgress: box('#archive-progress'),
    archiveTable: box('.archive-table-wrap'),
    customSettings: box('.custom-panel'),
    deployment: box('#deployment-space'),
    acquisition: box('#acquisition-space'),
    settings: box('#app-settings-dialog'),
    gameMenu: box('#game-menu'),
    cards: document.querySelectorAll('.card').length,
    assets: (typeof S !== 'undefined' && S.assets) ? S.assets.length : 0,
    space: (typeof S !== 'undefined' && S.space) ? S.space : '',
    selected: (typeof S !== 'undefined' && S.selected) ? S.selected.size : 0
  };
})()
"""

SCENE_ACTIONS = [
    ("library", ""),
    ("inspector", "if(S.assets[0]){toggleSelection(S.assets[0].token);inspect(S.assets[0]);}"),
    ("search", "$('search').value='Alpha';$('search').dispatchEvent(new Event('input'));"),
    ("multiselect", "if(S.assets[1])toggleSelection(S.assets[1].token);"),
    ("deployment", "document.getElementById('deployment-nav').click()"),
    ("acquire", "document.getElementById('acquisition-nav').click()"),
    ("custom", "document.getElementById('custom-nav').click()"),
    ("settings", "document.getElementById('library-nav').click();document.getElementById('app-settings').click()"),
    ("game_menu", "document.getElementById('app-settings-dialog')?.close();openGameMenu();"),
]

SCENE_READY = {
    "inspector": "!!document.getElementById('inspector') && !document.getElementById('inspector').hidden",
    "deployment": "S.space==='deployment' && document.querySelector('h1')?.textContent==='部署工作台'",
    "acquire": "S.space==='acquire' && document.querySelector('h1')?.textContent==='获取与同步' && (document.getElementById('summary')?.textContent||'').includes('统一注册')",
    "custom": "S.space==='custom' && document.querySelector('h1')?.textContent==='自定义功能'",
    "settings": "!!document.getElementById('app-settings-dialog')?.open",
    "game_menu": "!!document.getElementById('game-menu') && getComputedStyle(document.getElementById('game-menu')).display!=='none'",
}


def seed_visual_library(root: Path, *, mods: int = 12, archive_failures: int = 17) -> Path:
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    for name in ("mod", "games", "incoming", "cache"):
        (root / name).mkdir(exist_ok=True)
    db_path = data / "mod_manager.db"
    db = DatabaseManager(db_path)
    db._conn.execute(
        "INSERT INTO games(app_id,name,updated_at) VALUES(42,'Alpha Game','2026-01-01'),(99,'Beta Game','2026-01-01')"
    )
    long_name = "非常长的资产标题用于检查卡片截断" * 4
    for index in range(mods):
        title = long_name if index == 1 else f"Alpha Mod {index:02d}"
        db._conn.execute(
            "INSERT INTO mods(mod_id,app_id,internal_id,workspace_id,title,updated_at,local_size_bytes,local_size_status,type_id,deploy_status,favorite) "
            "VALUES(?,?,?,?,?,'2026-01-01',0,'ok',3,?,?)",
            (100 + index, 42, str(uuid4()), f"ws-a-{index}", title, "deployed" if index == 0 else "not_deployed", 1 if index == 0 else 0),
        )
    db._conn.execute(
        "INSERT INTO mods(mod_id,app_id,internal_id,workspace_id,title,updated_at,local_size_bytes,local_size_status,type_id,deploy_status) "
        "VALUES(18,99,?,'ws-beta','Beta Mod','2026-01-01',0,'ok',3,'not_deployed')",
        (str(uuid4()),),
    )
    db._conn.commit()
    db.close()
    (data / "mod_types.json").write_text(
        json.dumps({"games": {"42": {"types": [{"id": 3, "name": "Type"}]}, "99": {"types": [{"id": 3, "name": "Type"}]}}}),
        encoding="utf-8",
    )
    if archive_failures:
        store = ArchiveStore(records_path_for(db_path))
        run_id = store.begin_run("42", str(root / "mod"), str(root / "incoming"), "2026-11-06 12:00:00")
        for index in range(archive_failures):
            store.add_item({
                "run_id": run_id,
                "game_id": "42",
                "internal_id": f"fail-{index}",
                "mod_name": f"Fail {index}",
                "kind": "error",
                "status": "failed",
                "archive_path": "",
                "archive_size": None,
                "message": ("压缩失败原因很长，用于检查是否水平撑破工作区。" * 8),
                "created_at": "2026-11-06 12:00:01",
            })
        store.finish_run(run_id, "finished", f"完成 · 失败 {archive_failures}", "2026-11-06 12:00:02")
        store.close()
    return db_path


def compare_geometry(qt: dict, wpf: dict, *, tol: float = 8.0) -> list[dict]:
    findings: list[dict] = []
    qt_inner = qt.get("inner") or {}
    wpf_inner = wpf.get("inner") or {}
    inner_delta = abs((qt_inner.get("w") or 0) - (wpf_inner.get("w") or 0))
    if inner_delta > 4:
        findings.append({"kind": "UNVERIFIED", "key": "inner.w", "qt": qt_inner.get("w"), "wpf": wpf_inner.get("w"),
                         "note": "CSS innerWidth 未对齐，绝对像素不可作为最终视觉结论"})
    for key in ("h1", "rail", "querybar", "viewport", "card", "inspector", "custom", "archiveLog", "archiveTable",
                "deployment", "acquisition"):
        a, b = qt.get(key), wpf.get(key)
        if a is None and b is None:
            continue
        if (a is None) != (b is None):
            findings.append({"kind": "MIGRATION REGRESSION", "key": key, "qt": a, "wpf": b, "note": "节点显隐不一致"})
            continue
        if bool(a.get("hidden")) != bool(b.get("hidden")):
            findings.append({"kind": "MIGRATION REGRESSION", "key": f"{key}.hidden", "qt": a.get("hidden"), "wpf": b.get("hidden")})
        if a.get("hidden"):
            continue
        inner_mismatch = inner_delta > 4
        for field in ("w", "h"):
            delta = abs((a.get(field) or 0) - (b.get(field) or 0))
            if key == "h1" and field == "w":
                qt_ink = a.get("textW") or a.get("w")
                wpf_ink = b.get("textW") or b.get("w")
                ink_delta = abs((qt_ink or 0) - (wpf_ink or 0))
                if a.get("text") != b.get("text"):
                    findings.append({"kind": "UNVERIFIED", "key": "h1.text", "qt": a.get("text"), "wpf": b.get("text"),
                                     "note": "标题文案尚未对齐，块级宽度不可比"})
                    continue
                if ink_delta > 6:
                    findings.append({"kind": "MIGRATION REGRESSION", "key": "h1.textW", "qt": qt_ink, "wpf": wpf_ink,
                                     "note": "同一标题文字墨水宽度不一致"})
                elif delta > tol + 24:
                    findings.append({"kind": "UNVERIFIED", "key": "h1.blockW", "qt": a.get("w"), "wpf": b.get("w"),
                                     "note": "块级 h1 随 #summary 父宽拉伸，应用文字 Range 宽度对照"})
                continue
            if delta > tol + 24 and key in {"card", "rail", "querybar", "h1"}:
                kind = "UNVERIFIED" if inner_mismatch else "MIGRATION REGRESSION"
                findings.append({"kind": kind, "key": f"{key}.{field}", "qt": a.get(field), "wpf": b.get(field),
                                 "note": "客户区宽度不同，绝对像素不可比" if inner_mismatch else ""})
        if a.get("fontSize") != b.get("fontSize"):
            findings.append({"kind": "MIGRATION REGRESSION", "key": f"{key}.fontSize", "qt": a.get("fontSize"), "wpf": b.get("fontSize")})
    viewport = qt.get("viewport")
    card = qt.get("card")
    if viewport and card and not card.get("hidden"):
        if horizontal_overflow(Rect(card["x"], card["y"], card["w"], card["h"]),
                               Rect(viewport["x"], viewport["y"], viewport["w"], viewport["h"]), tol=2):
            findings.append({"kind": "BASELINE DEFECT", "key": "qt.card.overflow", "note": "旧版卡片已超出宫格"})
    w_view, w_card = wpf.get("viewport"), wpf.get("card")
    if w_view and w_card and not w_card.get("hidden"):
        if horizontal_overflow(Rect(w_card["x"], w_card["y"], w_card["w"], w_card["h"]),
                               Rect(w_view["x"], w_view["y"], w_view["w"], w_view["h"]), tol=2):
            qt_overflow = any(item["key"] == "qt.card.overflow" for item in findings)
            findings.append({"kind": "BASELINE DEFECT" if qt_overflow else "MIGRATION REGRESSION",
                             "key": "wpf.card.overflow", "note": "新版卡片超出宫格"})
    custom = wpf.get("custom")
    log = wpf.get("archiveLog")
    table = wpf.get("archiveTable")
    if custom and log and table and not custom.get("hidden"):
        page = Rect(0, 0, wpf_inner.get("w") or 0, wpf_inner.get("h") or 0)
        for name, box in (("archiveLog", log), ("archiveTable", table)):
            child = Rect(box["x"], box["y"], box["w"], box["h"])
            if not contained_in(child, page, tol=4) and box["h"] > page.h * 0.7:
                findings.append({"kind": "BASELINE DEFECT", "key": name, "note": "失败记录可能撑破视口（既有归档布局风险）"})
    return findings


def desktop_exe() -> Path:
    repo = Path(__file__).resolve().parents[2]
    for path in (
        repo / "_tmp" / "agent_runs" / "webview2_p3" / "payload" / "SmmDesktop.exe",
        repo / "_tmp" / "agent_runs" / "webview2_p2" / "build" / "SmmDesktop.exe",
        repo / "_tmp" / "agent_runs" / "webview2_p15" / "build" / "SmmDesktop.exe",
    ):
        if path.is_file():
            return path
    raise AssertionError("SmmDesktop.exe missing")


def launch_packaged(exe: Path, isolated_root: Path, evidence: Path, extra: list[str], env: dict, *, timeout: int = 240):
    """Launch a published/installed host. Does not inject repo Python or DOTNET_ROOT."""
    import os
    import subprocess
    merged = env.copy()
    if "WINDIR" not in merged:
        merged = {**os.environ, **merged}
    merged.pop("SMM_PYTHON", None)
    merged.pop("SMM_ALLOW_PRODUCTION_BACKEND", None)
    merged.pop("DOTNET_ROOT", None)
    evidence.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [
            str(exe),
            "--isolated-root", str(isolated_root),
            "--evidence", str(evidence),
            *extra,
        ],
        cwd=str(exe.parent),
        env=merged,
        timeout=timeout,
        check=False,
        capture_output=True,
        text=True,
    )


def launch_wpf(exe: Path, isolated_root: Path, evidence: Path, extra: list[str], env: dict, *, timeout: int = 180):
    import os
    import subprocess
    import sys
    from pathlib import Path as P
    repo = P(__file__).resolve().parents[2]
    merged = env.copy()
    merged["SMM_PYTHON"] = sys.executable
    merged.pop("SMM_ALLOW_PRODUCTION_BACKEND", None)
    dotnet = str(repo / "_tmp" / "tools" / "dotnet10")
    merged["DOTNET_ROOT"] = dotnet
    merged["DOTNET_MULTILEVEL_LOOKUP"] = "0"
    merged["PATH"] = dotnet + os.pathsep + merged.get("PATH", "")
    evidence.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [
            str(exe),
            "--isolated-root", str(isolated_root),
            "--evidence", str(evidence),
            "--python", sys.executable,
            "--repo", str(repo),
            *extra,
        ],
        cwd=str(repo), env=merged, timeout=timeout, check=False, capture_output=True, text=True,
    )


STABILITY_JS = r"""
(async () => {
  const wait = (ms) => new Promise(r => setTimeout(r, ms));
  const shot = (name) => {
    const card = document.querySelector('.card');
    const r = card ? card.getBoundingClientRect() : null;
    const insp = document.getElementById('inspector');
    return {
      name, space: S.space, scroll: document.getElementById('viewport')?.scrollTop || 0,
      cards: document.querySelectorAll('.card').length, assets: (S.assets||[]).length,
      card: r ? {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)} : null,
      inspectorHidden: !insp || insp.hidden, inner: innerWidth
    };
  };
  const frames = [];
  const vp = document.getElementById('viewport');
  frames.push(shot('start'));
  if (vp) {
    vp.scrollTop = 400; await wait(80); frames.push(shot('scroll1'));
    vp.scrollTop = 1800; await wait(80); frames.push(shot('scroll2'));
    vp.scrollTop = 0; await wait(80); frames.push(shot('scrollHome'));
  }
  for (let i = 0; i < Math.min(8, (S.assets||[]).length); i++) {
    inspect(S.assets[i]); await wait(40);
  }
  frames.push(shot('inspectorBurst'));
  document.getElementById('search').value = 'Alpha';
  document.getElementById('search').dispatchEvent(new Event('input'));
  await wait(80); frames.push(shot('search'));
  document.getElementById('search').value = '';
  document.getElementById('search').dispatchEvent(new Event('input'));
  await wait(80); frames.push(shot('searchClear'));
  for (const id of ['deployment-nav','acquisition-nav','custom-nav','library-nav']) {
    document.getElementById(id).click(); await wait(160);
    frames.push(shot(id));
  }
  window.__smmStability = frames;
  return frames;
})()
"""
