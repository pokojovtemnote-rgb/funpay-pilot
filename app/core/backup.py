"""Online SQLite snapshots. Only publish complete copies."""
import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from app.core.database import get_engine
from app.core.paths import DATA_DIR


def _list(folder):
    return sorted(folder.glob("pilot-*.sqlite3"), reverse=True)


def _copy(path, folder):
    folder.mkdir(parents=True, exist_ok=True)
    name = datetime.now(timezone.utc).strftime("pilot-%Y%m%d-%H%M%S-%f.sqlite3")
    dest = folder / name
    temp = dest.with_suffix(".partial")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(temp)) as target:
                source.backup(target, pages=256)
        temp.replace(dest)
        for old in _list(folder)[7:]:
            old.unlink(missing_ok=True)
        return name
    finally:
        temp.unlink(missing_ok=True)


async def backup(engine=None, folder=DATA_DIR / "backups"):
    url = (engine or get_engine()).url
    if url.get_backend_name() != "sqlite" or url.database in (None, "", ":memory:"):
        raise ValueError("Для копирования нужна файловая SQLite")
    return await asyncio.to_thread(_copy, Path(url.database), folder)


async def backups(folder=DATA_DIR / "backups"):
    return [p.name for p in await asyncio.to_thread(_list, folder)]
