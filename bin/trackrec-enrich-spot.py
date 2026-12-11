#!/usr/bin/env python3
"""The existing Spotify lookup and CLI for TrackRec enrichment."""

import argparse
import base64
from email.utils import parsedate_to_datetime
from functools import lru_cache
from http.client import IncompleteRead
import json
import math
import os
from pathlib import Path
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from mutagen import MutagenError

from trackrec_identity import SPOTIFY_ID, SPOTIFY_URL_TAG, spotify_track_id
from trackrec_metadata import (
    AuthenticationError, MetadataFile, MetadataProvider, ProviderError,
    RateLimited, TemporaryProviderError, TrackMatch,
)
from trackrec_tags import FORMATS


API = "https://api.spotify.com/v1"
TOKEN_URL = "https://accounts.spotify.com/api/token"
MAX_WAIT = 60.0
LEGACY_FIELDS = frozenset({
    SPOTIFY_URL_TAG, "SPOTIFY_TRACK_ID", "SPOTIFY_TITLE", "SPOTIFY_ARTIST",
    "SPOTIFY_ALBUM", "SPOTIFY_ALBUM_ID", "SPOTIFY_ISRC", "SPOTIFY_UPC",
    "SPOTIFY_DURATION_MS", "SPOTIFY_EXPLICIT", "SPOTIFY_POPULARITY",
    "SPOTIFY_DISC_NUMBER", "SPOTIFY_TRACK_NUMBER", "SPOTIFY_RELEASE_DATE",
    "SPOTIFY_RELEASE_DATE_PRECISION", "SPOTIFY_ALBUM_TYPE", "SPOTIFY_LABEL",
    "SPOTIFY_ALBUM_TOTAL_TRACKS", "SPOTIFY_ARTIST_GENRES",
})
FEATURE_TAGS = {
    key: "SPOTIFY_AF_" + key.upper() for key in (
        "danceability", "energy", "key", "loudness", "mode", "speechiness",
        "acousticness", "instrumentalness", "liveness", "valence", "tempo", "time_signature",
    )
}
FEATURE_FIELDS = frozenset({"bpm", "initialkey", *FEATURE_TAGS.values()})


class MissingCredentials(AuthenticationError):
    pass


