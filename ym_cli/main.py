"""CLI entry point for ym-cli."""

from __future__ import annotations

import argparse
import os
import sys

from .tui import MusicTUI
from .ym_client import save_token


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="ym",
        description="Консольный плеер для Яндекс Музыки, локальных FLAC/WAV/MP3 и радио без рекламы.",
    )
    parser.add_argument(
        "target",
        nargs="*",
        help="Путь к папке с музыкой ИЛИ поисковый запрос в Яндекс Музыке.",
    )
    parser.add_argument(
        "--token",
        "-t",
        help="OAuth-токен Яндекс Музыки (сохраняется в ~/.ym_cli/config.json).",
    )
    parser.add_argument(
        "--auth-helper",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args()

    if args.auth_helper:
        from .auth_window import run_auth_window

        sys.exit(run_auth_window())

    if args.token:
        save_token(args.token)

    start_dir = os.getcwd()
    initial_query = None

    if args.target:
        joined = " ".join(args.target)
        if len(args.target) == 1 and os.path.isdir(joined):
            start_dir = os.path.abspath(joined)
        else:
            initial_query = joined

    app = MusicTUI(
        start_dir=start_dir,
        initial_token=args.token,
        initial_query=initial_query,
    )
    try:
        app.run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
