"""Local desktop entry point. GUI libraries are optional in console mode."""
import asyncio
import os
import secrets
import socket
import sys
import webbrowser

import uvicorn

from app.core.paths import DATA_DIR


def _bootstrap(folder):
    env = folder / ".env"
    if env.exists():
        return False
    password = "-".join(secrets.token_hex(3) for _ in range(4))
    values = (f"APP_SECRET_KEY={secrets.token_urlsafe(32)}\n"
              f"DASHBOARD_PASSWORD={password}\nREPRICER_DRY_RUN=true\n")
    try:
        with open(env, "x", encoding="utf-8", opener=_private) as file:
            file.write(values)
    except FileExistsError:
        return False
    try:
        with open(folder / "CREDENTIALS.txt", "x", encoding="utf-8-sig", opener=_private) as file:
            file.write(f"FunPay Pilot\nЛогин: admin\nПароль: {password}\n"
                       "Сохраните пароль и удалите эту памятку. Не передавайте .env другим людям.\n")
    except FileExistsError:
        pass
    return True


def _private(name, flags):
    return os.open(name, flags, 0o600)


async def bootstrap(folder=DATA_DIR):
    return await asyncio.to_thread(_bootstrap, folder)


def bind_dashboard():
    # Keep the selected socket bound until Uvicorn takes ownership.
    for port in range(8000, 8021):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if os.name == "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind(("127.0.0.1", port))
            sock.setblocking(False)
            return sock
        except OSError:
            sock.close()
    raise OSError("Нет свободного порта 8000–8020")


def desktop():
    if os.name != "nt" or "--headless" in sys.argv or "--smoke-test" in sys.argv:
        return False
    import ctypes
    return bool(ctypes.windll.user32.GetShellWindow())


def message(text):
    import ctypes
    ctypes.windll.user32.MessageBoxW(None, text, "FunPay Pilot", 0x40040)


def tray_icon(url, password, stop):
    import pystray
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (64, 64))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((1, 1, 62, 62), radius=15, fill="#151927")
    draw.polygon([(8, 27), (55, 10), (37, 55), (29, 36), (46, 19), (24, 32)], fill="#91adff")
    item = pystray.MenuItem
    return pystray.Icon("FunPay Pilot", image, "FunPay Pilot", pystray.Menu(
        item("Открыть дашборд", lambda: webbrowser.open(url), default=True),
        item("Показать пароль доступа", lambda: message("Логин: admin\nПароль: " + password)),
        item("Открыть папку с данными", lambda: os.startfile(str(DATA_DIR))),
        pystray.Menu.SEPARATOR,
        item("Выход", stop),
    ))


async def serve():
    from app.core.config import get_settings
    from app.main import app

    await bootstrap()
    get_settings.cache_clear()
    settings = await asyncio.to_thread(get_settings)
    if not settings.dashboard_password.strip() or not settings.app_secret_key.strip():
        raise ValueError("Проверьте настройки .env")
    with bind_dashboard() as sock:
        host, port = sock.getsockname()
        url = f"http://{host}:{port}/"
        server = uvicorn.Server(uvicorn.Config(
            app, host=host, port=port, log_config=None, access_log=False,
            loop="asyncio", http="h11", ws="none", timeout_graceful_shutdown=10))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        icon = worker = None
        loop = asyncio.get_running_loop()

        def stop():
            loop.call_soon_threadsafe(setattr, server, "should_exit", True)

        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("Сервер не запущен")
                await asyncio.sleep(.05)
            if "--smoke-test" in sys.argv:
                # Run the real template and static routes without transmitting credentials.
                import httpx
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                             base_url=url, auth=("admin", settings.dashboard_password)) as web:
                    for path in ("/", "/static/automation.js"):
                        (await web.get(path)).raise_for_status()
                if os.name == "nt":
                    await asyncio.to_thread(tray_icon, url, settings.dashboard_password, stop)
                await asyncio.sleep(6)
                stop()
            elif desktop():
                try:
                    icon = await asyncio.to_thread(tray_icon, url, settings.dashboard_password, stop)
                    worker = asyncio.create_task(asyncio.to_thread(icon.run))
                except (ImportError, OSError, NotImplementedError):
                    icon = None
                await asyncio.to_thread(webbrowser.open, url)
            elif sys.stdout:
                print(url, flush=True)
            await task
        finally:
            server.should_exit = True
            if icon:
                await asyncio.to_thread(icon.stop)
            if worker:
                await asyncio.gather(worker, return_exceptions=True)
            if not task.done():
                await task


if __name__ == "__main__":
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        if "--smoke-test" in sys.argv:
            import traceback
            frames = traceback.extract_tb(exc.__traceback__)
            lines = [f"{frame.name}:{frame.lineno}" for frame in frames]
            lines.append(type(exc).__name__)
            if isinstance(exc, ModuleNotFoundError):
                lines.append(exc.name)
            (DATA_DIR / "smoke.log").write_text("\n".join(lines), encoding="utf-8")
        if desktop():
            message("Не удалось запустить панель. Проверьте доступ к папке, .env и порты 8000–8020.")
        raise SystemExit(1) from None
