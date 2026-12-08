"""Steam Workshop importer.

Identity flow (do not invert):
    Steam Workshop ID → external_id → workspace_id
Internal PK (``mods.mod_id``) is database-only. For Steam the PK historically
equals Workshop ID; that coincidence must not be treated as Internal → Workspace.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.mod_platform import PLATFORM_STEAM, ModFilesBundle, steam_workshop_url
from services.importers.importer_base import (
    MISSING_GAME_CONTEXT,
    ImportContext,
    ImportResult,
    ModImporter,
    coerce_import_context,
    is_invalid_game_name,
    resolve_game_for_import,
)
from services.importers.materialize import materialize_imported_mod
from services.importers.source_files import apply_steam_file_semantics


def parse_workshop_id(value):
    """The existing Steam importer input contract, shared with preview."""
    mid=str(value or '').strip()
    if not mid:raise ValueError('缺少 Workshop ID')
    if not mid.isdigit() and 'id=' in mid:mid=mid.split('id=',1)[-1].split('&',1)[0].strip()
    if not mid.isdigit():raise ValueError(f'无效的 Workshop ID：{value}')
    return mid


class SteamImporter(ModImporter):
    platform = PLATFORM_STEAM

    def detect(self, value: str) -> bool:
        text = str(value or "").strip()
        if text.isdigit():
            return True
        low = text.lower()
        return "steamcommunity.com" in low and "filedetails" in low

    def import_mod(
        self,
        *,
        workshop_id: str | int = "",
        title: str = "",
        app_id: int = 0,
        source_folder: str | Path = "",
        library_root: str | Path = "",
        game_name: str = "",
        context: ImportContext | dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> ImportResult:
        try:mid=parse_workshop_id(workshop_id)
        except ValueError as exc:return ImportResult(success=False,error=str(exc),platform=self.platform)

        ctx = coerce_import_context(context, game_id=app_id, game_name=game_name, app_id=app_id)
        resolved = resolve_game_for_import(
            context=ctx,
            game_name=game_name,
            app_id=int(app_id or 0),
            require_context=False,
        )
        if isinstance(resolved, ImportResult):
            return resolved
        resolved_app_id, resolved_game = resolved
        # Prefer explicit Steam app_id when provided; else ImportContext fallback.
        if int(app_id or 0) > 0:
            resolved_app_id = int(app_id)
        elif ctx is not None and ctx.game_id > 0:
            resolved_app_id = ctx.game_id
        if ctx is not None and ctx.game_name and (
            not game_name.strip() or is_invalid_game_name(game_name)
        ):
            resolved_game = ctx.game_name

        db = self._database()
        if int(resolved_app_id or 0) < 0 and db.get_game(int(resolved_app_id)) is None:
            return ImportResult(success=False, error=MISSING_GAME_CONTEXT, platform=self.platform)
        url = steam_workshop_url(mid)
        from services.importers.duplicate_check import check_import_duplicate

        dup = check_import_duplicate(
            db,
            platform=self.platform,
            workshop_id=mid,
            external_id=mid,
            source_url=url,
            app_id=int(resolved_app_id or 0),
        )
        if dup is not None:
            return dup

        folder = Path(str(source_folder or "")).expanduser() if source_folder else None
        if folder is not None and str(source_folder).strip() and not folder.is_dir():
            return ImportResult(
                success=False,
                error="Mod目录不存在",
                platform=self.platform,
            )

        name = (title or "").strip()
        from core.models import is_unknown_mod_title, library_mod_folder_fallback
        from services.identity_service import create_mod_identity

        # Folder materialization uses ``Mod_<id>`` when title is missing;
        # DB/UI may still resolve display via effective_title placeholders.
        folder_title = (
            name
            if name and not is_unknown_mod_title(name, published_file_id=mid)
            else library_mod_folder_fallback(mid)
        )
        created = create_mod_identity(
            db,
            platform=PLATFORM_STEAM,
            workshop_id=mid,
            external_id=mid,
            source_url=url,
            title=folder_title,
            app_id=int(resolved_app_id or 0),
            game_name=resolved_game,
        )
        info = db.get_mod_display_info(created.mod_id)
        if info is None:
            return ImportResult(
                success=False, error="Steam identity create failed", platform=self.platform
            )
        internal_mod_id = str(created.mod_id).strip()
        # Single Workshop Content semantics: empty bundle → deploy whole Mod.
        # Optional file_entries (tests / advanced) are annotated as steam_content.
        raw_entries = _kwargs.get("file_entries")
        if raw_entries:
            from core.mod_platform import ModFileEntry

            files = [
                e if isinstance(e, ModFileEntry) else ModFileEntry.from_dict(e)
                for e in raw_entries
            ]
            bundle = apply_steam_file_semantics(ModFilesBundle(files=files))
        else:
            bundle = ModFilesBundle()
        db.set_mod_files(internal_mod_id, bundle)

        managed = ""
        if library_root:
            dest = materialize_imported_mod(
                library_root=library_root,
                internal_id=internal_mod_id,
                title=folder_title,
                game_name=resolved_game,
                source_folder=folder if folder and folder.is_dir() else None,
                cover_source=_kwargs.get("cover_source") or _kwargs.get("cover_path"),
                context=ctx,
                allow_invalid_game_name=ctx is None,
            )
            managed = str(dest)

        return ImportResult(
            success=True,
            mod_id=internal_mod_id,
            platform=PLATFORM_STEAM,
            external_id=mid,
            source_url=url,
            title=info.display_name,
            display=info,
            files_count=len(bundle.files),
            managed_path=managed,
            game_id=int(resolved_app_id or 0),
            game_name=resolved_game,
        )
