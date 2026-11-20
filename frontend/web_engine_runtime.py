"""Qt WebEngine process flags and lifecycle diagnostics.

Must run before QApplication. Does not disable GPU.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import Qt, QCoreApplication

logger = logging.getLogger(__name__)

OCCLUSION_FLAG = "--disable-features=CalculateNativeWinOcclusion"
_prepared = False


def prepare_webengine() -> None:
    """Share the OpenGL context and stop Chromium from treating native Qt
    dialogs as a fully occluded window (white client / black fragments).

    Call before constructing QApplication. Existing flags are preserved.
    GPU remains enabled.
    """
    global _prepared
    flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
    if OCCLUSION_FLAG not in flags:
        os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = (flags + " " + OCCLUSION_FLAG).strip()
    app = QCoreApplication.instance()
    if app is None:
        QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)
    else:
        logger.info("QApplication already exists; AA_ShareOpenGLContexts not changed")
    _prepared = True
    _init_log_path()
    write("prepare", detail="webengine", extra={
        "shareGl": bool(QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)) if app is None else "existing-app",
        "flags": os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")[:240],
        "gpuDisabled": "--disable-gpu" in os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", ""),
    })


def _init_log_path() -> Path:
    override = os.environ.get("SMM_WEBENGINE_LOG", "").strip()
    if override:
        path = Path(override)
    else:
        path = Path(os.environ.get("LOCALAPPDATA", ".")) / "SteamModManager" / "WorkshopLibrary" / "webengine-lifecycle.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def write(stage: str, *, detail: str = "", extra: dict | None = None) -> None:
    row = {
        "ts": datetime.now(timezone.utc).astimezone().isoformat(),
        "pid": os.getpid(),
        "stage": stage,
    }
    if detail:
        row["detail"] = detail[:240]
    if extra:
        for key, value in extra.items():
            if key in {"params", "payload", "arguments", "result", "html"}:
                continue
            if isinstance(value, str):
                row[key] = value[:160]
            else:
                row[key] = value
    line = json.dumps(row, ensure_ascii=False)
    logger.info("webengine %s %s", stage, detail)
    try:
        path = _init_log_path()
        if path.stat().st_size > 1_500_000 if path.is_file() else False:
            bak = path.with_suffix(".jsonl.1")
            if bak.exists():
                bak.unlink()
            path.replace(bak)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass
