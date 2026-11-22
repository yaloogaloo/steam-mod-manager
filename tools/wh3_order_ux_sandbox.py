"""Isolated WH3 load-order workbench fixture with many deployed members."""
from __future__ import annotations

import json
from pathlib import Path

from tools.web_order_sandbox import initialize as base_initialize


def initialize(root, *, count: int = 43):
    """Create an isolated WH3 library with ``count`` deployed mods (minimum 2)."""
    if count < 2:
        raise ValueError("count must be >= 2")
    resources = base_initialize(root)
    with resources.bind():
        from services.deploy import ModDeployer
        from services.identity_service import create_mod_identity, identity_create_scope

        existing = [
            r[0]
            for r in resources.db._conn.execute(
                "SELECT internal_id FROM mods WHERE app_id=1142710 AND deploy_status='deployed' ORDER BY mod_id"
            )
        ]
        need = count - len(existing)
        deployer = ModDeployer(library_root=resources.path("mod"), db=resources.db, resources=resources)
        for i in range(need):
            wid = str(910000 + i)
            title = f"OrderProbe {i:02d}"
            with identity_create_scope():
                identity = create_mod_identity(
                    resources.db,
                    platform="Steam",
                    external_id=wid,
                    workshop_id=wid,
                    title=title,
                    app_id=1142710,
                    game_name="Warhammer3",
                    operation="import",
                )
            folder = resources.path("mod/Warhammer3") / f"OrderProbe{i:02d}"
            (folder / ".info").mkdir(parents=True)
            (folder / f"probe{i:02d}.pack").write_bytes(f"PROBE-{wid}".encode())
            (folder / ".info/metadata.json").write_text(
                json.dumps(
                    {
                        "internal_id": identity.internal_id,
                        "workspace_id": wid,
                        "published_file_id": wid,
                        "platform": "Steam",
                        "title": title,
                        "app_id": 1142710,
                    }
                ),
                encoding="utf8",
            )
            resources.db.update_mod_identity_fields(
                identity.mod_id,
                last_known_path=str(folder),
                folder_present=True,
                title=title,
                game_name="Warhammer3",
            )
            native = resources.path("games/steamapps/workshop/content/1142710") / wid
            native.mkdir(parents=True, exist_ok=True)
            (native / f"probe{i:02d}.pack").write_bytes(f"WORKSHOP-{wid}".encode())
            assert deployer.deploy_mod(identity.internal_id)["success"]
        (resources.root / ".smm-order-ux-sandbox").write_text(str(count), encoding="utf8")
    return resources
