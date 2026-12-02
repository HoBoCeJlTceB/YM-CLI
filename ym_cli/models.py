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
    """Unified track representation for Yandex Music, local files, and radio."""
    title: str
    artist: str
    source: str  # "ym" | "local" | "radio"
    duration_sec: float = 0.0
    track_id: Optional[str] = None
    album: str = ""
    cover_url: Optional[str] = None
    file_path: Optional[str] = None
    stream_url: Optional[str] = None
    quality_label: str = ""
    liked: bool = False
    raw_track: object = field(default=None, repr=False)
