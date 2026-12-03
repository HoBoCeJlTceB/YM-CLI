"""Yandex Music API client, token persistence, and LRC karaoke lyrics fetcher."""

from __future__ import annotations

from collections import OrderedDict
import json
import os
import re
import threading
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
        self._wave_seen_ids: set[str] = set()
        self._wave_last_track_id: Optional[str] = None

        self._http = requests.Session()
        self._http.headers.update({"User-Agent": "ym-cli/0.2.0"})
        self._cache_lock = threading.Lock()
        self._audio_cache: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
        self._cover_cache: OrderedDict[str, bytes] = OrderedDict()
        self._lyrics_cache: OrderedDict[str, list[LyricLine]] = OrderedDict()
        self._inflight_audio: dict[str, threading.Event] = {}

        self.connect(self.token)

    def connect(self, token: Optional[str] = None) -> bool:
        self.token = token.strip() if token else None
        self.last_error = ""
        self._wave_batch_id = None
        self._wave_seen_ids.clear()
        self._wave_last_track_id = None
        with self._cache_lock:
            self._audio_cache.clear()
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

    def _extract_wave_batch(
        self,
        station,
        seen: set[str],
    ) -> tuple[list[TrackItem], Optional[str]]:
        """Extract unseen TrackItems from a rotor station response and return (items, last_raw_id)."""
        out: list[TrackItem] = []
        last_raw_id: Optional[str] = None
        if not station or not station.sequence:
            return out, last_raw_id
        if station.batch_id:
            self._wave_batch_id = station.batch_id
        for item in station.sequence:
            if item.track:
                tid = str(item.track.id)
                last_raw_id = tid
                if tid not in seen:
                    seen.add(tid)
                    out.append(self._to_track_item(item.track))
        return out, last_raw_id

    def get_my_wave(self, target_count: int = 25) -> list[TrackItem]:
        if not self.client or not self.is_authenticated:
            return []
        try:
            is_refresh = self._wave_last_track_id is not None
            if is_refresh:
                try:
                    self.client.rotor_station_feedback_skip(
                        "user:onyourwave",
                        self._wave_last_track_id,
                        total_played_seconds=0.0,
                        batch_id=self._wave_batch_id,
                    )
                except Exception:
                    pass
                station = self.client.rotor_station_tracks(
                    "user:onyourwave",
                    queue=self._wave_last_track_id,
                )
            else:
                station = self.client.rotor_station_tracks("user:onyourwave")
                if station and station.batch_id:
                    self._wave_batch_id = station.batch_id
                try:
                    self.client.rotor_station_feedback_radio_started(
                        "user:onyourwave",
                        from_="onyourwave",
                        batch_id=self._wave_batch_id,
                    )
                except Exception:
                    pass

            tracks, anchor_id = self._extract_wave_batch(station, self._wave_seen_ids)

            # Advance the rotor queue until we have enough genuinely new tracks
            stale_rounds = 0
            for _ in range(12):
                if len(tracks) >= target_count:
                    break
                qid = (tracks[-1].track_id if tracks else None) or anchor_id
                if not qid:
                    break
                st_next = self.client.rotor_station_tracks("user:onyourwave", queue=qid)
                batch, next_anchor = self._extract_wave_batch(st_next, self._wave_seen_ids)
                if batch:
                    tracks.extend(batch)
                    stale_rounds = 0
                else:
                    stale_rounds += 1
                    # Nudge rotor past repeated anchor
                    try:
                        self.client.rotor_station_feedback_skip(
                            "user:onyourwave",
                            qid,
                            total_played_seconds=0.0,
                            batch_id=self._wave_batch_id,
                        )
                    except Exception:
                        pass
                    if stale_rounds >= 3:
                        break
                if next_anchor and next_anchor != anchor_id:
                    anchor_id = next_anchor
                elif not batch:
                    # Try a fresh station pull (still filtered by _wave_seen_ids)
                    st_fresh = self.client.rotor_station_tracks("user:onyourwave")
                    fresh_batch, fresh_anchor = self._extract_wave_batch(st_fresh, self._wave_seen_ids)
                    if fresh_batch:
                        tracks.extend(fresh_batch)
                        stale_rounds = 0
                    if fresh_anchor:
                        anchor_id = fresh_anchor

            # Fallback only if rotor completely exhausted all unseen tracks
            if not tracks and self._wave_seen_ids:
                self._wave_seen_ids.clear()
                st_fb = self.client.rotor_station_tracks("user:onyourwave")
                tracks, anchor_id = self._extract_wave_batch(st_fb, self._wave_seen_ids)

            if tracks:
                self._wave_last_track_id = tracks[-1].track_id
            elif anchor_id:
                self._wave_last_track_id = anchor_id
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

        merged_seen = self._wave_seen_ids | seen_ids

        def _fetch(qid: Optional[str]) -> list[TrackItem]:
            station = self.client.rotor_station_tracks("user:onyourwave", queue=qid)
            out, last_raw = self._extract_wave_batch(station, merged_seen)
            for ti in out:
                if ti.track_id:
                    self._wave_seen_ids.add(ti.track_id)
            if out and out[-1].track_id:
                self._wave_last_track_id = out[-1].track_id
            elif last_raw:
                self._wave_last_track_id = last_raw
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

    def is_audio_cached(self, item: TrackItem) -> bool:
        if item.source != "ym" or not item.track_id:
            return False
        with self._cache_lock:
            return item.track_id in self._audio_cache

    def prefetch_track(self, item: TrackItem) -> None:
        """Download and cache audio + cover for an upcoming YM track in the background."""
        if item.source != "ym" or not item.track_id or not item.raw_track:
            return
        if self.is_audio_cached(item):
            return
        try:
            self.download_track_audio(item)
        except Exception:
            pass
        try:
            self.fetch_cover_bytes(item)
        except Exception:
            pass

    def download_track_audio(self, item: TrackItem) -> tuple[bytes, str]:
        """Download audio bytes (with LRU cache & in-flight deduplication) and return (bytes, quality_label)."""
        if not item.raw_track:
            raise RuntimeError("Нет метаданных трека")

        tid = item.track_id
        wait_event: Optional[threading.Event] = None
        own_event: Optional[threading.Event] = None

        if tid:
            with self._cache_lock:
                cached = self._audio_cache.get(tid)
                if cached is not None:
                    self._audio_cache.move_to_end(tid)
                    return cached
                wait_event = self._inflight_audio.get(tid)
                if wait_event is None:
                    own_event = threading.Event()
                    self._inflight_audio[tid] = own_event

        if wait_event is not None:
            wait_event.wait(timeout=30)
            with self._cache_lock:
                cached = self._audio_cache.get(tid)
                if cached is not None:
                    self._audio_cache.move_to_end(tid)
                    return cached

        try:
            # get_direct_links=False avoids 4-6 extra HTTP calls for unused bitrates/codecs
            infos = item.raw_track.get_download_info(get_direct_links=False)
            if not infos:
                raise RuntimeError("Аудиопоток недоступен")
            mp3_infos = [i for i in infos if i.codec == "mp3"]
            chosen = max(mp3_infos or infos, key=lambda x: x.bitrate_in_kbps or 0)
            url = chosen.direct_link or chosen.get_direct_link()
            resp = self._http.get(url, timeout=25)
            resp.raise_for_status()
            tag = "Превью" if getattr(chosen, "preview", False) else f"{chosen.codec.upper()} {chosen.bitrate_in_kbps}k"
            result = (resp.content, tag)

            if tid:
                with self._cache_lock:
                    self._audio_cache[tid] = result
                    self._audio_cache.move_to_end(tid)
                    while len(self._audio_cache) > 6:
                        self._audio_cache.popitem(last=False)
            return result
        finally:
            if tid and own_event is not None:
                with self._cache_lock:
                    if self._inflight_audio.get(tid) is own_event:
                        self._inflight_audio.pop(tid, None)
                own_event.set()

    def fetch_cover_bytes(self, item: TrackItem) -> Optional[bytes]:
        if not item.cover_url:
            return None
        tid = item.track_id or item.cover_url
        with self._cache_lock:
            cached = self._cover_cache.get(tid)
            if cached is not None:
                self._cover_cache.move_to_end(tid)
                return cached
        try:
            r = self._http.get(item.cover_url, timeout=10)
            if r.status_code == 200:
                with self._cache_lock:
                    self._cover_cache[tid] = r.content
                    self._cover_cache.move_to_end(tid)
                    while len(self._cover_cache) > 24:
                        self._cover_cache.popitem(last=False)
                return r.content
        except Exception:
            pass
        return None

    def fetch_lyrics(self, item: TrackItem) -> list[LyricLine]:
        """Fetch synced LRC lyrics from Yandex Music or fallback to lrclib.net."""
        tid = item.track_id or f"{item.artist}::{item.title}"
        with self._cache_lock:
            cached = self._lyrics_cache.get(tid)
            if cached is not None:
                self._lyrics_cache.move_to_end(tid)
                return cached

        result: list[LyricLine] = []
        # 1. Try Yandex Music native LRC
        if self.client and item.track_id:
            try:
                lyr = self.client.tracks_lyrics(item.track_id, format_="LRC")
                if lyr and lyr.download_url:
                    r = self._http.get(lyr.download_url, timeout=10)
                    if r.status_code == 200 and r.text.strip():
                        parsed = parse_lrc(r.text)
                        if parsed:
                            result = parsed
            except Exception:
                pass

        # 2. Fallback to lrclib.net (works even without YM token and for local files!)
        if not result:
            try:
                params = {"track_name": item.title, "artist_name": item.artist.split(",")[0].strip()}
                if item.duration_sec > 0:
                    params["duration"] = int(item.duration_sec)
                r = self._http.get("https://lrclib.net/api/get", params=params, timeout=8)
                if r.status_code == 200:
                    data = r.json()
                    synced = data.get("syncedLyrics") or ""
                    plain = data.get("plainLyrics") or ""
                    text = synced if synced.strip() else plain
                    if text.strip():
                        result = parse_lrc(text)
            except Exception:
                pass

        if result:
            with self._cache_lock:
                self._lyrics_cache[tid] = result
                self._lyrics_cache.move_to_end(tid)
                while len(self._lyrics_cache) > 24:
                    self._lyrics_cache.popitem(last=False)
        return result
