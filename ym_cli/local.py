"""Local audio folder scanner for FLAC, WAV, and MP3 files."""

from __future__ import annotations

from pathlib import Path
import miniaudio

from .models import TrackItem


AUDIO_EXTENSIONS = {".flac", ".wav", ".mp3"}


def scan_local_folder(folder: str | Path) -> list[TrackItem]:
    """Scan folder (non-recursively, then 1 level deep if empty) for audio files."""
    root = Path(folder).resolve()
    if not root.exists() or not root.is_dir():
        return []

    files = sorted(
        [p for p in root.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS],
        key=lambda p: p.name.lower(),
    )
    if not files:
        files = sorted(
            [p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS][:200],
            key=lambda p: p.name.lower(),
        )

    tracks: list[TrackItem] = []
    for p in files:
        stem = p.stem
        if " - " in stem:
            artist, title = stem.split(" - ", 1)
        else:
            artist, title = "Локальный файл", stem

        dur = 0.0
        try:
            info = miniaudio.get_file_info(str(p))
            dur = float(info.duration) if info.duration else 0.0
        except Exception:
            pass

        tracks.append(
            TrackItem(
                title=title.strip(),
                artist=artist.strip(),
                source="local",
                duration_sec=dur,
                file_path=str(p),
                quality_label=p.suffix.lstrip(".").upper(),
            )
        )
    return tracks
