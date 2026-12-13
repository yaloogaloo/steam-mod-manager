"""WH3 load-order workbench UX: fixed save status, race, compact, search, scope."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from frontend.library_adapter import LibraryAdapter
from frontend.web_window import OfflinePage, WebLibraryWindow
from tools.cover_visual_probe import evaluate, wait_until
from tools.wh3_order_ux_sandbox import initialize

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "_tmp" / "agent_runs" / "wh3_order_workbench_ux"


def _wait_order_idle(window, *, limit_s: float = 30.0) -> None:
    """Wait until save/flush queue drains.

    Shared ``wait_until`` (~8.5s) is a paint helper budget, not an order-save
    SLA. Idle is defined by frontend ownership flags, not a blind sleep bump.
    """
    import time as _time

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    deadline = _time.perf_counter() + limit_s
    while _time.perf_counter() < deadline:
        state = evaluate(
            window,
            "Boolean(!orderSaving && !orderPending && "
            "!(typeof orderFlushQueued!=='undefined' && orderFlushQueued))",
        )
        if state:
            return
        QTest.qWait(50)
        if app:
            app.processEvents()
    raise TimeoutError("order save/flush did not become idle")


@pytest.mark.parametrize("viewport", [(1728, 891), (1280, 720)])
def test_wh3_order_workbench_ux_contracts(tmp_path, monkeypatch, viewport):
    app = QApplication.instance() or QApplication([])
    resources = initialize(tmp_path / "wh3-order-ux", count=43)
    errors = []
    monkeypatch.setattr(
        OfflinePage,
        "javaScriptConsoleMessage",
        lambda self, level, message, line, source: errors.append(message),
    )
    window = WebLibraryWindow(LibraryAdapter(resources.db, writable=True), resources=resources)
    window.setFixedSize(*viewport)
    window.show()
    js = lambda code: evaluate(window, code)
    wait = lambda code: wait_until(window, code)
    out = EVIDENCE / f"qt_{viewport[0]}x{viewport[1]}"
    out.mkdir(parents=True, exist_ok=True)
    order_path = resources.path("config/load_order/wh3.json")
    projection = resources.path("games/Warhammer3/used_mods.txt")
    try:
        wait("typeof S!=='undefined'&&S.snapshot")
        js("$('game').value='1142710';load()")
        wait("!$('refresh').disabled&&S.assets.length>=43")
        js("$('deployment-nav').click()")
        wait("deploymentData?.rows.length>=43&&deploymentData.enabled")

        # --- before/after jump root-cause evidence ---
        before_jump = json.loads(
            js(
                """JSON.stringify((()=>{
              const list=document.getElementById('deployment-list');
              const top0=list.getBoundingClientRect().top;
              // Pre-fix pattern: a flow-participating status banner above the list.
              const banner=document.createElement('p');
              banner.id='__legacy-order-status';
              banner.textContent='顺序已保存并完成游戏投影';
              banner.style.cssText='margin:0 0 12px;color:#e6c15a;font-size:12px;';
              list.parentNode.insertBefore(banner, list);
              const top1=list.getBoundingClientRect().top;
              return {top0,top1,jump:Math.abs(top1-top0),bannerId:banner.id};
            })())"""
            )
        )
        assert before_jump["jump"] > 8, before_jump
        assert window.grab().save(str(out / "01-before-pattern-simulated.png"))
        js("document.getElementById('__legacy-order-status')?.remove()")

        heading_h = js("document.querySelector('.deployment-heading').getBoundingClientRect().height")
        list_top = js("document.getElementById('deployment-list').getBoundingClientRect().top")
        js("setOrderSaveStatus('saving','保存中…')")
        QTest.qWait(30)
        js("setOrderSaveStatus('saved','已保存','顺序已保存并完成游戏投影')")
        QTest.qWait(30)
        js("setOrderSaveStatus('error','保存失败','投影失败示例')")
        QTest.qWait(30)
        js("setOrderSaveStatus('saved','已保存')")
        assert abs(js("document.querySelector('.deployment-heading').getBoundingClientRect().height") - heading_h) < 0.5
        assert abs(js("document.getElementById('deployment-list').getBoundingClientRect().top") - list_top) < 0.5
        assert js("$('deployment-status').getBoundingClientRect().height===0")
        assert window.grab().save(str(out / "02-after-fixed-status.png"))

        # Compact WH3 scope
        assert js("!!$('current-deployment-view').classList.contains('order-workbench-compact')")
        assert js("!!$('deployment-help-panel').hidden && !$('order-toolbar').hidden && !$('order-rules-toggle').hidden")
        row_h = js("document.querySelector('.deployment-row').getBoundingClientRect().height")
        assert 38 <= row_h <= 42, row_h
        assert js("!document.querySelector('[data-order-top]') && !!document.querySelector('[data-order-more]')")
        assert js("document.querySelectorAll('.deployment-row').length===deploymentData.rows.length")

        # Rules panel (popover, not dialog display leak)
        js("$('order-rules-toggle').click()")
        wait("$('order-rules-panel').matches(':popover-open')")
        assert js("getComputedStyle($('order-rules-panel')).display!=='none'")
        list_top_rules = js("document.getElementById('deployment-list').getBoundingClientRect().top")
        assert abs(list_top_rules - list_top) < 1.0
        js("$('order-rules-panel').hidePopover()")
        wait("!$('order-rules-panel').matches(':popover-open')")

        # Search locate — no filter, no save
        before_order = json.loads(js("JSON.stringify(deploymentData.order)"))
        before_bytes = order_path.read_bytes()
        js("$('deployment-list').scrollTop=0")
        target_name = js("deploymentData.rows[30].name")
        js("$('order-search').value=" + json.dumps(target_name) + ";runOrderSearch($('order-search').value)")
        wait("orderSearchHits.length>=1 && orderSearchIndex===0")
        assert js("document.querySelector('.deployment-row.order-search-current')?.dataset.orderId===orderSearchHits[0]")
        assert js("document.querySelectorAll('.deployment-row').length===deploymentData.rows.length")
        assert json.loads(js("JSON.stringify(deploymentData.order)")) == before_order
        assert order_path.read_bytes() == before_bytes
        js("$('order-search-clear').click()")
        wait("orderSearchHits.length===0")

        # Continuous reorder without list jump; preserve scroll
        js("$('deployment-list').scrollTop=400;globalThis._scrollKeep=$('deployment-list').scrollTop")
        mid = js("deploymentData.order[20]")
        for _ in range(5):
            js("document.querySelector('[data-order-id=\"" + mid + "\"] [data-order-up]:not(:disabled)')?.click()")
            QTest.qWait(40)
        _wait_order_idle(window)
        assert abs(js("$('deployment-list').scrollTop") - js("globalThis._scrollKeep")) < 80
        assert abs(js("document.getElementById('deployment-list').getBoundingClientRect().top") - list_top) < 0.5
        assert window.grab().save(str(out / "03-after-rapid-up.png"))

        # Rapid race: slow first save must not clobber a newer optimistic order
        js(
            """(()=>{
              globalThis.__origRpc=rpc;
              globalThis.__saveCount=0;
              rpc=async (op,args,...rest)=>{
                if(op==='order-save'){
                  const n=++globalThis.__saveCount;
                  if(n===1) await new Promise(r=>setTimeout(r,250));
                  return globalThis.__origRpc(op,args,...rest);
                }
                return globalThis.__origRpc(op,args,...rest);
              };
            })()"""
        )
        first = js("deploymentData.order[0]")
        last = js("deploymentData.order[deploymentData.order.length-1]")
        js("extremeOrder(" + json.dumps(last) + ", true)")
        wait("deploymentData.order[0]===" + json.dumps(last))
        js("extremeOrder(" + json.dumps(first) + ", true)")
        wait("deploymentData.order[0]===" + json.dumps(first))
        _wait_order_idle(window)
        wait("globalThis.__saveCount>=2")
        js("rpc=globalThis.__origRpc")
        final = json.loads(js("JSON.stringify(deploymentData.order)"))
        assert final[0] == first, final[:3]
        assert json.loads(order_path.read_text("utf8"))["order"] == final
        proj = projection.read_text("utf8")
        assert "add_working_directory" in proj

        # Drag drop-indicator class path (synthetic events for indicator only; real mouse covered in WebView2)
        js(
            """(()=>{
              const rows=[...document.querySelectorAll('[data-order-id]')];
              const d=new DataTransfer();
              rows[5].querySelector('.drag-handle').dispatchEvent(new DragEvent('dragstart',{bubbles:true,dataTransfer:d}));
              const rect=rows[8].getBoundingClientRect();
              const y=rect.top+2;
              rows[8].dispatchEvent(new DragEvent('dragover',{bubbles:true,clientY:y,dataTransfer:d}));
              globalThis.__dropClass=!!document.querySelector('.order-drop-before');
              rows[8].dispatchEvent(new DragEvent('drop',{bubbles:true,clientY:y,dataTransfer:d}));
            })()"""
        )
        _wait_order_idle(window)
        assert js("globalThis.__dropClass===true")

        # More menu + detail
        js("document.querySelectorAll('[data-order-more]')[1].click()")
        wait("$('order-more-menu').matches(':popover-open')")
        assert js("!!$('order-more-menu').querySelector('[data-order-menu-top]') && !$('order-more-menu').querySelector('[data-order-menu-top]').disabled")
        assert js("$('order-more-menu').parentElement===document.body")
        js("document.querySelector('[data-order-menu-view]').click()")
        wait("deploymentDetail?.data")
        js("$('deployment-detail-close').click()")
        wait("!deploymentDetail")

        # Non-WH3 game keeps legacy five-button row (no compact)
        js("$('game').value='43';load()")
        wait("deploymentData?.game==='43'")
        assert js("!$('current-deployment-view').classList.contains('order-workbench-compact')")
        assert js("!!$('order-toolbar').hidden")
        if js("deploymentData?.enabled"):
            assert js("!!document.querySelector('[data-order-top]') && !!document.querySelector('[data-order-view]')")

        # Leave deployment: menus closed
        js("$('library-nav').click()")
        wait("S.space==='library'")
        assert js("!$('order-more-menu').matches(':popover-open') && !$('order-rules-panel').matches(':popover-open')")

        report = {
            "viewport": viewport,
            "before_jump": before_jump,
            "row_height": row_h,
            "final_order_head": final[:5],
            "order_file_matches": True,
        }
        (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
        assert not errors, errors
    finally:
        window.bridge.shutdown()
        window.close()
        app.processEvents()
        resources.db.close()


def test_wh3_order_css_scope_and_dialog_static():
    css = (REPO / "frontend/web/style.css").read_text(encoding="utf8")
    js = (REPO / "frontend/web/deployment.js").read_text(encoding="utf8")
    html = (REPO / "frontend/web/index.html").read_text(encoding="utf8")
    assert "order-workbench-compact" in css
    assert "#current-deployment-view.order-workbench-compact" in css
    assert "order-save-status" in html and "order-toolbar" in html
    assert "orderPending" in js and "orderSaveSeq" in js
    assert "runOrderSearch" in js
    # Must not force popover display via dialog [open] anti-pattern on these nodes.
    assert "#order-rules-panel[open]" not in css
    assert "#order-more-menu[open]" not in css
    assert "display: none !important" in css and "#deployment-status" in css
    assert "未准入" not in js
    assert "当前游戏按文件名/游戏内置规则加载，无需手动排序" in js
    assert "#deployment-space > .workbench-tabs button.active" in css
    snapshots = (REPO / "frontend/web/snapshots.js").read_text(encoding="utf8")
    assert 'class="ghost" data-snapshot-update=' in snapshots
    assert 'class="danger" data-snapshot-delete=' in snapshots
    assert "snapshot-update-btn" not in snapshots
