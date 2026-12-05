"""Flicker-free 30-FPS ANSI TUI for ym-cli."""

from __future__ import annotations

import math
import os
import random
import re
import subprocess
import sys
import threading
import time
import webbrowser
from typing import Optional

from wcwidth import wcwidth

from .audio import AudioEngine
from .cover import load_cover_image, make_fallback_cover, render_cover
from .hotkeys import GlobalHotkeyController
from .local import scan_local_folder
from .models import ArtistInfo, LyricLine, TrackItem
from .tray import TrayController, set_console_icon
from .ym_client import OAUTH_URL, YandexMusicService, extract_token, save_token


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# Equalizer block characters (8 levels)
_EQ_BLOCKS = " ▁▂▃▄▅▆▇█"


def _char_width(ch: str) -> int:
    w = wcwidth(ch)
    return w if w >= 0 else 0


def _visible_len(s: str) -> int:
    plain = _ANSI_RE.sub("", s)
    return sum(_char_width(ch) for ch in plain)


def _trunc(s: str, width: int) -> str:
    if width <= 0:
        return ""
    total = 0
    out: list[str] = []
    for ch in s:
        cw = _char_width(ch)
        if total + cw > width:
            if width >= 1 and out:
                # Replace last char(s) with ellipsis if room
                while out and total + 1 > width:
                    rem = out.pop()
                    total -= _char_width(rem)
                if total + 1 <= width:
                    out.append("…")
            break
        out.append(ch)
        total += cw
    return "".join(out)


def _pad_ansi(s: str, width: int) -> str:
    """Fit an ANSI-colored string to exact terminal column width `width`."""
    if width <= 0:
        return ""
    out: list[str] = []
    col = 0
    i = 0
    n = len(s)
    has_ansi = False
    truncated = False

    while i < n:
        if s[i] == "\x1b":
            m = _ANSI_RE.match(s, i)
            if m:
                out.append(m.group(0))
                has_ansi = True
                i = m.end()
                continue
        ch = s[i]
        cw = _char_width(ch)
        if col + cw > width:
            truncated = True
            break
        out.append(ch)
        col += cw
        i += 1

    if truncated and has_ansi:
        out.append("\x1b[0m")
    if col < width:
        out.append(" " * (width - col))
    return "".join(out)


def _fmt_time(sec: float) -> str:
    sec = max(0, int(sec))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _enable_windows_vt() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except Exception:
        pass


class _KeyReader:
    """Non-blocking cross-platform key reader with Unicode support."""

    def __init__(self) -> None:
        self._is_win = os.name == "nt"
        self._old_settings = None
        if not self._is_win:
            import termios
            import tty

            self._fd = sys.stdin.fileno()
            self._old_settings = termios.tcgetattr(self._fd)
            tty.setcbreak(self._fd)

    def read_key(self) -> Optional[str]:
        if self._is_win:
            import msvcrt

            if not msvcrt.kbhit():
                return None
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                ch2 = msvcrt.getwch()
                return {
                    "H": "UP",
                    "P": "DOWN",
                    "K": "LEFT",
                    "M": "RIGHT",
                    "A": "F7",
                    "B": "F8",
                    "C": "F9",
                }.get(ch2, "")
            if ch == "\r":
                return "ENTER"
            if ch == "\t":
                return "TAB"
            if ch == "\x1b":
                return "ESC"
            if ch in ("\x08", "\x7f"):
                return "BACKSPACE"
            if ch == "\x03":
                return "CTRL_C"
            return ch
        else:
            import select

            rlist, _, _ = select.select([sys.stdin], [], [], 0)
            if not rlist:
                return None
            ch = sys.stdin.read(1)
            if ch == "\x1b":
                r2, _, _ = select.select([sys.stdin], [], [], 0.01)
                if r2:
                    seq = sys.stdin.read(2)
                    return {"[A": "UP", "[B": "DOWN", "[D": "LEFT", "[C": "RIGHT"}.get(seq, "ESC")
                return "ESC"
            if ch in ("\n", "\r"):
                return "ENTER"
            if ch == "\t":
                return "TAB"
            if ch in ("\x7f", "\x08"):
                return "BACKSPACE"
            if ch == "\x03":
                return "CTRL_C"
            return ch

    def close(self) -> None:
        if not self._is_win and self._old_settings is not None:
            import termios

            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old_settings)


