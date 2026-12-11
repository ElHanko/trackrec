"""Recording source tags and recognition of Spotify track references."""

import re
from urllib.parse import urlsplit


SOURCE_URL_TAG = "TRACKREC_SOURCE_URL"
SPOTIFY_URL_TAG = "SPOTIFY_URL"
SPOTIFY_ID = re.compile(r"[A-Za-z0-9]{22}")
SPOTIFY_TRACK_PATH = re.compile(
    r"(?:/(?:intl-[a-z]{2}(?:-[a-z]{2})?|embed))?/track/([A-Za-z0-9]{22})/?"
)


def spotify_track_id(source_url: str) -> str | None:
    value = source_url.strip()
    if not value or any(char.isspace() or ord(char) < 32 for char in value):
        return None
    if value.startswith("spotify:track:"):
        identifier = value.removeprefix("spotify:track:")
        return identifier if SPOTIFY_ID.fullmatch(identifier) else None
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if url.scheme not in ("https", "http") or url.netloc.lower() != "open.spotify.com":
        return None
    track = SPOTIFY_TRACK_PATH.fullmatch(url.path)
    return track[1] if track else None
