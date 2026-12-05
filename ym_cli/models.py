"""Shared data models for ym-cli."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class LyricLine:
    """Single timestamped (or untimed) lyric line."""
    time_sec: float  # -1.0 if untimed
    text: str


@dataclass
class TrackItem:
    """Unified track representation for Yandex Music and local files."""
    title: str
    artist: str
    source: str  # "ym" | "local"
    duration_sec: float = 0.0
    track_id: Optional[str] = None
    album: str = ""
    cover_url: Optional[str] = None
    file_path: Optional[str] = None
    stream_url: Optional[str] = None
    quality_label: str = ""
    liked: bool = False
    raw_track: object = field(default=None, repr=False)


@dataclass
class ArtistInfo:
    """Artist page data for Yandex Music."""
    artist_id: str
    name: str
    genres: list[str] = field(default_factory=list)
    monthly_listeners: Optional[int] = None
    tracks_count: int = 0
    albums_count: int = 0
    cover_url: Optional[str] = None
    albums: list[tuple[str, str, Optional[int], str, Optional[str]]] = field(default_factory=list)
    similar_artists: list[tuple[str, str, Optional[str], str]] = field(default_factory=list)
    tracks: list[TrackItem] = field(default_factory=list)
