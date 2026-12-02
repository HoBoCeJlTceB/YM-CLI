"""Yandex Music API client, token persistence, and LRC karaoke lyrics fetcher."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Optional

import requests
from yandex_music import Client
from yandex_music.utils.request import Request

from .models import LyricLine, TrackItem


CONFIG_DIR = Path.home() / ".ym_cli"
CONFIG_FILE = CONFIG_DIR / "config.json"
OAUTH_URL = "https://oauth.yandex.ru/authorize?response_type=token&client_id=23cabbbdc6cd418abb4b39c32c41195d"

_LRC_TIME_RE = re.compile(r"\[(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]")
_TOKEN_IN_URL_RE = re.compile(r"access_token=([^&\s]+)")


def extract_token(raw: str) -> str:
    """Extract OAuth token from either a raw token string or a full redirect URL."""
    from urllib.parse import unquote

    s = raw.strip().strip('"').strip("'")
    m = _TOKEN_IN_URL_RE.search(s)
    if m:
        return unquote(m.group(1)).strip()
    return s


def parse_lrc(lrc_text: str) -> list[LyricLine]:
    """Parse LRC or plain lyrics into sorted LyricLine entries."""
    lines: list[LyricLine] = []
    has_timestamps = False

    for raw_line in lrc_text.splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        matches = list(_LRC_TIME_RE.finditer(raw_line))
        if matches:
            has_timestamps = True
            clean_text = _LRC_TIME_RE.sub("", raw_line).strip()
            if not clean_text:
                clean_text = "♪"
            for m in matches:
                mins = int(m.group(1))
                secs = int(m.group(2))
                frac_str = m.group(3) or "0"
                frac = int(frac_str) / (10 ** len(frac_str))
                t = mins * 60.0 + secs + frac
                lines.append(LyricLine(time_sec=t, text=clean_text))
        else:
            # Skip metadata tags like [ar:...], [ti:...]
            if raw_line.startswith("[") and raw_line.endswith("]") and ":" in raw_line:
                continue
            lines.append(LyricLine(time_sec=-1.0, text=raw_line))

    if has_timestamps:
        timed = [ln for ln in lines if ln.time_sec >= 0]
        timed.sort(key=lambda x: x.time_sec)
        return timed
    return lines


def load_saved_token() -> Optional[str]:
    env_tok = os.environ.get("YM_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            tok = str(data.get("token", "")).strip()
            return tok or None
        except Exception:
            return None
    return None


def save_token(token: Optional[str]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    data = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    if token:
        data["token"] = token.strip()
    else:
        data.pop("token", None)
    CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


class YandexMusicService:
    """Wrapper over yandex-music Client with graceful anonymous + token support."""

    def __init__(self, token: Optional[str] = None) -> None:
        self.token: Optional[str] = token or load_saved_token()
        self.client: Optional[Client] = None
        self.username: str = "Гость (превью)"
        self.is_authenticated: bool = False
        self.liked_ids: set[str] = set()
        self.last_error: str = ""
        self._wave_batch_id: Optional[str] = None
        self.connect(self.token)

    def connect(self, token: Optional[str] = None) -> bool:
        self.token = token.strip() if token else None
        self.last_error = ""
        try:
            req = Request(timeout=15)
            client = Client(token=self.token, request=req).init()
            self.client = client
            if self.token and client.me and client.me.account:
                acc = client.me.account
                self.username = acc.login or acc.display_name or "Пользователь"
                self.is_authenticated = True
                self._refresh_likes_async_safe()
            else:
                self.username = "Гость (превью 30с)"
                self.is_authenticated = False
                self.liked_ids.clear()
            return True
        except Exception as exc:
            self.last_error = str(exc)
            # Fallback to anonymous if token failed
            if self.token:
                try:
                    req = Request(timeout=15)
                    self.client = Client(request=req).init()
                    self.is_authenticated = False
                    self.username = "Гость (ошибка токена)"
                except Exception:
                    self.client = None
            return False

    def _refresh_likes_async_safe(self) -> None:
        if not self.client or not self.is_authenticated:
            return
        try:
            likes = self.client.users_likes_tracks()
            if likes and likes.tracks:
                self.liked_ids = {str(t.id) for t in likes.tracks}
        except Exception:
            pass

    def _to_track_item(self, t) -> TrackItem:
        artists = ", ".join(a.name for a in (t.artists or [])) or "Неизвестный"
        album = t.albums[0].title if t.albums else ""
        cover_url = None
        if t.cover_uri:
            cover_url = f"https://{t.cover_uri.replace('%%', '400x400')}"
        dur = (t.duration_ms or 0) / 1000.0
        tid = str(t.id)
        return TrackItem(
            title=t.title or "Без названия",
            artist=artists,
            source="ym",
            duration_sec=dur,
            track_id=tid,
            album=album,
            cover_url=cover_url,
            quality_label="ЯМ 320k" if self.is_authenticated else "ЯМ Превью",
            liked=tid in self.liked_ids,
            raw_track=t,
        )

    def get_chart(self) -> list[TrackItem]:
        if not self.client:
            return []
        try:
            ch = self.client.chart("world")
            if not ch or not ch.chart or not ch.chart.tracks:
                return []
            return [self._to_track_item(item.track) for item in ch.chart.tracks if item.track]
        except Exception as exc:
            self.last_error = str(exc)
            return []

    def search_tracks(self, query: str) -> list[TrackItem]:
        if not self.client or not query.strip():
            return []
        try:
            res = self.client.search(query.strip(), type_="track")
            if not res or not res.tracks or not res.tracks.results:
                return []
            return [self._to_track_item(t) for t in res.tracks.results]
        except Exception as exc:
            self.last_error = str(exc)
            return []

    def get_liked_tracks(self) -> list[TrackItem]:
        if not self.client or not self.is_authenticated:
            return []
        try:
            likes = self.client.users_likes_tracks()
            if not likes or not likes.tracks:
                return []
            short_tracks = likes.tracks[:100]
            self.liked_ids = {str(t.id) for t in likes.tracks}
            full = likes.fetch_tracks() if len(likes.tracks) <= 100 else self.client.tracks([t.track_id for t in short_tracks])
            return [self._to_track_item(t) for t in full]
        except Exception as exc:
            self.last_error = str(exc)
            return []

    def get_my_wave(self, target_count: int = 25) -> list[TrackItem]:
        if not self.client or not self.is_authenticated:
            return []
        try:
            station = self.client.rotor_station_tracks("user:onyourwave")
            if not station or not station.sequence:
                return []
            self._wave_batch_id = station.batch_id
            try:
                self.client.rotor_station_feedback_radio_started(
                    "user:onyourwave",
                    from_="onyourwave",
                    batch_id=self._wave_batch_id,
                )
            except Exception:
                pass

            tracks: list[TrackItem] = []
            seen: set[str] = set()
            for item in station.sequence:
                if item.track:
                    ti = self._to_track_item(item.track)
                    if ti.track_id and ti.track_id not in seen:
                        seen.add(ti.track_id)
                        tracks.append(ti)

            # Fetch additional batches so the wave starts with ~25 tracks
            for _ in range(7):
                if len(tracks) >= target_count or not tracks:
                    break
                more = self.get_my_wave_next(seen, queue_track_id=tracks[-1].track_id)
                if not more:
                    break
                for ti in more:
                    if ti.track_id and ti.track_id not in seen:
                        seen.add(ti.track_id)
                        tracks.append(ti)
            return tracks
        except Exception as exc:
            self.last_error = str(exc)
            return []

    def get_my_wave_next(
        self,
        seen_ids: set[str],
        queue_track_id: Optional[str] = None,
    ) -> list[TrackItem]:
        """Fetch the next batch of My Wave tracks, filtering out already seen IDs."""
        if not self.client or not self.is_authenticated:
            return []

        def _fetch(qid: Optional[str]) -> list[TrackItem]:
            station = self.client.rotor_station_tracks("user:onyourwave", queue=qid)
            if not station or not station.sequence:
                return []
            if station.batch_id:
                self._wave_batch_id = station.batch_id
            out: list[TrackItem] = []
            local_seen = set(seen_ids)
            for item in station.sequence:
                if item.track:
                    ti = self._to_track_item(item.track)
                    if ti.track_id and ti.track_id not in local_seen:
                        local_seen.add(ti.track_id)
                        out.append(ti)
            return out

        try:
            res = _fetch(queue_track_id)
            if not res and queue_track_id:
                res = _fetch(None)
            return res
        except Exception as exc:
            self.last_error = str(exc)
            return []

    def send_wave_feedback(self, kind: str, track: TrackItem, played_sec: float = 0.0) -> None:
        """Send rotor feedback (start / finish / skip) so Yandex Music updates wave recommendations."""
        if not self.client or not self.is_authenticated or not track.track_id:
            return
        try:
            if kind == "start":
                self.client.rotor_station_feedback_track_started(
                    "user:onyourwave",
                    track.track_id,
                    batch_id=self._wave_batch_id,
                )
            elif kind == "finish":
                self.client.rotor_station_feedback_track_finished(
                    "user:onyourwave",
                    track.track_id,
                    total_played_seconds=max(0.0, played_sec),
                    batch_id=self._wave_batch_id,
                )
            elif kind == "skip":
                self.client.rotor_station_feedback_skip(
                    "user:onyourwave",
                    track.track_id,
                    total_played_seconds=max(0.0, played_sec),
                    batch_id=self._wave_batch_id,
                )
        except Exception:
            pass

    def get_user_playlists_tracks(self) -> list[tuple[str, list[TrackItem]]]:
        """Return list of (playlist_title, tracks) for user's playlists."""
        if not self.client or not self.is_authenticated:
            return []
        try:
            playlists = self.client.users_playlists_list()
            out = []
            for pl in playlists[:10]:
                full_pl = self.client.users_playlists(pl.kind)
                if full_pl and full_pl.tracks:
                    items = [self._to_track_item(pt.track) for pt in full_pl.tracks[:60] if pt.track]
                    out.append((pl.title or "Плейлист", items))
            return out
        except Exception as exc:
            self.last_error = str(exc)
            return []

    def toggle_like(self, item: TrackItem) -> Optional[bool]:
        if not self.client or not self.is_authenticated or not item.track_id:
            return None
        try:
            if item.liked:
                self.client.users_likes_tracks_remove(item.track_id)
                item.liked = False
                self.liked_ids.discard(item.track_id)
            else:
                self.client.users_likes_tracks_add(item.track_id)
                item.liked = True
                self.liked_ids.add(item.track_id)
            return item.liked
        except Exception:
            return None

    def download_track_audio(self, item: TrackItem) -> tuple[bytes, str]:
        """Download audio bytes and return (bytes, quality_label)."""
        if not item.raw_track:
            raise RuntimeError("Нет метаданных трека")
        infos = item.raw_track.get_download_info(get_direct_links=True)
        if not infos:
            raise RuntimeError("Аудиопоток недоступен")
        # Prefer mp3 with highest bitrate (miniaudio decodes mp3 natively)
        mp3_infos = [i for i in infos if i.codec == "mp3"]
        chosen = max(mp3_infos or infos, key=lambda x: x.bitrate_in_kbps or 0)
        url = chosen.direct_link
        if not url:
            url = chosen.get_direct_link()
        resp = requests.get(url, timeout=25)
        resp.raise_for_status()
        tag = "Превью" if getattr(chosen, "preview", False) else f"{chosen.codec.upper()} {chosen.bitrate_in_kbps}k"
        return resp.content, tag

    def fetch_cover_bytes(self, item: TrackItem) -> Optional[bytes]:
        if not item.cover_url:
            return None
        try:
            r = requests.get(item.cover_url, timeout=10)
            if r.status_code == 200:
                return r.content
        except Exception:
            pass
        return None

    def fetch_lyrics(self, item: TrackItem) -> list[LyricLine]:
        """Fetch synced LRC lyrics from Yandex Music or fallback to lrclib.net."""
        # 1. Try Yandex Music native LRC
        if self.client and item.track_id:
            try:
                lyr = self.client.tracks_lyrics(item.track_id, format_="LRC")
                if lyr and lyr.download_url:
                    r = requests.get(lyr.download_url, timeout=10)
                    if r.status_code == 200 and r.text.strip():
                        parsed = parse_lrc(r.text)
                        if parsed:
                            return parsed
            except Exception:
                pass

        # 2. Fallback to lrclib.net (works even without YM token and for local files!)
        try:
            params = {"track_name": item.title, "artist_name": item.artist.split(",")[0].strip()}
            if item.duration_sec > 0:
                params["duration"] = int(item.duration_sec)
            r = requests.get("https://lrclib.net/api/get", params=params, timeout=8)
            if r.status_code == 200:
                data = r.json()
                synced = data.get("syncedLyrics") or ""
                plain = data.get("plainLyrics") or ""
                text = synced if synced.strip() else plain
                if text.strip():
                    return parse_lrc(text)
        except Exception:
            pass

        return []
