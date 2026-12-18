"""Build in a fresh staging area, never include data from a previous desktop run."""
import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
NAME = "FunPayPilot"
VERSION = "2.3.0"


def package(stage):
    target = DIST / NAME
    if target.exists():
        # Preserve prior installations, especially generated credentials and databases.
        raise FileExistsError("Move dist/FunPayPilot out of the build directory before rebuilding")
    archive = shutil.make_archive(str(DIST / f"{NAME}-v{VERSION}-win64"), "zip", stage, NAME)
    (stage / NAME).rename(target)
    print(archive)


async def build():
    if sys.platform != "win32" or sys.maxsize <= 2**32 or sys.prefix == sys.base_prefix:
        raise RuntimeError("Use 64-bit Windows Python from .venv")
    await asyncio.to_thread(DIST.mkdir, exist_ok=True)
    stage = Path(await asyncio.to_thread(tempfile.mkdtemp, dir=DIST))
    args = [
        sys.executable, "-m", "PyInstaller", "--onedir", "--noconsole", "--noconfirm",
        "--name", NAME, "--distpath", str(stage), "--specpath", "build", "--workpath", "build",
        "--paths", str(ROOT), "--noupx", "--log-level", "WARN",
        "--add-data", f"{ROOT}/app/web/templates;app/web/templates",
        "--add-data", f"{ROOT}/app/web/static;app/web/static",
        "--hidden-import", "sqlalchemy.dialects.sqlite.aiosqlite",
        "--hidden-import", "sqlalchemy.ext.asyncio",
        "--hidden-import", "aiosqlite", "--hidden-import", "cryptography.fernet",
        "--hidden-import", "pystray._win32", "--hidden-import", "PIL.IcoImagePlugin",
        "--collect-submodules", "uvicorn", "--copy-metadata", "apscheduler",
        "--hidden-import", "apscheduler.triggers.interval",
        "--hidden-import", "apscheduler.executors.asyncio",
        "--hidden-import", "apscheduler.jobstores.memory",
        "app/launcher.py",
    ]
    proc = await asyncio.create_subprocess_exec(*args, cwd=ROOT)
    if await proc.wait():
        raise SystemExit(proc.returncode)
    await asyncio.to_thread(package, stage)
    await asyncio.to_thread(stage.rmdir)


if __name__ == "__main__":
    asyncio.run(build())
