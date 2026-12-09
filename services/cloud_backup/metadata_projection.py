"""Task-local metadata path for an asset whose payload is already published."""

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from services.business_resources import checked_resource_path


_active = ContextVar('smm_cloud_metadata_projection', default=None)


def projection_path(db, identity):
    base = Path(db.db_path).parent
    return checked_resource_path(base, base / 'asset-metadata' / identity)


@contextmanager
def use_projection(db, mod_id, folder):
    token = _active.set((db, str(mod_id), folder))
    try:
        yield folder
    finally:
        _active.reset(token)


def projection_for(db, mod_id):
    value = _active.get()
    if value is not None and value[0] is db and value[1] == str(mod_id):
        return value[2]
    return None
