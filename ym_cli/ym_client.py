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

from .models import ArtistInfo, LyricLine, TrackItem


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
        self._wave_lock = threading.Lock()

        self._http = requests.Session()
        self._http.headers.update({"User-Agent": "ym-cli/0.2.0"})
        self._cache_lock = threading.Lock()
        self._audio_cache: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
        self._cover_cache: OrderedDict[str, bytes] = OrderedDict()
        self._lyrics_cache: OrderedDict[str, list[LyricLine]] = OrderedDict()
        self._artist_cache: OrderedDict[str, ArtistInfo] = OrderedDict()
        self._artist_name_cache: dict[str, Optional[str]] = {}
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
        tracks, _ = self.search_with_artist(query)
        return tracks

    def search_with_artist(self, query: str) -> tuple[list[TrackItem], Optional[str]]:
        if not self.client or not query.strip():
            return [], None
        try:
            res = self.client.search(query.strip())
            tracks: list[TrackItem] = []
            if res and res.tracks and res.tracks.results:
                tracks = [self._to_track_item(t) for t in res.tracks.results]
            top_artist_id: Optional[str] = None
            if res and res.artists and res.artists.results:
                aid = getattr(res.artists.results[0], "id", None)
                if aid is not None:
                    top_artist_id = str(aid)
            return tracks, top_artist_id
        except Exception as exc:
            self.last_error = str(exc)
            return [], None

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

    def get_my_wave(self, target_count: int = 5) -> list[TrackItem]:
        if not self.client or not self.is_authenticated:
            return []
        with self._wave_lock:
            self.last_error = ""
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

                # Advance the rotor queue briefly if initial batch is smaller than target_count
                stale_rounds = 0
                for _ in range(4):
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
                        if stale_rounds >= 2:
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

        with self._wave_lock:
            merged_seen = set(self._wave_seen_ids) | seen_ids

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

    def extract_track_artists(self, item: TrackItem) -> list[tuple[str, str]]:
        """Return list of (artist_id, artist_name) from a TrackItem's raw_track."""
        raw = getattr(item, "raw_track", None)
        artists = getattr(raw, "artists", None) if raw else None
        if not artists:
            return []
        out: list[tuple[str, str]] = []
        for a in artists:
            aid = getattr(a, "id", None)
            name = getattr(a, "name", None) or "Неизвестный"
            if aid is not None:
                out.append((str(aid), str(name)))
        return out

    def find_artist_id_by_name(self, name: str) -> Optional[str]:
        """Fallback artist search by name (e.g. for local files or tracks without artist IDs)."""
        if not self.client or not name.strip():
            return None
        query = name.split(",")[0].strip()
        if not query or query == "Неизвестный":
            return None
        with self._cache_lock:
            if query in self._artist_name_cache:
                return self._artist_name_cache[query]
        try:
            res = self.client.search(query, type_="artist")
            if res and res.artists and res.artists.results:
                aid = getattr(res.artists.results[0], "id", None)
                aid_str = str(aid) if aid is not None else None
                with self._cache_lock:
                    self._artist_name_cache[query] = aid_str
                return aid_str
        except Exception as exc:
            self.last_error = str(exc)
        return None

    def get_artist_page(self, artist_id: str) -> Optional[ArtistInfo]:
        """Fetch artist brief info, stats, similar artists, and tracks."""
        if not self.client or not artist_id:
            return None
        with self._cache_lock:
            cached = self._artist_cache.get(artist_id)
            if cached is not None:
                self._artist_cache.move_to_end(artist_id)
                return cached
        self.last_error = ""
        try:
            info = self.client.artists_brief_info(artist_id)
            if not info or not info.artist:
                return None
            art = info.artist
            name = getattr(art, "name", None) or "Исполнитель"
            genres = list(getattr(art, "genres", None) or [])

            listeners: Optional[int] = None
            stats = getattr(info, "stats", None)
            if stats is not None:
                listeners = getattr(stats, "last_month_listeners", None)

            counts = getattr(art, "counts", None)
            tracks_count = int(getattr(counts, "tracks", 0) or 0) if counts else 0
            albums_count = int(getattr(counts, "direct_albums", 0) or 0) if counts else 0

            cover_url: Optional[str] = None
            cov = getattr(art, "cover", None)
            cov_uri = getattr(cov, "uri", None) if cov else None
            if cov_uri:
                cover_url = f"https://{cov_uri.replace('%%', '400x400')}"

            albums: list[tuple[str, str, Optional[int], str, Optional[str]]] = []
            for al in (getattr(info, "albums", None) or [])[:10]:
                al_id = getattr(al, "id", None)
                atitle = getattr(al, "title", None)
                if al_id is not None and atitle:
                    ayear = getattr(al, "year", None)
                    atype = str(getattr(al, "type", None) or "album")
                    al_cov_uri = getattr(al, "cover_uri", None)
                    al_cov = f"https://{al_cov_uri.replace('%%', '200x200')}" if al_cov_uri else None
                    albums.append((str(al_id), str(atitle), int(ayear) if ayear else None, atype, al_cov))

            similar: list[tuple[str, str, Optional[str], str]] = []
            for s in (getattr(info, "similar_artists", None) or [])[:8]:
                sid = getattr(s, "id", None)
                sname = getattr(s, "name", None)
                if sid is not None and sname:
                    s_cov = getattr(s, "cover", None)
                    s_uri = getattr(s_cov, "uri", None) if s_cov else None
                    s_cov_url = f"https://{s_uri.replace('%%', '200x200')}" if s_uri else None
                    s_genres = list(getattr(s, "genres", None) or [])
                    s_counts = getattr(s, "counts", None)
                    s_tr = int(getattr(s_counts, "tracks", 0) or 0) if s_counts else 0
                    sub_parts = []
                    if s_genres:
                        sub_parts.append(str(s_genres[0]))
                    if s_tr:
                        sub_parts.append(f"{s_tr} тр.")
                    similar.append((str(sid), str(sname), s_cov_url, " · ".join(sub_parts)))

            tracks: list[TrackItem] = []
            seen_ids: set[str] = set()
            for t in (getattr(info, "popular_tracks", None) or []):
                ti = self._to_track_item(t)
                if ti.track_id and ti.track_id not in seen_ids:
                    seen_ids.add(ti.track_id)
                    tracks.append(ti)

            try:
                all_tr = self.client.artists_tracks(artist_id, page=0, page_size=50)
                if all_tr and all_tr.tracks:
                    for t in all_tr.tracks:
                        ti = self._to_track_item(t)
                        if ti.track_id and ti.track_id not in seen_ids:
                            seen_ids.add(ti.track_id)
                            tracks.append(ti)
            except Exception:
                pass

            if not tracks_count:
                tracks_count = len(tracks)

            result = ArtistInfo(
                artist_id=str(getattr(art, "id", artist_id)),
                name=str(name),
                genres=genres,
                monthly_listeners=listeners,
                tracks_count=tracks_count,
                albums_count=albums_count,
                cover_url=cover_url,
                albums=albums,
                similar_artists=similar,
                tracks=tracks,
            )
            with self._cache_lock:
                self._artist_cache[artist_id] = result
                self._artist_cache.move_to_end(artist_id)
                if len(self._artist_cache) > 64:
                    self._artist_cache.popitem(last=False)
            return result
        except Exception as exc:
            self.last_error = str(exc)
            return None

    def get_popular_albums(self, limit: int = 12) -> list[tuple[str, str, Optional[int], str, Optional[str]]]:
        """Fetch popular / new release albums as (album_id, title, year, type, cover_url)."""
        if not self.client:
            return []
        try:
            nr = self.client.new_releases()
            ids = list(getattr(nr, "new_releases", None) or [])[:limit]
            if not ids:
                return []
            als = self.client.albums(ids)
            out: list[tuple[str, str, Optional[int], str, Optional[str]]] = []
            for al in (als or []):
                al_id = getattr(al, "id", None)
                title = getattr(al, "title", None)
                if al_id is not None and title:
                    year = getattr(al, "year", None)
                    atype = str(getattr(al, "type", None) or "album")
                    cov_uri = getattr(al, "cover_uri", None)
                    cov_url = f"https://{cov_uri.replace('%%', '200x200')}" if cov_uri else None
                    out.append((str(al_id), str(title), int(year) if year else None, atype, cov_url))
            return out
        except Exception as exc:
            self.last_error = str(exc)
            return []

    def get_album_tracks(self, album_id: str) -> tuple[str, list[TrackItem]]:
        """Fetch album title and its tracks."""
        if not self.client or not album_id:
            return "Альбом", []
        self.last_error = ""
        try:
            al = self.client.albums_with_tracks(album_id)
            if not al:
                return "Альбом", []
            title = str(getattr(al, "title", None) or "Альбом")
            tracks: list[TrackItem] = []
            for vol in (getattr(al, "volumes", None) or []):
                for t in vol:
                    tracks.append(self._to_track_item(t))
            return title, tracks
        except Exception as exc:
            self.last_error = str(exc)
            return "Альбом", []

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
        return self.fetch_url_bytes(item.cover_url, cache_key=tid)

    def fetch_url_bytes(self, url: Optional[str], cache_key: Optional[str] = None) -> Optional[bytes]:
        if not url:
            return None
        key = cache_key or url
        with self._cache_lock:
            cached = self._cover_cache.get(key)
            if cached is not None:
                self._cover_cache.move_to_end(key)
                return cached
        try:
            r = self._http.get(url, timeout=10)
            if r.status_code == 200:
                with self._cache_lock:
                    self._cover_cache[key] = r.content
                    self._cover_cache.move_to_end(key)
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
