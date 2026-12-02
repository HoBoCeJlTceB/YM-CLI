"""21 curated ad-free internet radio stations (direct MP3 streams)."""

from __future__ import annotations

from .models import TrackItem


RADIO_STATIONS: list[tuple[str, str, str]] = [
    ("SomaFM: Groove Salad", "Ambient / Downtempo", "https://ice1.somafm.com/groovesalad-128-mp3"),
    ("SomaFM: Drone Zone", "Atmospheric / Space", "https://ice1.somafm.com/dronezone-128-mp3"),
    ("SomaFM: DEF CON Radio", "Hacker / Electronic", "https://ice1.somafm.com/defcon-128-mp3"),
    ("SomaFM: Secret Agent", "Lounge / Spy Jazz", "https://ice1.somafm.com/secretagent-128-mp3"),
    ("SomaFM: Space Station", "Ambient / Electronica", "https://ice1.somafm.com/spacestation-128-mp3"),
    ("SomaFM: Lush", "Dream Pop / Chill", "https://ice1.somafm.com/lush-128-mp3"),
    ("SomaFM: Deep Space One", "Deep Ambient", "https://ice1.somafm.com/deepspaceone-128-mp3"),
    ("SomaFM: Indie Pop Rocks", "Indie / Alternative", "https://ice1.somafm.com/indiepop-128-mp3"),
    ("SomaFM: Beat Blender", "Deep House / Chill", "https://ice1.somafm.com/beatblender-128-mp3"),
    ("SomaFM: Vaporwaves", "Synthwave / Vaporwave", "https://ice1.somafm.com/vaporwaves-128-mp3"),
    ("SomaFM: Synphaera", "Space Synth / Electronic", "https://ice1.somafm.com/synphaera-128-mp3"),
    ("SomaFM: Underground 80s", "Synthpop / New Wave", "https://ice1.somafm.com/u80s-128-mp3"),
    ("SomaFM: Metal Detector", "Heavy Metal / Doom", "https://ice1.somafm.com/metal-128-mp3"),
    ("SomaFM: Sonic Universe", "Nu-Jazz / Avant-Garde", "https://ice1.somafm.com/sonicuniverse-128-mp3"),
    ("SomaFM: Fluid", "Instrumental Hip-Hop", "https://ice1.somafm.com/fluid-128-mp3"),
    ("SomaFM: Chillits", "Chillout / Acoustic", "https://ice1.somafm.com/chillits-128-mp3"),
    ("Nightride FM", "Synthwave / Outrun", "https://stream.nightride.fm/nightride.mp3"),
    ("Nightride: Chillsynth", "Chillsynth / Retro", "https://stream.nightride.fm/chillsynth.mp3"),
    ("Nightride: Darksynth", "Darksynth / Cyberpunk", "https://stream.nightride.fm/darksynth.mp3"),
    ("Radio Paradise: Main", "Eclectic / Rock / Indie", "https://stream.radioparadise.com/mp3-192"),
    ("Radio Paradise: Mellow", "Mellow / Chill / Acoustic", "https://stream.radioparadise.com/mellow-192"),
]


def get_radio_tracks() -> list[TrackItem]:
    """Return 21 ad-free radio stations as TrackItem entries."""
    return [
        TrackItem(
            title=name,
            artist=genre,
            source="radio",
            duration_sec=0.0,
            stream_url=url,
            quality_label="RADIO LIVE",
        )
        for name, genre, url in RADIO_STATIONS
    ]
