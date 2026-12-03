"""System-wide global hotkeys (F7 Prev, F8 Pause, F9 Next) on Windows."""

from __future__ import annotations

import os
import threading
from typing import Callable, Optional


class GlobalHotkeyController:
    """Registers global F7 / F8 / F9 hotkeys that work over all windows (including games)."""

    def __init__(
        self,
        on_prev: Callable[[], None],
        on_toggle_pause: Callable[[], None],
        on_next: Callable[[], None],
    ) -> None:
        self._callbacks: dict[int, Callable[[], None]] = {
            0x76: on_prev,          # VK_F7
            0x77: on_toggle_pause,  # VK_F8
            0x78: on_next,          # VK_F9
        }
        self._thread: Optional[threading.Thread] = None
        self._thread_id: int = 0
        self._running = False
        self._ready = threading.Event()
        self.active_mode: str = "off"

    def start(self) -> None:
        if os.name != "nt" or self._running:
            return
        self._running = True
        self._ready.clear()
        self._thread = threading.Thread(target=self._run_win32, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=1.0)

    def stop(self) -> None:
        self._running = False
        if os.name == "nt" and self._thread_id:
            try:
                import ctypes

                WM_QUIT = 0x0012
                ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def _fire(self, vk: int) -> None:
        cb = self._callbacks.get(vk)
        if cb is not None:
            threading.Thread(target=cb, daemon=True).start()

    def _run_win32(self) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        LRESULT = ctypes.c_ssize_t
        WPARAM = ctypes.c_size_t
        LPARAM = ctypes.c_ssize_t

        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.UnregisterHotKey.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = wintypes.BOOL
        user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, WPARAM, LPARAM]
        user32.PostThreadMessageW.restype = wintypes.BOOL

        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = wintypes.HANDLE
        user32.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, WPARAM, LPARAM]
        user32.CallNextHookEx.restype = LRESULT
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [
                ("vkCode", wintypes.DWORD),
                ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
            ]

        MOD_NOREPEAT = 0x4000
        WM_HOTKEY = 0x0312
        WH_KEYBOARD_LL = 13
        WM_KEYDOWN = 0x0100
        WM_KEYUP = 0x0101
        WM_SYSKEYDOWN = 0x0104
        WM_SYSKEYUP = 0x0105

        self._thread_id = kernel32.GetCurrentThreadId()

        # RegisterHotKey for F7/F8/F9; any key claimed by another app falls back to WH_KEYBOARD_LL
        registered_ids: dict[int, int] = {}
        hook_vks: set[int] = set()
        for idx, vk in enumerate((0x76, 0x77, 0x78), start=1):
            if user32.RegisterHotKey(None, idx, MOD_NOREPEAT, vk):
                registered_ids[idx] = vk
            else:
                hook_vks.add(vk)

        pressed_vks: set[int] = set()
        hook_handle = None
        hook_proc_ref = None

        if hook_vks:
            def _ll_proc(n_code: int, w_param: int, l_param: int) -> int:
                if n_code >= 0 and l_param:
                    kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    vk = int(kb.vkCode)
                    if vk in hook_vks:
                        if w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                            if vk not in pressed_vks:
                                pressed_vks.add(vk)
                                self._fire(vk)
                        elif w_param in (WM_KEYUP, WM_SYSKEYUP):
                            pressed_vks.discard(vk)
                return user32.CallNextHookEx(hook_handle, n_code, w_param, l_param)

            hook_proc_ref = HOOKPROC(_ll_proc)
            hook_handle = user32.SetWindowsHookExW(WH_KEYBOARD_LL, hook_proc_ref, None, 0)

        if registered_ids and hook_handle:
            self.active_mode = "hotkey+hook"
        elif registered_ids:
            self.active_mode = "hotkey"
        elif hook_handle:
            self.active_mode = "hook"
        else:
            self.active_mode = "failed"

        self._ready.set()

        msg = wintypes.MSG()
        try:
            while self._running:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == WM_HOTKEY:
                    vk = registered_ids.get(int(msg.wParam))
                    if vk is not None:
                        self._fire(vk)
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            for hk_id in registered_ids:
                try:
                    user32.UnregisterHotKey(None, hk_id)
                except Exception:
                    pass
            if hook_handle:
                try:
                    user32.UnhookWindowsHookEx(hook_handle)
                except Exception:
                    pass
            self._thread_id = 0