class HttpStatusError(ProviderError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Spotify HTTP {status}")


def eprint(message):
    print(message, file=sys.stderr)


def retry_delay(header, fallback):
    if not header:
        return fallback
    try:
        delay = float(header)
    except ValueError:
        try:
            delay = parsedate_to_datetime(header).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            return fallback
    return max(0.0, delay) if math.isfinite(delay) else fallback


def record(value):
    return value if isinstance(value, dict) else {}


def text(value):
    if isinstance(value, str):
        return value.strip() or None
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return str(value)
    return None


def positive(value):
    return value if type(value) is int and value > 0 else None


def names(items):
    return tuple(name for item in (items or ()) if (name := text(record(item).get("name"))))


def spotify_url(identifier):
    return f"https://open.spotify.com/track/{identifier}"


class SpotifyProvider(MetadataProvider):
    name = "spotify"

    def __init__(self, client_id, client_secret, *, max_retries, pacing, dump=False, quiet=False):
        self.client_id = client_id
        self.client_secret = client_secret
        self.max_retries = max_retries
        self.pacing = pacing
        self.dump = dump
        self.quiet = quiet
        self.token = ""
        self.token_until = 0.0
        self.resource = lru_cache(maxsize=256)(self.get_resource)

    def request(self, req):
        backoff = 1.0
        for attempt in range(self.max_retries + 1):
            wait = backoff
            try:
                with urlopen(req, timeout=30) as response:
                    data = json.load(response)
                if self.pacing:
                    time.sleep(self.pacing)
                if not isinstance(data, dict):
                    raise ProviderError("invalid Spotify response")
                return data
            except HTTPError as exc:
                exc.close()
                if exc.code == 401:
                    raise AuthenticationError("Spotify HTTP 401") from None
                if exc.code == 429:
                    wait = retry_delay(exc.headers.get("Retry-After") if exc.headers else None, backoff)
                    failure = RateLimited(wait)
                elif exc.code == 408 or 500 <= exc.code < 600:
                    failure = TemporaryProviderError(f"temporary Spotify HTTP {exc.code}")
                else:
                    raise HttpStatusError(exc.code) from None
            except (URLError, TimeoutError, ConnectionError, IncompleteRead):
                failure = TemporaryProviderError("temporary Spotify network error")
            except (ValueError, UnicodeError):
                raise ProviderError("invalid Spotify JSON response") from None

            if attempt == self.max_retries or wait > MAX_WAIT:
                raise failure
            if not self.quiet:
                eprint(f"[retry] {failure}. Waiting {wait:.1f}s ({attempt + 1}/{self.max_retries})")
            time.sleep(wait)
            backoff = min(MAX_WAIT, backoff * 2)

    def access_token(self):
        if self.token and time.monotonic() < self.token_until:
            return self.token
        if not self.client_id or not self.client_secret:
            raise MissingCredentials("Set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET for Spotify lookup.")
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode("ascii")
        try:
            data = self.request(Request(
                TOKEN_URL, method="POST", data=b"grant_type=client_credentials",
                headers={"Authorization": f"Basic {basic}",
                         "Content-Type": "application/x-www-form-urlencoded"},
            ))
        except HttpStatusError as exc:
            if exc.status in {400, 403}:
                raise AuthenticationError(f"Spotify token request rejected (HTTP {exc.status})") from None
            raise
        token = data.get("access_token")
        lifetime = positive(data.get("expires_in", 3600))
        if not isinstance(token, str) or not token or lifetime is None:
            raise AuthenticationError("invalid Spotify token response")
        self.token = token
        self.token_until = time.monotonic() + lifetime - min(60, lifetime / 2)
        return token

    def get_resource(self, collection, identifier, optional=False):
        url = f"{API}/{collection}/{identifier}"
        token = self.access_token()
        try:
            try:
                return self.request(Request(url, headers={"Authorization": f"Bearer {token}"}))
            except AuthenticationError:
                self.token = ""
                token = self.access_token()
                return self.request(Request(url, headers={"Authorization": f"Bearer {token}"}))
        except HttpStatusError as exc:
            if exc.status == 404 or (optional and exc.status == 403):
                return None
            raise

    def optional_resource(self, collection, identifier):
        if isinstance(identifier, str) and SPOTIFY_ID.fullmatch(identifier):
            return self.resource(collection, identifier, True) or {}
        return {}

    def search(self, query, fields):
        raise ProviderError("the Spotify adapter requires a track reference")

    def lookup(self, identifier, fields):
        if not SPOTIFY_ID.fullmatch(identifier):
            raise ProviderError("invalid Spotify track identifier")
        track = self.resource("tracks", identifier)
        if track is None:
            return TrackMatch("missing")
        returned_id = track.get("id")
        if not isinstance(returned_id, str) or not SPOTIFY_ID.fullmatch(returned_id):
            raise ProviderError("invalid track identifier in Spotify response")
        if returned_id != identifier:
            return TrackMatch("likely", returned_id)

        track_artists = track.get("artists") or []
        artists = names(track_artists)
        album = record(track.get("album"))
        album_id = album.get("id")
        if not isinstance(album_id, str) or not SPOTIFY_ID.fullmatch(album_id):
            album_id = None
        album_requests = {
            "date": "release_date", "year": "release_date", "albumartist": "artists",
            "SPOTIFY_RELEASE_DATE": "release_date", "SPOTIFY_RELEASE_DATE_PRECISION": "release_date_precision",
            "SPOTIFY_ALBUM_TYPE": "album_type", "SPOTIFY_ALBUM_TOTAL_TRACKS": "total_tracks",
        }
        if (self.dump or fields & {"SPOTIFY_LABEL", "SPOTIFY_UPC"}
                or any(key in fields and not album.get(value) for key, value in album_requests.items())):
            full = self.optional_resource("albums", album_id)
            album = {**album, **{key: value for key, value in full.items() if value is not None}}

        genres = ()
        if track_artists and (self.dump or fields & {"genre", "SPOTIFY_ARTIST_GENRES"}):
            first_artist = self.optional_resource("artists", record(track_artists[0]).get("id"))
            genres = tuple(value for item in (first_artist.get("genres") or ())
                           if isinstance(item, str) and (value := text(item)))
        features = {}
        if self.dump or fields & FEATURE_FIELDS:
            features = self.optional_resource("audio-features", identifier)

        artist = next(iter(artists), None)
        title = text(track.get("name"))
        isrc = text(record(track.get("external_ids")).get("isrc"))
        date = text(album.get("release_date"))
        duration = positive(track.get("duration_ms"))
        disc = positive(track.get("disc_number"))
        number = positive(track.get("track_number"))
        explicit = track.get("explicit")
        popularity = track.get("popularity")
        upc = text(record(album.get("external_ids")).get("upc"))
        total = positive(album.get("total_tracks"))
        album_name = text(album.get("name"))
        edition = text(album.get("release_date_precision"))
        album_type = text(album.get("album_type"))
        label = text(album.get("label"))
        tempo = features.get("tempo")
        bpm = str(round(tempo, 2)) if type(tempo) in (float, int) and 1 <= tempo <= 65535 else None
        values = {
            "title": title, "artist": artists or None, "albumartist": names(album.get("artists")) or None,
            "album": album_name, "date": date, "year": date, "genre": next(iter(genres), None),
            "isrc": isrc, "tracknumber": text(number), "discnumber": text(disc),
            "bpm": bpm, "initialkey": initial_key(features.get("key"), features.get("mode")),
            SPOTIFY_URL_TAG: spotify_url(identifier),
            "SPOTIFY_TRACK_ID": identifier, "SPOTIFY_TITLE": title, "SPOTIFY_ARTIST": artist,
            "SPOTIFY_ALBUM": album_name, "SPOTIFY_ALBUM_ID": text(album_id),
            "SPOTIFY_ISRC": isrc, "SPOTIFY_UPC": upc, "SPOTIFY_DURATION_MS": text(duration),
            "SPOTIFY_EXPLICIT": str(int(explicit)) if isinstance(explicit, bool) else None,
            "SPOTIFY_POPULARITY": text(popularity), "SPOTIFY_DISC_NUMBER": text(disc),
            "SPOTIFY_TRACK_NUMBER": text(number), "SPOTIFY_RELEASE_DATE": date,
            "SPOTIFY_RELEASE_DATE_PRECISION": edition, "SPOTIFY_ALBUM_TYPE": album_type,
            "SPOTIFY_LABEL": label, "SPOTIFY_ALBUM_TOTAL_TRACKS": text(total),
            "SPOTIFY_ARTIST_GENRES": "; ".join(genres) or None,
            **{tag: text(features.get(key)) for key, tag in FEATURE_TAGS.items()},
        }
        details = {
            "spotify_url": spotify_url(identifier), "track_id": identifier, "artist": artist or "",
            "title": title or "", "duration_ms": duration or 0, "isrc": isrc or "",
            "explicit": bool(explicit), "popularity": popularity or 0, "disc_number": disc or 0,
            "track_number": number or 0,
            "album": {"id": album_id or "", "name": album_name or "", "release_date": date or "",
                      "release_date_precision": edition or "", "upc": upc or "", "label": label or "",
                      "album_type": album_type or "", "total_tracks": total or 0},
            "artist_genres": genres, "audio_features": features,
        }
        return TrackMatch("exact", identifier, {key: values[key] for key in fields if key in values}, details)


def initial_key(key, mode):
    if type(key) is not int or not 0 <= key < 12 or type(mode) is not int or mode not in (0, 1):
        return None
    notes = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
    return notes[key] + ("m" if mode == 0 else "")


def enrich(path, provider, requested, args):
    audio = MetadataFile(path)
    query = audio.query()
    identifier = spotify_track_id(query.source_url)
    if not identifier:
        if not args.quiet:
            eprint(f"[skip] No usable Spotify track source: {path}")
        return False

    previous = set(audio.tags.values("SPOTIFY_TRACK_ID"))
    if receipt := query.provider_ids.get(provider.name):
        previous.add(receipt)
    for url in audio.tags.values(SPOTIFY_URL_TAG):
        if old_id := spotify_track_id(url):
            previous.add(old_id)
    if not args.force and previous - {identifier}:
        raise ProviderError("existing Spotify tags refer to another track; verify the source before using --force")

    pending = audio.pending(provider.name, identifier, requested, args.force)
    if not pending and not args.dump:
        if not args.quiet:
            print(f"[skip] Requested metadata already present or unavailable: {path}")
        return True
    match = provider.lookup(identifier, pending)
    changed = audio.apply(provider.name, match, pending, write=args.write, force=args.force,
                          expected_identifier=identifier)
    if args.dump:
        print(json.dumps({"file": str(path), **match.details}, ensure_ascii=False, indent=2))
    if not args.quiet:
        print(f"\nFile: {path}\nSpotify URL: {spotify_url(identifier)}")
        print(f"  Artist: {match.details.get('artist') or '-'}\n  Title : {match.details.get('title') or '-'}")
        if not args.write:
            print("Dry-run only. Use --write to actually write.")
        elif changed:
            print(f"Wrote {changed} tag(s).")
        else:
            print("No changes.")
    return True


def audio_paths(paths):
    def report_error(exc):
        raise exc

    for path in map(Path, paths):
        if path.is_dir() and not path.is_symlink():
            for parent, directories, files in os.walk(path, onerror=report_error):
                directories[:] = sorted(name for name in directories if name != ".stem-work")
                for name in sorted(files):
                    candidate = Path(parent) / name
                    if candidate.suffix.lower() in FORMATS and not candidate.is_symlink() and candidate.is_file():
                        yield candidate
        elif path.suffix.lower() in FORMATS and path.is_file():
            yield path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("paths", nargs="+", help="Audio files or directories")
    parser.add_argument("--spotify-client-id", default=os.getenv("SPOTIFY_CLIENT_ID", ""))
    parser.add_argument("--spotify-client-secret", default=os.getenv("SPOTIFY_CLIENT_SECRET", ""))
    parser.add_argument("--write", action="store_true", help="Actually write tags (default: dry-run)")
    parser.add_argument("--force", action="store_true", help="Overwrite requested tags with available values")
    parser.add_argument("--set-year", action="store_true", help="Set the standard year from the release date")
    parser.add_argument("--set-date", action="store_true", help="Set the standard release date")
    parser.add_argument("--set-genre", action="store_true", help="Set the standard genre from artist genres")
    parser.add_argument("--dump", action="store_true", help="Print fetched Spotify data (JSON)")
    parser.add_argument("--dj", action="store_true", help="Set available BPM and initial key tags")
    parser.add_argument("--quiet", action="store_true", help="Less output")
    parser.add_argument("--max-retries", type=int, default=6, help="Maximum retries for temporary errors")
    parser.add_argument("--sleep", type=float, default=0.15, help="Pacing delay after a successful request")
    args = parser.parse_args()
    if args.max_retries < 0 or not math.isfinite(args.sleep) or args.sleep < 0:
        parser.error("--max-retries and --sleep must be non-negative and finite")

    provider = SpotifyProvider(args.spotify_client_id.strip(), args.spotify_client_secret.strip(),
                               max_retries=args.max_retries, pacing=args.sleep, dump=args.dump, quiet=args.quiet)
    requested = set(LEGACY_FIELDS)
    requested.update(key for key in ("year", "date", "genre") if getattr(args, f"set_{key}"))
    if args.dj:
        requested.update(FEATURE_FIELDS)
    if args.dump:
        requested.update(FEATURE_TAGS.values())
    fields = frozenset(requested)
    ok = fail = 0
    try:
        for path in audio_paths(args.paths):
            try:
                if enrich(path, provider, fields, args):
                    ok += 1
                else:
                    fail += 1
            except MissingCredentials as exc:
                eprint(f"[auth] {exc}")
                return 3
            except (OSError, ProviderError, MutagenError, ValueError, TypeError, IndexError) as exc:
                fail += 1
                eprint(f"[err] {exc} ({path})")
                if isinstance(exc, (AuthenticationError, RateLimited)):
                    break
    except OSError as exc:
        eprint(f"[err] {exc}")
        fail += 1
    if not ok and not fail:
        eprint("No supported audio files found.")
        return 2
    if not args.quiet:
        print(f"\nDone: ok={ok} fail={fail}")
    return int(bool(fail))


if __name__ == "__main__":
    sys.exit(main())
