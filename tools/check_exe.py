"""Exercise an extracted release in isolation, without loading any actual account."""
import asyncio
import os
import tempfile
from pathlib import Path
from zipfile import ZipFile

import httpx

from app.launcher import bind_dashboard


def extract(folder):
    with ZipFile("dist/FunPayPilot-v2.3.1-win64.zip") as archive:
        excluded = {".env", "credentials.txt", "backups", "diagnostics"}
        for name in archive.namelist():
            path = Path(name.lower())
            if excluded.intersection(path.parts) or path.suffix in (".db", ".sqlite", ".sqlite3"):
                raise ValueError("Private data found in archive")
        archive.extractall(folder)


async def check():
    tmp = await asyncio.to_thread(tempfile.TemporaryDirectory)
    root = Path(tmp.name)
    folder = root / "FunPayPilot"
    try:
        await asyncio.to_thread(extract, root)
        env = {k: v for k, v in os.environ.items()
               if k.upper() not in {"APP_SECRET_KEY", "DASHBOARD_PASSWORD", "DATABASE_URL"}}
        with bind_dashboard() as sock:
            port = sock.getsockname()[1]
        process = await asyncio.create_subprocess_exec(
            str(folder / "FunPayPilot.exe"), "--smoke-test", cwd=root, env=env)
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=1) as client:
                for _ in range(60):
                    if process.returncode is not None:
                        log = folder / "smoke.log"
                        if await asyncio.to_thread(log.exists):
                            print(await asyncio.to_thread(log.read_text, encoding="utf-8"))
                        raise RuntimeError(f"Early exit {process.returncode}")
                    try:
                        response = await client.get(f"http://127.0.0.1:{port}/health")
                    except httpx.TransportError:
                        await asyncio.sleep(.25)
                        continue
                    if response.status_code != 200 or response.json() != {"status":"ok"}:
                        raise RuntimeError("Unexpected health response")
                    print("GET /health", port, response.status_code, response.text)
                    for path in ("/", "/static/automation.js", "/api/account"):
                        result = await client.get(f"http://127.0.0.1:{port}{path}")
                        if result.status_code != 200 or "www-authenticate" in result.headers:
                            raise RuntimeError(f"Unexpected access challenge for {path}")
                        print("GET", path, result.status_code, "without credentials")
                    break
                else:
                    raise TimeoutError("No response")
        finally:
            try:
                code = await asyncio.wait_for(process.wait(), timeout=20)
            except TimeoutError:
                process.terminate()
                await process.wait()
                raise
        if code:
            raise RuntimeError(f"Exit {code}")
        if await asyncio.to_thread((folder / "CREDENTIALS.txt").exists):
            raise RuntimeError("Unexpected credentials file")
        for file in (".env", "funpay_pilot.db"):
            if not await asyncio.to_thread((folder / file).is_file):
                raise RuntimeError("Missing " + file)
        print("Desktop shutdown OK")
    finally:
        await asyncio.to_thread(tmp.cleanup)


if __name__ == "__main__":
    asyncio.run(check())
