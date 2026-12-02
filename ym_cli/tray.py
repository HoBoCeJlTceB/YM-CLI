"""Windows system tray icon & console window icon for ym-cli."""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Callable, Optional


def get_asset_path(filename: str) -> Optional[Path]:
    """Locate asset file both in source tree and in PyInstaller _MEIPASS bundle."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / "ym_cli" / "assets" / filename)
    candidates.append(Path(__file__).resolve().parent / "assets" / filename)
    for p in candidates:
        if p.exists():
            return p
    return None


def set_console_icon() -> None:
    """Set the Windows console window icon to logo.ico."""
    if os.name != "nt":
        return
    ico_path = get_asset_path("logo.ico")
    if not ico_path:
        return
    try:
        import ctypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = kernel32.GetConsoleWindow()
        if not hwnd:
            return
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        WM_SETICON = 0x0080
        hicon_big = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, 32, 32, LR_LOADFROMFILE)
        hicon_small = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
        if hicon_big:
            user32.SendMessageW(hwnd, WM_SETICON, 1, hicon_big)
        if hicon_small:
            user32.SendMessageW(hwnd, WM_SETICON, 0, hicon_small)
    except Exception:
        pass


class TrayController:
    """Manages the pystray system tray icon in a background daemon thread."""

    def __init__(
        self,
        on_toggle_pause: Callable[[], None],
        on_next: Callable[[], None],
        on_prev: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        self._on_toggle_pause = on_toggle_pause
        self._on_next = on_next
        self._on_prev = on_prev
        self._on_quit = on_quit
        self._icon = None

    def start(self) -> None:
        png_path = get_asset_path("logo.png")
        if not png_path:
            return
        try:
            import pystray
            from PIL import Image

            img = Image.open(png_path).convert("RGBA")
            menu = pystray.Menu(
                pystray.MenuItem("Пауза / Продолжить", lambda icon, item: self._on_toggle_pause()),
                pystray.MenuItem("Следующий трек", lambda icon, item: self._on_next()),
                pystray.MenuItem("Предыдущий трек", lambda icon, item: self._on_prev()),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Выход", lambda icon, item: self._on_quit()),
            )
            self._icon = pystray.Icon("ym-cli", img, "ym-cli — Яндекс Музыка", menu)
            threading.Thread(target=self._icon.run, daemon=True).start()
        except Exception:
            self._icon = None

    def update_title(self, text: str) -> None:
        if self._icon is not None:
            try:
                self._icon.title = text[:127]
            except Exception:
                pass

    def stop(self) -> None:
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
            self._icon = None
