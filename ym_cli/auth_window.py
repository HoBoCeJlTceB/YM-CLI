"""Automatic Yandex OAuth login window using pywebview (Edge WebView2).

Captures `#access_token=...` immediately on redirect before the web page strips it,
prints the token to stdout, and closes the window automatically.
"""

from __future__ import annotations

import sys
import threading
import time

from .ym_client import OAUTH_URL, extract_token


def run_auth_window() -> int:
    """Open native login window and print extracted access_token to stdout."""
    import webview

    found_token: list[str] = []
    done = threading.Event()

    window = webview.create_window(
        "Вход в Яндекс Музыку — ym-cli",
        OAUTH_URL,
        width=500,
        height=720,
        resizable=True,
    )

    def _watcher() -> None:
        while not done.is_set():
            try:
                url = window.get_current_url() or ""
                if "access_token=" in url:
                    tok = extract_token(url)
                    if tok:
                        found_token.append(tok)
                        done.set()
                        window.destroy()
                        return
                # Also check JS location.href / hash in case redirect happened fast
                if "music.yandex." in url and not found_token:
                    try:
                        href = window.evaluate_js("window.location.href") or ""
                        if "access_token=" in str(href):
                            tok = extract_token(str(href))
                            if tok:
                                found_token.append(tok)
                                done.set()
                                window.destroy()
                                return
                    except Exception:
                        pass
            except Exception:
                pass
            time.sleep(0.05)

    def _on_closed() -> None:
        done.set()

    window.events.closed += _on_closed
    threading.Thread(target=_watcher, daemon=True).start()
    webview.start()

    if found_token:
        print(found_token[0], flush=True)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(run_auth_window())
