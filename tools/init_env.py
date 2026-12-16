"""Create local credentials once. Existing configurations are never modified."""

import asyncio
import os
import secrets
from pathlib import Path


def create_env(root: Path) -> None:
    template = (root / ".env.example").read_text(encoding="utf-8")
    for name in ("APP_SECRET_KEY", "DASHBOARD_PASSWORD"):
        template = template.replace(f"{name}=\n", f"{name}={secrets.token_urlsafe(32)}\n")
    try:
        fd = os.open(root / ".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print("Keeping existing .env. Check APP_SECRET_KEY and DASHBOARD_PASSWORD.")
        return
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(template)
    print("Created .env. Keep it private and back it up securely.")


if __name__ == "__main__":
    asyncio.run(asyncio.to_thread(create_env, Path(__file__).resolve().parents[1]))
