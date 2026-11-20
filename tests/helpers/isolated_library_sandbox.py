"""Seed an isolated library SQLite tree for WebView2 host probes."""
from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from core.db_manager import DatabaseManager


def seed_isolated_library(root: Path) -> Path:
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    (root / "mod").mkdir(exist_ok=True)
    db_path = data / "mod_manager.db"
    db = DatabaseManager(db_path)
    db._conn.execute(
        "INSERT INTO games(app_id,name,updated_at) VALUES(42,'Alpha Game','2026-01-01'),(99,'Beta Game','2026-01-01')"
    )
    db._conn.execute(
        "INSERT INTO mods(mod_id,app_id,internal_id,workspace_id,title,updated_at,local_size_bytes,local_size_status,type_id,deploy_status) "
        "VALUES(17,42,?,'ws-alpha','Alpha Mod','2026-01-01',0,'ok',3,'deployed')",
        (str(uuid4()),),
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
    return db_path