class MusicTUI:
    """Main console application."""

    def __init__(self, start_dir: str, initial_token: Optional[str] = None, initial_query: Optional[str] = None) -> None:
        self.start_dir = start_dir
        self.audio = AudioEngine(on_track_end=self._handle_track_end)
        self.ym = YandexMusicService(token=initial_token)

        # Modes: "local" (1), "ym" (2)
        self.local_tracks: list[TrackItem] = scan_local_folder(start_dir)
        self.ym_tracks: list[TrackItem] = []
        self.ym_subtab: str = "chart"  # chart | wave | likes | playlists | search
        self.current_artist_info: Optional[ArtistInfo] = None
        self.artist_tracks_open: bool = False
        self.artist_track_cursor: int = 0
        self._nav_history: list[tuple] = []
        self.popular_albums: list[tuple[str, str, Optional[int], str]] = []
        self.album_cursor: int = 0
        self._focus_area: str = "tracks"  # "tracks" | "albums"
        self.playlists_cache: list[tuple[str, list[TrackItem]]] = []
        self.playlist_idx: int = 0

        # If user ran `ym` inside a folder with audio files and no query, start in local mode; else Yandex Music
        if initial_query:
            self.mode = "ym"
        elif self.local_tracks:
            self.mode = "local"
        else:
            self.mode = "ym"

        self.cursor: int = 0
        self.scroll: int = 0
        self.playing_index: int = -1
        self.current_track: Optional[TrackItem] = None
        self.shuffle: bool = False
        self._shuffle_bag: list[int] = []
        self._queued_next_idx: Optional[int] = None
        self._play_history: list[int] = []

        # Visuals
        self.zen_mode: bool = False
        self.cover_mode: str = "hd"  # "hd" | "ascii"
        self.spin_3d: bool = False
        self.angle: float = 0.0
        self.cover_img = make_fallback_cover("ym-cli")
        self.artist_avatar_img = make_fallback_cover("artist")
        self._mini_covers: dict[str, object] = {}
        self.lyrics: list[LyricLine] = []
        self.status_msg: str = "Готов к работе"
        self.loading: bool = False

        # Input overlay ("search" | "token" | None)
        self.input_mode: Optional[str] = None
        self.input_buffer: str = ""

        self._lock = threading.RLock()
        self._running = True
        self._play_seq = 0
        self._subtab_seq = 0
        self._artist_seq = 0
        self._wave_fetching = False
        self._tray = TrayController(
            on_toggle_pause=self.audio.toggle_pause,
            on_next=self._next_track,
            on_prev=self._prev_track,
            on_quit=self._tray_quit,
        )
        self._hotkeys = GlobalHotkeyController(
            on_prev=self._prev_track,
            on_toggle_pause=self.audio.toggle_pause,
            on_next=self._next_track,
        )

        # Load initial YM data in background
        threading.Thread(target=self._init_ym_data, args=(initial_query,), daemon=True).start()

    def _next_track(self) -> None:
        with self._lock:
            tracks = self._active_list()
            if not tracks:
                return
            if self._is_wave_active() and self.current_track:
                played = self.audio.position
                prev_tr = self.current_track
                threading.Thread(
                    target=self.ym.send_wave_feedback,
                    args=("skip", prev_tr, played),
                    daemon=True,
                ).start()
            nxt = self._consume_next_index(tracks, self.playing_index)
            self.cursor = nxt
        self._play_track_at(nxt, tracks, crossfade_sec=0.45)

    def _prev_track(self) -> None:
        with self._lock:
            tracks = self._active_list()
            if not tracks:
                return
            if self.shuffle and self._play_history:
                prv = self._play_history.pop()
                if not (0 <= prv < len(tracks)):
                    prv = (self.playing_index - 1) % len(tracks)
            else:
                prv = (self.playing_index - 1) % len(tracks)
            self.cursor = prv
        self._play_track_at(prv, tracks, crossfade_sec=0.45, record_history=False)

    def _tray_quit(self) -> None:
        self._running = False

    def _init_ym_data(self, initial_query: Optional[str]) -> None:
        self.status_msg = "Загрузка Яндекс Музыки..."
        if initial_query:
            self.ym_subtab = "search"
            tracks = self.ym.search_tracks(initial_query)
            with self._lock:
                self.ym_tracks = tracks
                self.cursor = 0
                self.scroll = 0
            self.status_msg = f"Поиск: {initial_query} ({len(tracks)})"
            if tracks:
                self._play_track_at(0, tracks)
        else:
            tracks = self.ym.get_chart()
            with self._lock:
                self.ym_tracks = tracks
            if self.ym.last_error:
                self.status_msg = f"ЯМ: {self.ym.last_error[:40]}"
            else:
                self.status_msg = f"Чарт загружен ({len(tracks)} треков)"

            # Auto-play first local track if started in a music folder
            if self.mode == "local" and self.local_tracks:
                self._play_track_at(0, self.local_tracks)

        albums = self.ym.get_popular_albums(limit=12)
        if albums:
            with self._lock:
                self.popular_albums = albums

    def _active_list(self) -> list[TrackItem]:
        if self.mode == "local":
            return self.local_tracks
        return self.ym_tracks

    def _is_wave_active(self) -> bool:
        return self.mode == "ym" and self.ym_subtab == "wave" and self.ym.is_authenticated

    def _ensure_wave_buffer(self) -> None:
        """Keep at least 20 upcoming tracks queued below the currently playing track in My Wave."""
        with self._lock:
            if not self._is_wave_active() or self._wave_fetching:
                return
            remaining = len(self.ym_tracks) - 1 - max(0, self.playing_index)
            if remaining >= 20:
                return
            self._wave_fetching = True

        def _worker():
            try:
                for _ in range(4):
                    with self._lock:
                        if not self._is_wave_active():
                            return
                        remaining = len(self.ym_tracks) - 1 - max(0, self.playing_index)
                        if remaining >= 20:
                            return
                        seen_ids = {t.track_id for t in self.ym_tracks if t.track_id}
                        last_id = self.ym_tracks[-1].track_id if self.ym_tracks else None

                    new_tracks = self.ym.get_my_wave_next(seen_ids, queue_track_id=last_id)
                    if not new_tracks:
                        return

                    with self._lock:
                        if not self._is_wave_active():
                            return
                        cur_seen = {t.track_id for t in self.ym_tracks if t.track_id}
                        added = [t for t in new_tracks if t.track_id and t.track_id not in cur_seen]
                        if not added:
                            return
                        self.ym_tracks.extend(added)
                        if self.status_msg.startswith("Моя волна ("):
                            self.status_msg = f"Моя волна ({len(self.ym_tracks)} треков, ∞ поток)"
            finally:
                with self._lock:
                    self._wave_fetching = False

        threading.Thread(target=_worker, daemon=True).start()

    def _reset_shuffle_state(self) -> None:
        self._shuffle_bag.clear()
        self._queued_next_idx = None
        self._play_history.clear()

    def _draw_shuffle_idx(self, tracks: list[TrackItem], current_idx: int) -> int:
        n = len(tracks)
        if n <= 1:
            return 0
        # Filter out invalid or current index from bag
        self._shuffle_bag = [i for i in self._shuffle_bag if 0 <= i < n and i != current_idx]
        if not self._shuffle_bag:
            self._shuffle_bag = [i for i in range(n) if i != current_idx]
            random.shuffle(self._shuffle_bag)
        return self._shuffle_bag.pop()

    def _peek_next_index(self, tracks: list[TrackItem], current_idx: int) -> Optional[int]:
        if not tracks:
            return None
        if self._is_wave_active():
            return current_idx + 1 if current_idx + 1 < len(tracks) else 0
        if self.shuffle and len(tracks) > 1:
            if (
                self._queued_next_idx is None
                or not (0 <= self._queued_next_idx < len(tracks))
                or self._queued_next_idx == current_idx
            ):
                self._queued_next_idx = self._draw_shuffle_idx(tracks, current_idx)
            return self._queued_next_idx
        return (current_idx + 1) % len(tracks)

    def _consume_next_index(self, tracks: list[TrackItem], current_idx: int) -> int:
        if self._is_wave_active():
            return current_idx + 1 if current_idx + 1 < len(tracks) else 0
        if self.shuffle and len(tracks) > 1:
            nxt = self._peek_next_index(tracks, current_idx)
            self._queued_next_idx = None
            return nxt if nxt is not None else 0
        return (current_idx + 1) % len(tracks)

    def _prefetch_upcoming(self, seq: int, tracks: list[TrackItem], current_idx: int) -> None:
        """Prefetch the next 1-2 upcoming tracks in the background for instant transitions."""
        def _worker():
            with self._lock:
                if seq != self._play_seq or not tracks:
                    return
                nxt = self._peek_next_index(tracks, current_idx)
                candidates: list[TrackItem] = []
                if nxt is not None and 0 <= nxt < len(tracks):
                    candidates.append(tracks[nxt])
                if not self.shuffle and len(tracks) > 2:
                    nxt2 = (nxt + 1) % len(tracks) if nxt is not None else None
                    if nxt2 is not None and nxt2 != current_idx:
                        candidates.append(tracks[nxt2])

            for item in candidates:
                with self._lock:
                    if seq != self._play_seq:
                        return
                self.ym.prefetch_track(item)

        threading.Thread(target=_worker, daemon=True).start()

    def _handle_track_end(self) -> None:
        with self._lock:
            tracks = self._active_list()
            if not tracks:
                return
            old_idx = self.playing_index
            prev_track = self.current_track
            is_wave = self._is_wave_active()
            nxt = self._consume_next_index(tracks, old_idx)
            if self.cursor == old_idx or is_wave:
                self.cursor = nxt
        if is_wave and prev_track:
            played = prev_track.duration_sec or self.audio.position
            threading.Thread(
                target=self.ym.send_wave_feedback,
                args=("finish", prev_track, played),
                daemon=True,
            ).start()
        self._play_track_at(nxt, tracks, crossfade_sec=None)

    def _play_track_at(
        self,
        idx: int,
        tracks: list[TrackItem],
        crossfade_sec: Optional[float] = 0.45,
        record_history: bool = True,
    ) -> None:
        if not (0 <= idx < len(tracks)):
            return
        track = tracks[idx]
        with self._lock:
            if record_history and 0 <= self.playing_index < len(tracks) and self.playing_index != idx:
                self._play_history.append(self.playing_index)
                if len(self._play_history) > 50:
                    self._play_history.pop(0)
            self._queued_next_idx = None
            self._play_seq += 1
            seq = self._play_seq
            self.playing_index = idx
            self.current_track = track
            self.lyrics = []
            cached = self.ym.is_audio_cached(track)
            self.loading = not cached
            self.status_msg = (
                f"Переключение: {track.artist} — {track.title}"
                if cached
                else f"Загрузка: {track.artist} — {track.title}"
            )
            self.cover_img = make_fallback_cover(f"{track.artist}-{track.title}")
            is_wave = self._is_wave_active()
            tracks_snapshot = list(tracks)

        if is_wave:
            threading.Thread(
                target=self.ym.send_wave_feedback,
                args=("start", track),
                daemon=True,
            ).start()
            self._ensure_wave_buffer()

        threading.Thread(
            target=self._load_and_play_worker,
            args=(seq, track, crossfade_sec, tracks_snapshot, idx),
            daemon=True,
        ).start()

    def _load_and_play_worker(
        self,
        seq: int,
        track: TrackItem,
        crossfade_sec: Optional[float],
        tracks_snapshot: list[TrackItem],
        idx: int,
    ) -> None:
        try:
            # Fetch cover & lyrics in parallel with audio
            if track.source == "ym":
                def _fetch_meta():
                    c_bytes = self.ym.fetch_cover_bytes(track)
                    lyr = self.ym.fetch_lyrics(track)
                    with self._lock:
                        if seq == self._play_seq:
                            if c_bytes:
                                self.cover_img = load_cover_image(c_bytes, track.title)
                            self.lyrics = lyr

                threading.Thread(target=_fetch_meta, daemon=True).start()
                if not self.artist_tracks_open:
                    self._load_artist_for_track_async(track)
                audio_bytes, q_label = self.ym.download_track_audio(track)
                with self._lock:
                    if seq != self._play_seq:
                        return
                    track.quality_label = q_label
                self.audio.play_bytes(audio_bytes, suffix=".mp3", crossfade=crossfade_sec)
            elif track.source == "local" and track.file_path:
                threading.Thread(
                    target=lambda: self._fetch_local_lyrics(seq, track),
                    daemon=True,
                ).start()
                if not self.artist_tracks_open:
                    self._load_artist_for_track_async(track)
                self.audio.play_file(track.file_path, crossfade=crossfade_sec)

            with self._lock:
                if seq == self._play_seq:
                    self.loading = False
                    self.status_msg = f"Играет: {track.artist} — {track.title}"
                    self._tray.update_title(f"ym-cli: {track.artist} — {track.title}")

            # Preload next track(s) while this one plays
            self._prefetch_upcoming(seq, tracks_snapshot, idx)
        except Exception as exc:
            with self._lock:
                if seq == self._play_seq:
                    self.loading = False
                    self.status_msg = f"Ошибка: {str(exc)[:45]}"

    def _fetch_local_lyrics(self, seq: int, track: TrackItem) -> None:
        lyr = self.ym.fetch_lyrics(track)
        with self._lock:
            if seq == self._play_seq:
                self.lyrics = lyr

    def _auto_oauth_worker(self) -> None:
        """Spawn native WebView2 login window and capture token automatically."""
        try:
            if getattr(sys, "frozen", False):
                cmd = [sys.executable, "--auth-helper"]
            else:
                cmd = [sys.executable, "-m", "ym_cli", "--auth-helper"]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=300,
            )
            tok = extract_token(proc.stdout or "")
            if proc.returncode == 0 and tok:
                self.status_msg = "Токен получен! Подключаюсь..."
                ok = self.ym.connect(tok)
                if ok and self.ym.is_authenticated:
                    save_token(tok)
                    self.status_msg = f"Вход выполнен: @{self.ym.username} (полные треки!)"
                    if self.mode == "ym":
                        self._switch_ym_subtab(self.ym_subtab if self.ym_subtab != "search" else "chart")
                    return
                self.status_msg = f"Ошибка входа: {self.ym.last_error[:35]}"
            else:
                self.input_mode = "token"
                self.input_buffer = ""
                self.status_msg = "Вставь ссылку/токен вручную (или [T] через браузер)"
        except Exception:
            # Fallback to manual token input if WebView2 unavailable
            self.input_mode = "token"
            self.input_buffer = ""
            self.status_msg = "Вставь токен вручную (открыл браузер)"
            webbrowser.open(OAUTH_URL)

    def _switch_ym_subtab(self, subtab: str) -> None:
        with self._lock:
            self._subtab_seq += 1
            tab_seq = self._subtab_seq
            self.ym_subtab = subtab
            self.cursor = 0
            self.scroll = 0
            self.status_msg = "Загрузка..."

        def _worker():
            try:
                tracks: list[TrackItem] = []
                if subtab == "chart":
                    tracks = self.ym.get_chart()
                    msg = f"Чарт Яндекс Музыки ({len(tracks)})"
                elif subtab == "wave":
                    if not self.ym.is_authenticated:
                        with self._lock:
                            if tab_seq == self._subtab_seq:
                                self.status_msg = "Для Моей волны нужен токен! Нажмите [A]"
                        return
                    tracks = self.ym.get_my_wave(target_count=5)
                    if not tracks and self.ym.last_error:
                        msg = f"Ошибка Моей волны: {self.ym.last_error[:40]}"
                    else:
                        msg = f"Моя волна ({len(tracks)} треков, ∞ поток)"
                elif subtab == "likes":
                    if not self.ym.is_authenticated:
                        with self._lock:
                            if tab_seq == self._subtab_seq:
                                self.status_msg = "Для 'Мне нравится' нужен токен! Нажмите [A]"
                        return
                    tracks = self.ym.get_liked_tracks()
                    msg = f"Мне нравится ({len(tracks)} треков)"
                elif subtab == "playlists":
                    if not self.ym.is_authenticated:
                        with self._lock:
                            if tab_seq == self._subtab_seq:
                                self.status_msg = "Для плейлистов нужен токен! Нажмите [A]"
                        return
                    pls = self.ym.get_user_playlists_tracks()
                    self.playlists_cache = pls
                    if pls:
                        self.playlist_idx = self.playlist_idx % len(pls)
                        pl_name, tracks = pls[self.playlist_idx]
                        msg = f"Плейлист: {pl_name} ({len(tracks)}) — [P] след."
                    else:
                        msg = "Плейлисты не найдены"
                else:
                    return

                with self._lock:
                    if tab_seq != self._subtab_seq or self.ym_subtab != subtab:
                        return
                    self.ym_tracks = tracks
                    self.cursor = 0
                    self.scroll = 0
                    self.playing_index = -1
                    self._reset_shuffle_state()
                    self.status_msg = msg
                    seq = self._play_seq

                if tracks:
                    self._prefetch_upcoming(seq, list(tracks), -1)
                    if subtab == "wave":
                        self._ensure_wave_buffer()
                    if self.current_track is None and self.current_artist_info is None:
                        self._load_artist_for_track_async(tracks[0])
            except Exception as exc:
                with self._lock:
                    if tab_seq == self._subtab_seq:
                        self.status_msg = f"Ошибка загрузки: {str(exc)[:40]}"

        threading.Thread(target=_worker, daemon=True).start()

    def _load_artist_for_track_async(self, track: TrackItem) -> None:
        if not track:
            return
        with self._lock:
            self._artist_seq += 1
            aseq = self._artist_seq

        def _worker():
            artists = self.ym.extract_track_artists(track)
            aid = artists[0][0] if artists else None
            if not aid:
                aid = self.ym.find_artist_id_by_name(track.artist)
            if not aid:
                return
            info = self.ym.get_artist_page(aid)
            if not info:
                return
            with self._lock:
                if aseq != self._artist_seq:
                    return
                if self.artist_tracks_open and self.current_artist_info is not None:
                    return
                if self.current_artist_info and self.current_artist_info.artist_id == info.artist_id:
                    return
                self.current_artist_info = info
                self.artist_avatar_img = make_fallback_cover(info.name)
            self._load_artist_avatar_async(info, aseq)

        threading.Thread(target=_worker, daemon=True).start()

    def _load_artist_avatar_async(self, info: ArtistInfo, artist_seq: int) -> None:
        def _fetch():
            if info.cover_url:
                c_bytes = self.ym.fetch_url_bytes(info.cover_url, cache_key=f"artist:{info.artist_id}")
                if c_bytes:
                    img = load_cover_image(c_bytes, info.name)
                    with self._lock:
                        if artist_seq == self._artist_seq and self.current_artist_info and self.current_artist_info.artist_id == info.artist_id:
                            self.artist_avatar_img = img

            mini_targets: list[tuple[str, Optional[str], str]] = []
            for al_id, al_title, _, _, al_cov in info.albums[:4]:
                mini_targets.append((f"al:{al_id}", al_cov, al_title))
            for sim_id, sim_name, sim_cov, _ in info.similar_artists[:4]:
                mini_targets.append((f"sim:{sim_id}", sim_cov, sim_name))

            for m_key, m_url, m_seed in mini_targets:
                with self._lock:
                    if artist_seq != self._artist_seq:
                        return
                    already = m_key in self._mini_covers
                if already or not m_url:
                    continue
                m_bytes = self.ym.fetch_url_bytes(m_url, cache_key=m_key)
                if m_bytes:
                    m_img = load_cover_image(m_bytes, m_seed)
                    with self._lock:
                        self._mini_covers[m_key] = m_img

            for tr in info.tracks[:15]:
                with self._lock:
                    if artist_seq != self._artist_seq:
                        return
                    t_key = f"tr:{tr.track_id}"
                    already = t_key in self._mini_covers
                if already or not tr.track_id:
                    continue
                t_bytes = self.ym.fetch_cover_bytes(tr)
                if t_bytes:
                    t_img = load_cover_image(t_bytes, tr.title)
                    with self._lock:
                        self._mini_covers[t_key] = t_img

        threading.Thread(target=_fetch, daemon=True).start()

    def _is_artist_split_active(self) -> bool:
        return not self.zen_mode

    def _active_albums(self) -> list[tuple[str, str, Optional[int], str, Optional[str]]]:
        if (
            self._is_artist_split_active()
            and self.mode == "ym"
            and self.ym_subtab in ("artist", "search")
            and self.current_artist_info
            and self.current_artist_info.albums
        ):
            return self.current_artist_info.albums
        return self.popular_albums

    def _open_album(self, album_id: str, album_title: str) -> None:
        with self._lock:
            self._nav_history.append((
                self.mode,
                self.ym_subtab,
                list(self.ym_tracks),
                self.cursor,
                self.scroll,
                self.playing_index,
                self.status_msg,
                self.current_artist_info,
            ))
            if len(self._nav_history) > 10:
                self._nav_history.pop(0)

            self._subtab_seq += 1
            tab_seq = self._subtab_seq
            self.mode = "ym"
            self._focus_area = "tracks"
            self.cursor = 0
            self.scroll = 0
            self.status_msg = f"Загрузка альбома: {album_title}..."

        def _worker():
            try:
                title, tracks = self.ym.get_album_tracks(album_id)
                with self._lock:
                    if tab_seq != self._subtab_seq:
                        return
                    self.ym_tracks = tracks
                    self.cursor = 0
                    self.scroll = 0
                    self.playing_index = -1
                    self._reset_shuffle_state()
                    self.status_msg = f"Альбом: {title} ({len(tracks)} треков) — [Esc] назад"
                    seq = self._play_seq
                if tracks:
                    self._prefetch_upcoming(seq, list(tracks), -1)
            except Exception as exc:
                with self._lock:
                    if tab_seq == self._subtab_seq:
                        self.status_msg = f"Ошибка альбома: {str(exc)[:40]}"

        threading.Thread(target=_worker, daemon=True).start()

    def _open_artist_page(self) -> None:
        with self._lock:
            tracks = self._active_list()
            target: Optional[TrackItem] = None
            if tracks and 0 <= self.cursor < len(tracks):
                target = tracks[self.cursor]
            elif self.current_track:
                target = self.current_track

            if not target:
                if self.current_artist_info and self.current_artist_info.tracks:
                    self.artist_tracks_open = not self.artist_tracks_open
                    self._focus_area = "albums" if self.artist_tracks_open else "tracks"
                    return
                self.status_msg = "Нет трека для перехода к автору"
                return

            artists = self.ym.extract_track_artists(target)
            chosen_id: Optional[str] = None
            chosen_name: str = target.artist
            if artists:
                chosen_id, chosen_name = artists[0]
                if (
                    len(artists) > 1
                    and self.artist_tracks_open
                    and self.current_artist_info is not None
                ):
                    cur_aid = self.current_artist_info.artist_id
                    for idx_a, (aid, _) in enumerate(artists):
                        if aid == cur_aid:
                            chosen_id, chosen_name = artists[(idx_a + 1) % len(artists)]
                            break

            if (
                self.current_artist_info is not None
                and chosen_id
                and self.current_artist_info.artist_id == chosen_id
                and self.current_artist_info.tracks
            ):
                self.artist_tracks_open = True
                self.artist_track_cursor = 0
                self._focus_area = "albums"
                self.status_msg = f"Автор: {self.current_artist_info.name} ({len(self.current_artist_info.tracks)} треков)"
                self._artist_seq += 1
                aseq = self._artist_seq
                info_cur = self.current_artist_info
                threading.Thread(target=lambda: self._load_artist_avatar_async(info_cur, aseq), daemon=True).start()
                return

            self._artist_seq += 1
            aseq = self._artist_seq
            self.artist_tracks_open = True
            self.artist_track_cursor = 0
            self._focus_area = "albums"
            self.artist_avatar_img = make_fallback_cover(chosen_name)
            self.status_msg = f"Загрузка автора: {chosen_name}..."

        def _worker():
            try:
                aid = chosen_id
                if not aid:
                    aid = self.ym.find_artist_id_by_name(chosen_name)
                info = self.ym.get_artist_page(aid) if aid else None
                with self._lock:
                    if aseq != self._artist_seq:
                        return
                    if not info:
                        err = self.ym.last_error
                        self.status_msg = f"Автор не найден: {err[:35]}" if err else "Страница автора недоступна"
                        return
                    self.current_artist_info = info
                    self.artist_avatar_img = make_fallback_cover(info.name)
                    self.artist_track_cursor = 0
                    self.status_msg = f"Автор: {info.name} ({len(info.tracks)} треков)"

                self._load_artist_avatar_async(info, aseq)
            except Exception as exc:
                with self._lock:
                    if aseq == self._artist_seq:
                        self.status_msg = f"Ошибка автора: {str(exc)[:40]}"

        threading.Thread(target=_worker, daemon=True).start()

    def _navigate_back(self) -> None:
        with self._lock:
            if not self._nav_history:
                return
            (
                prev_mode,
                prev_subtab,
                prev_tracks,
                prev_cursor,
                prev_scroll,
                prev_playing,
                prev_status,
                prev_artist_info,
            ) = self._nav_history.pop()
            self._subtab_seq += 1
            self.mode = prev_mode
            self.ym_subtab = prev_subtab
            self.ym_tracks = prev_tracks
            self.cursor = min(prev_cursor, max(0, len(prev_tracks) - 1)) if prev_tracks else 0
            self.scroll = prev_scroll
            self.playing_index = prev_playing
            self.current_artist_info = prev_artist_info
            self._reset_shuffle_state()
            self.status_msg = prev_status

    def _handle_key(self, key: str) -> None:
        if key == "CTRL_C":
            self._running = False
            return

        # Handle text input overlay (Search or Token)
        if self.input_mode is not None:
            if key == "ESC":
                self.input_mode = None
                self.input_buffer = ""
                return
            if key == "BACKSPACE":
                self.input_buffer = self.input_buffer[:-1]
                return
            if key == "ENTER":
                val = self.input_buffer.strip()
                mode = self.input_mode
                self.input_mode = None
                self.input_buffer = ""
                if mode == "search" and val:
                    with self._lock:
                        self._subtab_seq += 1
                        tab_seq = self._subtab_seq
                        self.mode = "ym"
                        self.ym_subtab = "search"
                        self.current_artist_info = None
                        self.status_msg = f"Ищу: {val}..."

                    def _do_search():
                        res, top_artist_id = self.ym.search_with_artist(val)
                        with self._lock:
                            if tab_seq != self._subtab_seq or self.ym_subtab != "search":
                                return
                            self.ym_tracks = res
                            self.cursor = 0
                            self.scroll = 0
                            self.playing_index = -1
                            self._reset_shuffle_state()
                            self.status_msg = f"Найдено: {len(res)} по запросу '{val}'"
                        if top_artist_id:
                            info = self.ym.get_artist_page(top_artist_id)
                            if info:
                                with self._lock:
                                    if tab_seq != self._subtab_seq or self.ym_subtab != "search":
                                        return
                                    self.current_artist_info = info
                                    self.artist_avatar_img = make_fallback_cover(info.name)
                                    self._artist_seq += 1
                                    aseq = self._artist_seq
                                self._load_artist_avatar_async(info, aseq)

                    threading.Thread(target=_do_search, daemon=True).start()
                elif mode == "token" and val:
                    if val.startswith("http") and "access_token=" not in val:
                        self.status_msg = "В ссылке нет access_token (Яндекс скрыл его при редиректе)"
                        return
                    tok = extract_token(val)
                    self.status_msg = "Проверка токена..."

                    def _do_auth():
                        ok = self.ym.connect(tok)
                        if ok and self.ym.is_authenticated:
                            save_token(tok)
                            self.status_msg = f"Вход выполнен: @{self.ym.username} (полные треки!)"
                            if self.mode == "ym":
                                self._switch_ym_subtab(self.ym_subtab if self.ym_subtab != "search" else "chart")
                        else:
                            err = self.ym.last_error or "проверь токен"
                            self.status_msg = f"Ошибка входа: {err[:35]}"

                    threading.Thread(target=_do_auth, daemon=True).start()
                return
            if key == "\x16" and os.name == "nt":
                try:
                    clip = subprocess.check_output(
                        ["powershell", "-NoProfile", "-Command", "Get-Clipboard"],
                        text=True,
                        timeout=2,
                    ).strip()
                    self.input_buffer += clip
                except Exception:
                    pass
                return
            if len(key) == 1 and key.isprintable():
                self.input_buffer += key
            return

        lk = key.lower()
        tracks = self._active_list()

        if lk in ("q", "й"):
            self._running = False
        elif key == "TAB":
            self.zen_mode = not self.zen_mode
        elif lk in ("g", "п"):
            self.cover_mode = "ascii" if self.cover_mode == "hd" else "hd"
        elif lk in ("v", "м"):
            self.spin_3d = not self.spin_3d
        elif key in (" ", "F8"):
            self.audio.toggle_pause()
        elif key in ("9", "("):
            self.audio.seek(-5.0)
        elif key in ("0", ")"):
            self.audio.seek(5.0)
        elif key == "LEFT":
            if self.mode == "ym":
                tab_order = ["chart", "wave", "likes", "playlists"]
                cur_t = self.ym_subtab if self.ym_subtab in tab_order else "chart"
                nxt_t = tab_order[(tab_order.index(cur_t) - 1) % len(tab_order)]
                self._switch_ym_subtab(nxt_t)
            else:
                self.audio.seek(-5.0)
        elif key == "RIGHT":
            if self.mode == "ym":
                tab_order = ["chart", "wave", "likes", "playlists"]
                cur_t = self.ym_subtab if self.ym_subtab in tab_order else "chart"
                nxt_t = tab_order[(tab_order.index(cur_t) + 1) % len(tab_order)]
                self._switch_ym_subtab(nxt_t)
            else:
                self.audio.seek(5.0)
        elif key in ("+", "=", "]", "ъ"):
            self.audio.change_volume(0.05)
        elif key in ("-", "_", "[", "х"):
            self.audio.change_volume(-0.05)
        elif key == "UP" or lk in ("k", "л"):
            if tracks:
                self.cursor = (self.cursor - 1) % len(tracks)
        elif key == "DOWN" or lk in ("j", "о"):
            if tracks:
                self.cursor = (self.cursor + 1) % len(tracks)
        elif key == "ENTER":
            if tracks:
                self._play_track_at(self.cursor, tracks)
        elif lk in ("n", "т") or key == "F9":
            self._next_track()
        elif lk in ("p", "з") or key == "F7":
            if lk in ("p", "з") and self.mode == "ym" and self.ym_subtab == "playlists" and self.playlists_cache:
                self.playlist_idx = (self.playlist_idx + 1) % len(self.playlists_cache)
                pl_name, pl_tracks = self.playlists_cache[self.playlist_idx]
                self.ym_tracks = pl_tracks
                self.cursor = 0
                self.scroll = 0
                self._reset_shuffle_state()
                self.status_msg = f"Плейлист: {pl_name} ({len(pl_tracks)})"
            else:
                self._prev_track()
        elif lk in ("s", "ы"):
            with self._lock:
                self.shuffle = not self.shuffle
                self._shuffle_bag.clear()
                self._queued_next_idx = None
                seq = self._play_seq
                cur_idx = self.playing_index
            self.status_msg = "Случайный порядок: ВКЛ (перемешка)" if self.shuffle else "Случайный порядок: ВЫКЛ"
            if tracks and 0 <= cur_idx < len(tracks):
                self._prefetch_upcoming(seq, list(tracks), cur_idx)
        elif lk in ("r", "к"):
            if self.mode == "ym" and self.ym_subtab == "wave":
                self._switch_ym_subtab("wave")
        elif key == "1":
            self.mode = "local"
            self.cursor = 0
            self.scroll = 0
            self._reset_shuffle_state()
            self.status_msg = f"Локальная папка: {len(self.local_tracks)} треков"
        elif key == "2":
            self.mode = "ym"
            self.cursor = 0
            self.scroll = 0
            self._reset_shuffle_state()
        elif lk in ("c", "с"):
            self.mode = "ym"
            self._switch_ym_subtab("chart")
        elif lk in ("m", "ь"):
            self.mode = "ym"
            self._switch_ym_subtab("wave")
        elif lk in ("l", "д"):
            self.mode = "ym"
            self._switch_ym_subtab("likes")
        elif lk in ("y", "н"):
            self.mode = "ym"
            self._switch_ym_subtab("playlists")
        elif key in ("ESC", "BACKSPACE"):
            if self.artist_tracks_open:
                self.artist_tracks_open = False
                self._focus_area = "tracks"
            elif self.mode == "ym" and self._nav_history:
                self._navigate_back()
        elif lk in ("f", "а"):
            if self.current_track and self.current_track.source == "ym":
                res = self.ym.toggle_like(self.current_track)
                if res is True:
                    self.status_msg = f"♥ Добавлено в 'Мне нравится': {self.current_track.title}"
                elif res is False:
                    self.status_msg = f"♡ Удалено из 'Мне нравится': {self.current_track.title}"
                else:
                    self.status_msg = "Войдите по токену [A], чтобы ставить лайки"
        elif lk in ("a", "ф"):
            self.status_msg = "Открываю окно входа Яндекс..."
            threading.Thread(target=self._auto_oauth_worker, daemon=True).start()
        elif lk in ("t", "е"):
            self.input_mode = "token"
            self.input_buffer = ""
            self.status_msg = "Открыл браузер — скопируй ссылку после входа и вставь сюда"
            webbrowser.open(OAUTH_URL)
        elif key == "/" or lk == ".":
            self.input_mode = "search"
            self.input_buffer = ""

    def _render_eq_bars(self, width: int, height: int) -> list[str]:
        bars = self.audio.get_fft_bars(num_bars=max(8, width // 2))
        lines: list[str] = []
        for row in range(height, 0, -1):
            thresh_low = (row - 1) / height
            thresh_high = row / height
            parts: list[str] = []
            for val in bars:
                if val >= thresh_high:
                    blk = "█"
                elif val <= thresh_low:
                    blk = " "
                else:
                    frac = (val - thresh_low) / (thresh_high - thresh_low)
                    blk = _EQ_BLOCKS[min(8, max(0, int(frac * 8)))]
                # Color gradient from cyan/green at bottom to magenta/yellow at top
                if row > height * 0.72:
                    color = "\x1b[38;2;255;95;155m"
                elif row > height * 0.4:
                    color = "\x1b[38;2;120;210;255m"
                else:
                    color = "\x1b[38;2;80;255;170m"
                parts.append(f"{color}{blk} ")
            lines.append("".join(parts) + "\x1b[0m")
        return lines

    def _render_frame(self, cols: int, rows: int) -> str:
        cols = max(60, cols)
        rows = max(20, rows)
        out: list[str] = []

        # Header bar (row 1)
        ym_badge = f"\x1b[38;2;255;210;60m@{self.ym.username}\x1b[0m"
        t1 = "\x1b[1;48;2;40;90;160;38;2;255;255;255m [1] Локальные \x1b[0m" if self.mode == "local" else "\x1b[38;2;160;170;185m [1] Локальные \x1b[0m"
        t2 = "\x1b[1;48;2;200;50;70;38;2;255;255;255m [2] Яндекс Музыка \x1b[0m" if self.mode == "ym" else "\x1b[38;2;160;170;185m [2] Яндекс Музыка \x1b[0m"
        shuf_color = "\x1b[1;38;2;255;204;0m" if self.shuffle else "\x1b[38;2;130;140;155m"
        flags = (
            f"\x1b[38;2;120;200;255m[G] {self.cover_mode.upper()}\x1b[0m "
            f"\x1b[38;2;180;150;255m[V] 3D:{'ON' if self.spin_3d else 'OFF'}\x1b[0m "
            f"{shuf_color}[S] SHUF:{'ON' if self.shuffle else 'OFF'}\x1b[0m "
            f"\x1b[38;2;110;255;170m[Tab] Zen\x1b[0m"
        )
        header = f" \x1b[1;38;2;255;204;0mym-cli\x1b[0m | {t1}{t2}| {ym_badge} | {flags}"
        out.append(_pad_ansi(header, cols))
        out.append("\x1b[38;2;60;65;80m" + "─" * cols + "\x1b[0m")

        body_h = rows - 5  # header (2) + footer (3)

        if self.zen_mode:
            out.extend(self._render_zen_body(cols, body_h))
        elif self._is_artist_split_active():
            out.extend(self._render_artist_split_body(cols, body_h))
        else:
            out.extend(self._render_normal_body(cols, body_h))

        # Footer (progress bar + controls)
        out.append("\x1b[38;2;60;65;80m" + "─" * cols + "\x1b[0m")

        pos = self.audio.position
        dur = self.audio.duration or (self.current_track.duration_sec if self.current_track else 0.0)
        vol_pct = int(round(self.audio.volume * 100))
        state_ico = "||" if self.audio.is_paused else ("> " if self.audio.is_playing else "[]")
        if self.loading:
            state_ico = "~ "

        if self.audio.is_live:
            bar_str = "\x1b[38;2;255;90;120m* LIVE STREAM\x1b[0m"
            time_str = _fmt_time(pos)
        else:
            ratio = min(1.0, pos / dur) if dur > 0 else 0.0
            bar_w = max(12, cols - 44)
            filled = int(round(ratio * bar_w))
            bar_str = (
                "\x1b[38;2;255;204;0m" + "━" * filled +
                "\x1b[38;2;255;255;255m●" +
                "\x1b[38;2;70;75;90m" + "─" * max(0, bar_w - filled) + "\x1b[0m"
            )
            time_str = f"{_fmt_time(pos)} / {_fmt_time(dur)}"

        prog_line = f" {state_ico} {bar_str}  \x1b[38;2;200;205;215m{time_str}\x1b[0m  | VOL {vol_pct:3d}%"
        out.append(_pad_ansi(prog_line, cols))

        if self.input_mode == "search":
            hint = f" \x1b[1;38;2;100;220;255mПоиск в Яндекс Музыке:\x1b[0m {self.input_buffer}_  \x1b[38;2;130;135;150m(Enter — искать, Esc — отмена)\x1b[0m"
        elif self.input_mode == "token":
            tail = self.input_buffer[-6:] if self.input_buffer else ""
            stars = "*" * min(12, max(0, len(self.input_buffer) - len(tail)))
            n_ch = len(self.input_buffer)
            hint = f" \x1b[1;38;2;255;204;0mВставь ссылку/токен:\x1b[0m {stars}{tail}_ ({n_ch}) \x1b[38;2;130;135;150m[Enter-войти Esc-отмена]\x1b[0m"
        else:
            nav_hint = "[Esc] Назад " if (self.mode == "ym" and self._nav_history) else ""
            hint = (
                f" \x1b[38;2;140;145;160m[↑↓←→] Навигация [Enter] Играть [Space] Пауза [9/0] Перемотка "
                f"[/] Поиск {nav_hint}[F] ♥ [Q] Выход\x1b[0m | \x1b[38;2;180;220;255m{_trunc(self.status_msg, 28)}\x1b[0m"
            )
        out.append(_pad_ansi(hint, cols))

        # Position every line explicitly so nothing can wrap or scroll the terminal
        positioned = [f"\x1b[{r + 1};1H{_pad_ansi(line, cols)}\x1b[0m" for r, line in enumerate(out[:rows])]
        return "".join(positioned)

    def _render_albums_strip(self, cols: int, albums: list[tuple[str, str, Optional[int], str, Optional[str]]]) -> list[str]:
        focused = self._focus_area == "albums"
        if (
            self._is_artist_split_active()
            and self.mode == "ym"
            and self.ym_subtab in ("artist", "search")
            and self.current_artist_info
            and self.current_artist_info.albums
        ):
            title_lbl = f"Альбомы {self.current_artist_info.name}"
        else:
            title_lbl = "Популярные альбомы и релизы"
        focus_badge = "\x1b[1;38;2;255;204;0m● ФОКУС\x1b[0m" if focused else "\x1b[38;2;120;130;145m[B] или [↓] вниз\x1b[0m"
        head = f" \x1b[1;38;2;120;210;255m{title_lbl}\x1b[0m  {focus_badge}  \x1b[38;2;130;140;155m[←→] Выбор [Enter] Открыть\x1b[0m"

        cur = min(self.album_cursor, max(0, len(albums) - 1))
        # Build carousel centered/scrolled around `cur`
        items_str: list[str] = []
        start_i = max(0, cur - 1)
        used_w = 1
        for i in range(start_i, len(albums)):
            _, al_title, al_year, _, _ = albums[i]
            yr = f" ({al_year})" if al_year else ""
            chip_txt = _trunc(f"{al_title}{yr}", 24)
            chip_vis_w = len(chip_txt) + 5
            if used_w + chip_vis_w > cols - 2 and items_str:
                break
            if i == cur and focused:
                items_str.append(f"\x1b[48;2;255;204;0;38;2;20;22;28m ▸ {chip_txt} \x1b[0m")
            elif i == cur:
                items_str.append(f"\x1b[48;2;45;55;75;38;2;255;255;255m {chip_txt} \x1b[0m")
            else:
                items_str.append(f"\x1b[48;2;30;34;44;38;2;185;195;210m {chip_txt} \x1b[0m")
            used_w += chip_vis_w

        strip_line = " " + " ".join(items_str)
        return [
            "\x1b[38;2;60;65;80m" + "─" * cols + "\x1b[0m",
            _pad_ansi(head, cols),
            _pad_ansi(strip_line, cols),
        ]

    def _render_artist_tracks_strip(self, cols: int, art: ArtistInfo) -> list[str]:
        """Render bottom strip of artist tracks with small cover thumbnails while keeping main playlist above."""
        focused = self._focus_area == "albums"
        tracks = art.tracks
        cur = min(self.artist_track_cursor, max(0, len(tracks) - 1)) if tracks else 0
        focus_badge = "\x1b[1;38;2;255;204;0m● ФОКУС\x1b[0m" if focused else "\x1b[38;2;120;130;145m[B] или [↓] вниз\x1b[0m"
        head = (
            f" \x1b[1;38;2;120;210;255mТреки {art.name}\x1b[0m ({cur + 1}/{len(tracks)})  "
            f"{focus_badge}  \x1b[38;2;130;140;155m[←→] Выбор [Enter] Играть [Esc] Закрыть\x1b[0m"
        )

        slot_w = 20
        max_cards = max(1, (cols - 2) // slot_w)
        start_i = max(0, min(cur - max_cards // 2, max(0, len(tracks) - max_cards)))
        visible = tracks[start_i:start_i + max_cards]

        cov_h = 3
        cov_w = 6
        cov_blocks: list[list[str]] = []
        for tr in visible:
            img = self._mini_covers.get(f"tr:{tr.track_id}")
            if img is None:
                img = make_fallback_cover(tr.title)
            cov_blocks.append(
                render_cover(
                    img,
                    width=cov_w,
                    height=cov_h,
                    mode=self.cover_mode,
                    spin_3d=False,
                    angle=0.0,
                    circular=False,
                )
            )

        out_lines: list[str] = [
            "\x1b[38;2;60;65;80m" + "─" * cols + "\x1b[0m",
            _pad_ansi(head, cols),
        ]
        for r in range(cov_h):
            row_parts: list[str] = []
            for idx_v, blk in enumerate(cov_blocks):
                abs_i = start_i + idx_v
                cell = blk[r] if r < len(blk) else (" " * cov_w)
                marker = "\x1b[1;38;2;255;204;0m▸\x1b[0m" if (abs_i == cur and focused) else " "
                row_parts.append(_pad_ansi(f"{marker}{cell}", slot_w))
            out_lines.append(_pad_ansi(" " + "".join(row_parts), cols))

        cap1_parts: list[str] = []
        cap2_parts: list[str] = []
        for idx_v, tr in enumerate(visible):
            abs_i = start_i + idx_v
            is_sel = abs_i == cur
            is_play = self.current_track is not None and tr == self.current_track
            t1 = _trunc(("▶ " if is_play else "") + tr.title, slot_w - 2)
            dur_s = _fmt_time(tr.duration_sec) if tr.duration_sec > 0 else "LIVE"
            t2 = _trunc(f"{dur_s} · {tr.artist}", slot_w - 2)
            if is_sel and focused:
                cap1_parts.append(_pad_ansi(f"\x1b[1;48;2;255;204;0;38;2;20;22;28m {t1} \x1b[0m", slot_w))
            elif is_sel:
                cap1_parts.append(_pad_ansi(f"\x1b[1;38;2;255;255;255m {t1}\x1b[0m", slot_w))
            elif is_play:
                cap1_parts.append(_pad_ansi(f"\x1b[38;2;110;255;170m {t1}\x1b[0m", slot_w))
            else:
                cap1_parts.append(_pad_ansi(f"\x1b[38;2;220;225;235m {t1}\x1b[0m", slot_w))
            cap2_parts.append(_pad_ansi(f"\x1b[38;2;130;140;160m {t2}\x1b[0m", slot_w))

        out_lines.append(_pad_ansi(" " + "".join(cap1_parts), cols))
        out_lines.append(_pad_ansi(" " + "".join(cap2_parts), cols))
        return out_lines

    def _render_ym_subtabs_line(self, pane_w: int) -> list[str]:
        sub_items = [
            ("chart", "[C] Чарт"),
            ("wave", "[M] Моя волна"),
            ("likes", "[L] Мне нравится"),
            ("playlists", "[Y] Плейлисты"),
            ("search", "[/] Поиск"),
        ]
        parts = [
            f"\x1b[1;38;2;255;204;0m{lbl}\x1b[0m" if self.ym_subtab == k else f"\x1b[38;2;130;140;155m{lbl}\x1b[0m"
            for k, lbl in sub_items
        ]
        sub_str = " ".join(parts)
        return [
            _pad_ansi(" " + sub_str, pane_w),
            "\x1b[38;2;55;60;75m" + "─" * pane_w + "\x1b[0m",
        ]

    def _render_track_list_rows(self, pane_w: int, list_h: int) -> list[str]:
        rows_out: list[str] = []
        tracks = self._active_list()
        if tracks:
            if self.cursor < self.scroll:
                self.scroll = self.cursor
            elif self.cursor >= self.scroll + list_h:
                self.scroll = self.cursor - list_h + 1

            for row_i in range(list_h):
                idx = self.scroll + row_i
                if idx >= len(tracks):
                    rows_out.append(" " * pane_w)
                    continue
                tr = tracks[idx]
                is_cur = idx == self.cursor
                is_play = idx == self.playing_index and tr == self.current_track
                prefix = "▶ " if is_play else f"{idx + 1:2d}."
                dur_s = _fmt_time(tr.duration_sec) if tr.duration_sec > 0 else " LIVE"
                heart = "♥ " if tr.liked else "  "
                name_w = max(10, pane_w - 16)
                label = _trunc(f"{tr.artist} — {tr.title}", name_w)
                if is_cur:
                    line = f"\x1b[48;2;45;55;75;38;2;255;255;255m {prefix} {heart}{label:<{name_w}} {dur_s:>5} \x1b[0m"
                elif is_play:
                    line = f"\x1b[38;2;110;255;170m {prefix} {heart}{label:<{name_w}} {dur_s:>5} \x1b[0m"
                else:
                    line = f"\x1b[38;2;200;205;215m {prefix} \x1b[38;2;255;90;120m{heart}\x1b[38;2;200;205;215m{label:<{name_w}} \x1b[38;2;120;130;145m{dur_s:>5}\x1b[0m"
                rows_out.append(_pad_ansi(line, pane_w))
        else:
            rows_out.append(_pad_ansi(" \x1b[38;2;140;145;160mСписок пуст. Нажмите [/] для поиска или [2] для Яндекс Музыки.\x1b[0m", pane_w))
            while len(rows_out) < list_h:
                rows_out.append(" " * pane_w)
        return rows_out

    def _render_now_playing_pane(self, left_w: int, body_h: int) -> list[str]:
        cover_h = max(8, min(20, body_h - 8))
        cover_w = min(left_w - 2, cover_h * 2)
        cover_lines = render_cover(
            self.cover_img,
            width=cover_w,
            height=cover_h,
            mode=self.cover_mode,
            spin_3d=self.spin_3d,
            angle=self.angle,
            circular=True,
        )

        if self.current_track:
            heart = "\x1b[38;2;255;80;110m♥\x1b[0m " if self.current_track.liked else ""
            t_title = f" {heart}\x1b[1;38;2;255;255;255m{_trunc(self.current_track.title, left_w - 4)}\x1b[0m"
            t_artist = f" \x1b[38;2;170;180;200m{_trunc(self.current_track.artist, left_w - 2)}\x1b[0m"
            t_qual = f" \x1b[38;2;255;204;0m[{self.current_track.quality_label}]\x1b[0m"
        else:
            t_title = " \x1b[38;2;130;135;150mВыберите трек...\x1b[0m"
            t_artist = ""
            t_qual = ""

        eq_h = max(3, body_h - cover_h - 4)
        eq_lines = self._render_eq_bars(left_w - 2, eq_h)

        left_pane: list[str] = []
        pad_x = " " * max(0, (left_w - cover_w) // 2)
        for cl in cover_lines:
            left_pane.append(_pad_ansi(pad_x + cl, left_w))
        left_pane.append(_pad_ansi(t_title, left_w))
        left_pane.append(_pad_ansi(t_artist, left_w))
        left_pane.append(_pad_ansi(t_qual, left_w))
        left_pane.append(" " * left_w)
        for el in eq_lines:
            left_pane.append(_pad_ansi(" " + el, left_w))
        while len(left_pane) < body_h:
            left_pane.append(" " * left_w)
        return left_pane

    def _render_mini_cover_cards(
        self,
        cards: list[tuple[str, str, str, str]],
        right_w: int,
        circular: bool = False,
    ) -> list[str]:
        """Render 2-3 mini cover thumbnails side-by-side with 2-line captions beneath each."""
        if not cards:
            return []
        cols_cnt = 3 if right_w >= 34 else 2
        row_cards = cards[:cols_cnt]
        n = len(row_cards)
        slot_w = max(9, (right_w - 2) // n)
        cov_h = 3
        cov_w = min(slot_w - 2, 6)

        cov_blocks: list[list[str]] = []
        for m_key, m_seed, _, _ in row_cards:
            img = self._mini_covers.get(m_key)
            if img is None:
                img = make_fallback_cover(m_seed)
            cov_blocks.append(
                render_cover(
                    img,
                    width=cov_w,
                    height=cov_h,
                    mode=self.cover_mode,
                    spin_3d=False,
                    angle=0.0,
                    circular=circular,
                )
            )

        out_lines: list[str] = []
        for r in range(cov_h):
            parts = []
            for blk in cov_blocks:
                cell = blk[r] if r < len(blk) else (" " * cov_w)
                parts.append(_pad_ansi(cell, slot_w))
            out_lines.append(_pad_ansi(" " + "".join(parts), right_w))

        cap1_parts = []
        cap2_parts = []
        for _, _, l1, l2 in row_cards:
            t1 = _trunc(l1, max(5, slot_w - 1))
            t2 = _trunc(l2, max(5, slot_w - 1))
            cap1_parts.append(_pad_ansi(f"\x1b[38;2;225;230;240m{t1}\x1b[0m", slot_w))
            cap2_parts.append(_pad_ansi(f"\x1b[38;2;130;140;160m{t2}\x1b[0m", slot_w))
        out_lines.append(_pad_ansi(" " + "".join(cap1_parts), right_w))
        out_lines.append(_pad_ansi(" " + "".join(cap2_parts), right_w))
        return out_lines

    def _render_artist_split_body(self, cols: int, body_h: int) -> list[str]:
        left_w = min(38, max(24, cols // 4))
        right_w = min(38, max(24, cols // 4))
        mid_w = max(24, cols - left_w - right_w - 6)

        # Left pane: always-visible now playing cover + track + equalizer
        left_pane = self._render_now_playing_pane(left_w, body_h)

        # Middle pane: subtabs (or local folder header) + track list
        mid_pane: list[str] = []
        if self.mode == "ym":
            mid_pane.extend(self._render_ym_subtabs_line(mid_w))
        else:
            mid_pane.append(_pad_ansi(f" \x1b[1;38;2;120;210;255mПапка:\x1b[0m {_trunc(self.start_dir, mid_w - 10)}", mid_w))
            mid_pane.append("\x1b[38;2;55;60;75m" + "─" * mid_w + "\x1b[0m")
        mid_pane.extend(self._render_track_list_rows(mid_w, max(1, body_h - len(mid_pane))))

        # Right pane: artist avatar + name + stats + releases + similar artists
        art = self.current_artist_info
        right_pane: list[str] = []
        cov_h = max(6, min(14, body_h - 10))
        cov_w = min(right_w - 4, cov_h * 2)
        cov_lines = render_cover(
            self.artist_avatar_img,
            width=cov_w,
            height=cov_h,
            mode=self.cover_mode,
            spin_3d=False,
            angle=0.0,
            circular=True,
        )
        pad_x = " " * max(0, (right_w - cov_w) // 2)
        for cl in cov_lines:
            right_pane.append(_pad_ansi(pad_x + cl, right_w))

        if art:
            right_pane.append(_pad_ansi(f" \x1b[1;38;2;255;204;0m{_trunc(art.name, max(8, right_w - 2))}\x1b[0m", right_w))
        else:
            fallback_name = self.current_track.artist if self.current_track else "Исполнитель"
            right_pane.append(_pad_ansi(f" \x1b[1;38;2;255;204;0m{_trunc(fallback_name, max(8, right_w - 2))}\x1b[0m", right_w))
            hint_msg = "Загрузка данных..." if self.current_track else "Выберите трек"
            right_pane.append(_pad_ansi(f" \x1b[38;2;130;140;160m{hint_msg}\x1b[0m", right_w))

        if art:
            listeners_str = ""
            if art.monthly_listeners:
                if art.monthly_listeners >= 1_000_000:
                    listeners_str = f"{art.monthly_listeners / 1_000_000:.1f}M слуш./мес"
                elif art.monthly_listeners >= 1_000:
                    listeners_str = f"{art.monthly_listeners // 1_000}K слуш./мес"
                else:
                    listeners_str = f"{art.monthly_listeners} слуш./мес"

            counts_parts: list[str] = []
            if art.tracks_count:
                counts_parts.append(f"{art.tracks_count} треков")
            if art.albums_count:
                counts_parts.append(f"{art.albums_count} релизов")
            counts_str = " · ".join(counts_parts)

            combined_meta = " · ".join(p for p in (listeners_str, counts_str) if p)
            if combined_meta:
                if len(combined_meta) + 2 <= right_w:
                    right_pane.append(_pad_ansi(f" \x1b[38;2;170;180;200m{combined_meta}\x1b[0m", right_w))
                else:
                    if listeners_str:
                        right_pane.append(_pad_ansi(f" \x1b[38;2;170;180;200m{listeners_str}\x1b[0m", right_w))
                    if counts_str:
                        right_pane.append(_pad_ansi(f" \x1b[38;2;150;160;180m{_trunc(counts_str, max(8, right_w - 2))}\x1b[0m", right_w))

            if art.genres:
                g_str = ", ".join(art.genres[:3])
                right_pane.append(_pad_ansi(f" \x1b[38;2;130;140;160m{_trunc('Жанры: ' + g_str, max(8, right_w - 2))}\x1b[0m", right_w))

            reserve_sim = 7 if art.similar_artists else 0
            if art.albums and len(right_pane) + 7 + reserve_sim <= body_h:
                right_pane.append("\x1b[38;2;55;60;75m" + "─" * right_w + "\x1b[0m")
                right_pane.append(_pad_ansi(" \x1b[1;38;2;120;210;255mРелизы:\x1b[0m", right_w))
                al_cards = []
                for al_id, al_title, al_year, al_type, _ in art.albums[:3]:
                    sub = f"{al_year}" if al_year else al_type
                    al_cards.append((f"al:{al_id}", al_title, al_title, sub))
                right_pane.extend(self._render_mini_cover_cards(al_cards, right_w, circular=False))
            elif art.albums and len(right_pane) + 3 < body_h:
                right_pane.append("\x1b[38;2;55;60;75m" + "─" * right_w + "\x1b[0m")
                right_pane.append(_pad_ansi(" \x1b[1;38;2;120;210;255mРелизы:\x1b[0m", right_w))
                for _, al_title, al_year, _, _ in art.albums[:4]:
                    if len(right_pane) >= body_h - reserve_sim:
                        break
                    yr = f" ({al_year})" if al_year else ""
                    right_pane.append(_pad_ansi(f" \x1b[38;2;200;205;215m• {_trunc(al_title + yr, max(8, right_w - 4))}\x1b[0m", right_w))

            if art.similar_artists and len(right_pane) + 7 <= body_h:
                right_pane.append("\x1b[38;2;55;60;75m" + "─" * right_w + "\x1b[0m")
                right_pane.append(_pad_ansi(" \x1b[1;38;2;120;210;255mПохожие артисты:\x1b[0m", right_w))
                sim_cards = [
                    (f"sim:{sid}", sname, sname, ssub or "артист")
                    for sid, sname, _, ssub in art.similar_artists[:3]
                ]
                right_pane.extend(self._render_mini_cover_cards(sim_cards, right_w, circular=True))
            elif art.similar_artists and len(right_pane) + 2 < body_h:
                right_pane.append("\x1b[38;2;55;60;75m" + "─" * right_w + "\x1b[0m")
                right_pane.append(_pad_ansi(" \x1b[1;38;2;120;210;255mПохожие артисты:\x1b[0m", right_w))
                for _, sim_name, _, ssub in art.similar_artists[:4]:
                    if len(right_pane) >= body_h:
                        break
                    extra = f" · {ssub}" if ssub else ""
                    right_pane.append(_pad_ansi(f" \x1b[38;2;175;185;200m• {_trunc(sim_name + extra, max(8, right_w - 4))}\x1b[0m", right_w))

        rem = body_h - len(right_pane)
        if art and art.tracks and rem >= 3:
            right_pane.append("\x1b[38;2;55;60;75m" + "─" * right_w + "\x1b[0m")
            right_pane.append(_pad_ansi(" \x1b[1;38;2;120;210;255mТреки артиста:\x1b[0m", right_w))
            for idx_tr, tr in enumerate(art.tracks):
                if len(right_pane) >= body_h:
                    break
                dur_s = _fmt_time(tr.duration_sec) if tr.duration_sec > 0 else "LIVE"
                t_lbl = _trunc(tr.title, max(8, right_w - 11))
                right_pane.append(_pad_ansi(f" \x1b[38;2;200;205;215m{idx_tr + 1:2d}. {t_lbl} \x1b[38;2;120;130;145m{dur_s:>5}\x1b[0m", right_w))

        while len(right_pane) < body_h:
            right_pane.append(" " * right_w)

        combined: list[str] = []
        sep = "\x1b[38;2;60;65;80m│\x1b[0m"
        for i in range(body_h):
            combined.append(f"{left_pane[i]} {sep} {mid_pane[i]} {sep} {right_pane[i]}")
        return combined

    def _render_normal_body(self, cols: int, body_h: int) -> list[str]:
        left_w = min(48, max(30, cols // 3))
        right_w = cols - left_w - 3
        left_pane = self._render_now_playing_pane(left_w, body_h)

        # Right pane: subtabs + track list
        right_pane: list[str] = []
        if self.mode == "ym":
            right_pane.extend(self._render_ym_subtabs_line(right_w))
        else:
            right_pane.append(_pad_ansi(f" \x1b[1;38;2;120;210;255mПапка:\x1b[0m {_trunc(self.start_dir, right_w - 10)}", right_w))
            right_pane.append("\x1b[38;2;55;60;75m" + "─" * right_w + "\x1b[0m")

        list_h = body_h - len(right_pane)
        right_pane.extend(self._render_track_list_rows(right_w, list_h))

        combined: list[str] = []
        for i in range(body_h):
            combined.append(f"{left_pane[i]} \x1b[38;2;60;65;80m│\x1b[0m {right_pane[i]}")
        return combined

    def _render_zen_body(self, cols: int, body_h: int) -> list[str]:
        left_w = min(52, max(32, cols // 2 - 2))
        right_w = cols - left_w - 3

        cover_h = max(10, min(22, body_h - 6))
        cover_w = min(left_w - 4, cover_h * 2)
        cover_lines = render_cover(
            self.cover_img,
            width=cover_w,
            height=cover_h,
            mode=self.cover_mode,
            spin_3d=self.spin_3d,
            angle=self.angle,
            circular=True,
        )
        eq_h = max(3, body_h - cover_h - 2)
        eq_lines = self._render_eq_bars(left_w - 4, eq_h)

        left_pane: list[str] = []
        pad_x = " " * max(0, (left_w - cover_w) // 2)
        for cl in cover_lines:
            left_pane.append(_pad_ansi(pad_x + cl, left_w))
        left_pane.append(" " * left_w)
        for el in eq_lines:
            left_pane.append(_pad_ansi("  " + el, left_w))
        while len(left_pane) < body_h:
            left_pane.append(" " * left_w)

        # Right pane: Karaoke Lyrics
        right_pane: list[str] = []
        if self.current_track:
            right_pane.append(_pad_ansi(f" \x1b[1;38;2;255;204;0m{self.current_track.title}\x1b[0m — \x1b[38;2;180;190;205m{self.current_track.artist}\x1b[0m", right_w))
        else:
            right_pane.append(_pad_ansi(" \x1b[38;2;140;145;160mРежим Zen\x1b[0m", right_w))
        right_pane.append("\x1b[38;2;55;60;75m" + "─" * right_w + "\x1b[0m")

        lyr_h = body_h - 2
        if self.lyrics:
            pos = self.audio.position
            active_idx = -1
            if self.lyrics[0].time_sec >= 0:
                for i, ln in enumerate(self.lyrics):
                    if ln.time_sec <= pos + 0.2:
                        active_idx = i
                    else:
                        break
            start = max(0, active_idx - lyr_h // 2) if active_idx >= 0 else 0
            for r in range(lyr_h):
                li = start + r
                if li >= len(self.lyrics):
                    right_pane.append(" " * right_w)
                    continue
                txt = _trunc(self.lyrics[li].text, right_w - 4)
                if li == active_idx:
                    right_pane.append(_pad_ansi(f"  \x1b[1;38;2;110;255;170m▶ {txt}\x1b[0m", right_w))
                elif li < active_idx:
                    right_pane.append(_pad_ansi(f"    \x1b[38;2;100;105;120m{txt}\x1b[0m", right_w))
                else:
                    right_pane.append(_pad_ansi(f"    \x1b[38;2;195;200;215m{txt}\x1b[0m", right_w))
        else:
            mid = lyr_h // 2
            for r in range(lyr_h):
                if r == mid:
                    right_pane.append(_pad_ansi("  \x1b[38;2;130;135;150m♪ Текст песни не найден или инструментал ♪\x1b[0m", right_w))
                else:
                    right_pane.append(" " * right_w)

        combined: list[str] = []
        for i in range(body_h):
            combined.append(f"{left_pane[i]} \x1b[38;2;60;65;80m│\x1b[0m {right_pane[i]}")
        return combined

    def run(self) -> None:
        _enable_windows_vt()
        set_console_icon()
        self._tray.start()
        self._hotkeys.start()
        keys = _KeyReader()
        sys.stdout.write("\x1b[?1049h\x1b[?25l")
        sys.stdout.flush()
        last_t = time.monotonic()

        try:
            while self._running:
                now = time.monotonic()
                dt = now - last_t
                last_t = now

                # Drain pending keys (large batch so pasted URLs are instant)
                for _ in range(512):
                    k = keys.read_key()
                    if k is None:
                        break
                    self._handle_key(k)

                if self.spin_3d and self.audio.is_playing and not self.audio.is_paused:
                    self.angle = (self.angle + dt * 1.45) % (2.0 * math.pi)
                elif not self.spin_3d:
                    self.angle = 0.0

                tsize = os.get_terminal_size()
                frame = self._render_frame(tsize.columns, tsize.lines)
                sys.stdout.write(frame)
                sys.stdout.flush()

                elapsed = time.monotonic() - now
                sleep_t = max(0.005, (1.0 / 28.0) - elapsed)
                time.sleep(sleep_t)
        finally:
            self._hotkeys.stop()
            self._tray.stop()
            keys.close()
            self.audio.close()
            sys.stdout.write("\x1b[0m\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
