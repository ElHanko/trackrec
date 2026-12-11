"""MusicBrainz lookups and conservative recording and release matching."""

import fcntl
from functools import lru_cache
from http.client import IncompleteRead
import json
import math
import os
from pathlib import Path
import re
import stat
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from trackrec_metadata import (
    AuthenticationError, MetadataProvider, ProviderError, RateLimited, RecordingQuery,
    TemporaryProviderError, TrackMatch, release_date, retry_delay,
)
from trackrec_runtime import state_directory


API = "https://musicbrainz.org/ws/2"
USER_AGENT = "TrackRec/1.3.1+dev (https://github.com/ElHanko/trackrec)"
MIN_INTERVAL = 1.0
MAX_RETRY_WAIT = 30.0
MAX_RESPONSE = 4 * 1024 * 1024
SEARCH_LIMIT = 25
# Allow for the measured capture gaps and rounding in catalogue durations.
DURATION_TOLERANCE_MS = 1000
MBID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE | re.ASCII)
ISRC = re.compile(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}")
VERSION_MARKER = re.compile(r"\b(?:mix|remix|remaster\w*|edit|version|live)\b")
RECORDING_ID = "MUSICBRAINZ_TRACKID"
RELEASE_ID = "MUSICBRAINZ_ALBUMID"
GROUP_ID = "MUSICBRAINZ_RELEASEGROUPID"
TRACK_ID = "MUSICBRAINZ_RELEASETRACKID"
RECORDING_FIELDS = frozenset({"title", "artist", "isrc", "genre", RECORDING_ID})
RELEASE_FIELDS = frozenset({"album", "albumartist", "year", "date", "discnumber", "tracknumber",
                            "label", "catalognumber", RELEASE_ID, GROUP_ID, TRACK_ID})
RELEASE_INCLUDES = "artist-credits+labels+recordings+release-groups+isrcs"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class MusicBrainzClient:
    def __init__(self, *, max_retries=2, interval=MIN_INTERVAL, lock_path=None):
        self.max_retries = max_retries
        self.interval = max(MIN_INTERVAL, interval)
        runtime = state_directory().parent
        if lock_path is None:
            lock_path = (runtime / "trackrec-musicbrainz.lock" if runtime.is_dir()
                         else Path("/tmp") / f"trackrec-musicbrainz-{os.getuid()}.lock")
        self.lock_path = lock_path
        self.open = build_opener(NoRedirect()).open
        self.cached = lru_cache(maxsize=128)(self.request)

    def get(self, entity, identifier="", **params):
        path = "/" + entity + ("/" + identifier if identifier else "")
        url = API + path + "?" + urlencode({"fmt": "json", **params})
        return self.cached(url)

    def read(self, request):
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+", encoding="ascii") as lock:
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ProviderError("MusicBrainz rate-limit file must be a private regular file")
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                age = time.monotonic() - float(lock.read(64))
            except ValueError:
                age = self.interval
            if 0 <= age < self.interval:
                time.sleep(self.interval - age)

            def defer_next_request():
                lock.seek(0)
                lock.write(str(time.monotonic()))
                lock.truncate()
                lock.flush()

            defer_next_request()
            try:
                with self.open(request, timeout=15) as response:
                    data = response.read(MAX_RESPONSE + 1)
            finally:
                defer_next_request()
        if len(data) > MAX_RESPONSE:
            raise ProviderError("MusicBrainz response exceeds the size limit")
        return data

    def request(self, url):
        request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        backoff = MIN_INTERVAL
        for attempt in range(self.max_retries + 1):
            wait = backoff
            try:
                data = json.loads(self.read(request))
                if not isinstance(data, dict):
                    raise ProviderError("invalid MusicBrainz response")
                return data
            except HTTPError as exc:
                header = exc.headers.get("Retry-After") if exc.headers else None
                exc.close()
                if exc.code == 404:
                    return None
                if exc.code in {401, 403}:
                    raise AuthenticationError(f"MusicBrainz access denied (HTTP {exc.code})") from None
                if exc.code in {429, 503}:
                    wait = retry_delay(header, backoff)
                    failure = RateLimited(wait)
                elif exc.code == 408 or 500 <= exc.code < 600:
                    failure = TemporaryProviderError(f"temporary MusicBrainz HTTP {exc.code}")
                else:
                    raise ProviderError(f"MusicBrainz HTTP {exc.code}") from None
            except (URLError, TimeoutError, ConnectionError, IncompleteRead):
                failure = TemporaryProviderError("temporary MusicBrainz network error")
            except (ValueError, UnicodeError):
                raise ProviderError("invalid MusicBrainz JSON response") from None
            if attempt == self.max_retries or wait > MAX_RETRY_WAIT:
                raise failure
            time.sleep(max(MIN_INTERVAL, wait))
            backoff = min(MAX_RETRY_WAIT, backoff * 2)


def entries(record, key):
    value = record.get(key)
    if not isinstance(value, list):
        return ()
    return tuple(entry for entry in value if isinstance(entry, dict))


def as_dict(value):
    return value if isinstance(value, dict) else {}


def text(value):
    return value.strip() if isinstance(value, str) else ""


def mbid(value):
    value = text(value)
    return value.lower() if MBID.fullmatch(value) else ""


def isrc(value):
    value = text(value).replace("-", "").upper()
    return value if ISRC.fullmatch(value) else ""


def norm(value):
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", text(value)).casefold()))


def credited(entity):
    credits = [(text(item.get("name")) or text(as_dict(item.get("artist")).get("name")),
                item.get("joinphrase") or "") for item in entries(entity, "artist-credit")]
    return "".join(name + join for name, join in credits).strip(), tuple(name for name, _ in credits)


def positive(value):
    return value if type(value) is int and value > 0 else None


def record_matches(entity, title, artists, *, allow_missing=False):
    actual, names = credited(entity)
    title_forms = {norm(entity.get("title"))}
    if comment := text(entity.get("disambiguation")):
        title_forms.add(norm(f"{text(entity.get('title'))} ({comment})"))
    return ((not title and allow_missing or norm(title) in title_forms)
            and (not artists and allow_missing or
                 tuple(map(norm, artists)) in {(norm(actual),), tuple(map(norm, names))}))


def duration_matches(duration_ms, other):
    return positive(duration_ms) and positive(other) and abs(duration_ms - other) <= DURATION_TOLERANCE_MS


def first(query, key):
    return next(iter(query.fields.get(key, ())), "")


def source_ids(url):
    try:
        source = urlsplit(url)
    except ValueError:
        return {}
    if source.scheme not in {"https", "http"} or source.netloc.lower() != "musicbrainz.org":
        return {}
    path = source.path.strip("/").split("/")
    keys = {"recording": RECORDING_ID, "release": RELEASE_ID, "release-group": GROUP_ID, "track": TRACK_ID}
    if len(path) == 2 and path[0] in keys and (identifier := mbid(path[1])):
        return {keys[path[0]]: identifier}
    return {}


def identifiers(query):
    source = source_ids(query.source_url)
    result = {}
    for key in (RECORDING_ID, RELEASE_ID, GROUP_ID, TRACK_ID):
        values = (*query.fields.get(key, ()), *((source[key],) if key in source else ()))
        if key == RECORDING_ID and (receipt := query.provider_ids.get("musicbrainz")):
            values = (*values, receipt)
        parsed = {mbid(value) for value in values}
        if "" in parsed or len(parsed) > 1:
            raise ProviderError(f"invalid or conflicting {key}")
        if parsed:
            result[key] = parsed.pop()
    return result


def phrase(value):
    return '"' + re.sub(r'([\\"])', r'\\\1', value) + '"'


def checked_list(data, key, count_key):
    records = entries(data, key)
    size = data.get(count_key)
    complete = type(size) is int and 0 <= size <= len(records)
    return records, complete


def date_agrees(hint, incoming):
    requested = release_date(hint)
    value = release_date(text(incoming))
    return not requested or bool(value and (value == requested or value.startswith(requested + "-")))


def possible_date(hint, incoming):
    value = release_date(text(incoming))
    return (not value or date_agrees(hint, incoming)
            or release_date(hint).startswith(value + "-"))


def placement_matches(query, disc, track):
    track_hint = first(query, "tracknumber").split("/", 1)[0].strip()
    disc_hint = first(query, "discnumber").split("/", 1)[0].strip()
    if disc_hint.isdecimal() and int(disc_hint) != disc:
        return False
    if track_hint.isdecimal():
        return int(track_hint) == track.get("position")
    return not track_hint or norm(track_hint) == norm(track.get("number"))


def placements(release, query, recording_id="", track_id=""):
    matches = []
    for medium in entries(release, "media"):
        disc = positive(medium.get("position"))
        for track in entries(medium, "tracks"):
            recording = as_dict(track.get("recording"))
            identifier = mbid(recording.get("id"))
            if not identifier or (recording_id and identifier != recording_id):
                continue
            if track_id:
                if mbid(track.get("id")) != track_id:
                    continue
            elif not placement_matches(query, disc, track):
                continue
            if not (recording_id or track_id):
                title, artists = first(query, "title"), query.fields.get("artist", ())
                recording_track = {**recording, **track}
                if (not record_matches(recording_track, title, artists)
                        or not duration_matches(query.duration_ms, track.get("length") or recording.get("length"))):
                    continue
            matches.append((disc, track, identifier))
    return matches


def isrcs(values):
    return {code for value in values if (code := isrc(value))}


class MusicBrainzProvider(MetadataProvider):
    name = "musicbrainz"

    def __init__(self, client):
        self.client = client

    def lookup(self, identifier, fields):
        return self.search(RecordingQuery("", {RECORDING_ID: (identifier,)}, {}, 0), fields)

    def get_recording(self, identifier, fields):
        includes = "artist-credits+isrcs"
        if fields & RELEASE_FIELDS:
            includes += "+releases+release-groups"
        if "genre" in fields:
            includes += "+genres"
        document = self.client.get("recording", identifier, inc=includes) or {}
        if document and mbid(document.get("id")) != identifier:
            raise ProviderError("MusicBrainz returned a different recording ID")
        return document

    def get_release(self, identifier):
        document = self.client.get("release", identifier, inc=RELEASE_INCLUDES) or {}
        if document and mbid(document.get("id")) != identifier:
            raise ProviderError("MusicBrainz returned a different release ID")
        return document

    def find_recording(self, query):
        title, artists = first(query, "title"), query.fields.get("artist", ())
        codes = isrcs(query.fields.get("isrc", ()))
        if codes:
            terms = " OR ".join(f"isrc:{code}" for code in sorted(codes))
        elif norm(title) and artists and all(map(norm, artists)):
            terms = f"recording:{phrase(title)} AND " + " AND ".join(f"artist:{phrase(name)}" for name in artists)
        else:
            return "", "missing", "need a MusicBrainz ID, an ISRC, or title and artist"
        page = self.client.get("recording", query=terms, limit=SEARCH_LIMIT) or {}
        records, complete = checked_list(page, "recordings", "count")
        candidates = {}
        for recording in records:
            if not (identifier := mbid(recording.get("id"))) or recording.get("video") is True:
                continue
            if codes and not (codes & isrcs(recording.get("isrcs") or ())):
                continue
            if record_matches(recording, title, artists, allow_missing=bool(codes)):
                candidates[identifier] = recording
        if not complete or len(candidates) > 1:
            return "", "ambiguous", "multiple candidates or an incomplete recording result set"
        if not candidates:
            return "", "missing", "no catalogue recording agrees with the local tags"
        identifier, recording = next(iter(candidates.items()))
        comment = norm(recording.get("disambiguation"))
        if not codes and (not duration_matches(query.duration_ms, recording.get("length"))
                          or (VERSION_MARKER.search(comment) and comment not in norm(title))):
            return "", "likely", "duration or version evidence is insufficient"
        return identifier, "exact", ""

    def explicit_release(self, ids):
        if release_id := ids.get(RELEASE_ID):
            return self.get_release(release_id), "missing"
        page = self.client.get("release", track=ids[TRACK_ID], inc=RELEASE_INCLUDES, limit=2) or {}
        releases, complete = checked_list(page, "releases", "release-count")
        if complete and len(releases) == 1 and mbid(releases[0].get("id")):
            return releases[0], "missing"
        return {}, "ambiguous" if releases or not complete else "missing"

    def inferred_release(self, recording, query, group_id):
        album = norm(first(query, "album"))
        if not (album or group_id):
            return {}, "unresolved"
        date_hint = first(query, "date") or first(query, "year")
        releases = entries(recording, "releases")
        candidates = [release for release in releases if mbid(release.get("id"))
                      and (not album or norm(release.get("title")) in {"", album})
                      and (not group_id or mbid(as_dict(release.get("release-group")).get("id")) in {"", group_id})
                      and possible_date(date_hint, release.get("date"))]
        if len(releases) >= 25 or len(candidates) > 1:
            return {}, "ambiguous"
        if not candidates:
            return {}, "unresolved"
        release = self.get_release(mbid(candidates[0]["id"]))
        if ((album and norm(release.get("title")) != album)
                or (group_id and mbid(as_dict(release.get("release-group")).get("id")) != group_id)
                or not date_agrees(date_hint, release.get("date"))):
            return {}, "unresolved"
        labels = {norm(as_dict(entry.get("label")).get("name")) for entry in entries(release, "label-info")}
        numbers = {norm(entry.get("catalog-number")) for entry in entries(release, "label-info")}
        if ((first(query, "label") and norm(first(query, "label")) not in labels)
                or (first(query, "catalognumber") and norm(first(query, "catalognumber")) not in numbers)):
            return {}, "unresolved"
        return release, "unresolved"

    def search(self, query, fields):
        ids = identifiers(query)
        identifier = ids.get(RECORDING_ID, "")
        release, candidates, release_status = {}, [], "unresolved"
        explicit = bool(ids.get(RELEASE_ID) or ids.get(TRACK_ID))
        if explicit:
            release, status = self.explicit_release(ids)
            if not release:
                return TrackMatch(status, details={"reason": "could not verify the specified release or track ID"})
            if ids.get(GROUP_ID) and mbid(as_dict(release.get("release-group")).get("id")) != ids[GROUP_ID]:
                return TrackMatch("ambiguous", details={"reason": "release and release group IDs conflict"})
            candidates = placements(release, query, identifier, ids.get(TRACK_ID, ""))
            found = {row[2] for row in candidates}
            if len(found) != 1:
                return TrackMatch("ambiguous" if found else "missing",
                                  details={"reason": "no unique recording on the specified release"})
            identifier = found.pop()
        elif not identifier:
            identifier, confidence, reason = self.find_recording(query)
            if not identifier:
                return TrackMatch(confidence, details={"reason": reason})

        want_releases = not explicit and (first(query, "album") or GROUP_ID in ids)
        recording = self.get_recording(identifier, fields if want_releases else fields - RELEASE_FIELDS)
        if not recording or recording.get("video") is True:
            return TrackMatch("missing", details={"reason": "recording unavailable"})
        codes = isrcs(recording.get("isrcs") or ())
        requested_codes = isrcs(query.fields.get("isrc", ()))
        if requested_codes and codes and not requested_codes & codes:
            return TrackMatch("likely", identifier, details={"reason": "the recording's ISRC disagrees"})
        if not explicit and RECORDING_ID not in ids:
            if (not record_matches(recording, first(query, "title"), query.fields.get("artist", ()),
                                   allow_missing=bool(requested_codes))
                    or (requested_codes and not requested_codes & codes)
                    or (not requested_codes and not duration_matches(query.duration_ms, recording.get("length")))):
                return TrackMatch("likely", identifier, details={"reason": "the recording lookup disagrees with search"})
        if not explicit and fields & RELEASE_FIELDS:
            release, release_status = self.inferred_release(recording, query, ids.get(GROUP_ID, ""))
            candidates = placements(release, query, identifier)
        if release and candidates:
            release_status = "exact"
        return self.result(recording, release if candidates else {}, candidates, fields, release_status,
                           (codes & requested_codes) if requested_codes else codes, first(query, "title"))

    def result(self, recording, release, candidates, fields, release_status, codes, local_title):
        identifier = mbid(recording["id"])
        artist, _ = credited(recording)
        title = text(recording.get("title"))
        values = {
            "artist": artist or None,
            "isrc": next(iter(codes)) if len(codes) == 1 else None,
            RECORDING_ID: identifier,
        }
        if not local_title or norm(local_title) == norm(title):
            values["title"] = title or None
        if "genre" in fields:
            genres = dict.fromkeys(text(item.get("name")) for item in entries(recording, "genres")
                                   if positive(item.get("count")) and text(item.get("name")))
            values["genre"] = tuple(genres) or None
        sources = {}
        details = {"recording_title": title, "recording_artist": artist,
                   "recording_length_ms": recording.get("length"), "release_status": release_status}
        if release:
            label_info = entries(release, "label-info")
            release_id = mbid(release.get("id"))
            release_values = {
                "album": text(release.get("title")), "albumartist": credited(release)[0],
                "date": text(release.get("date")), "year": text(release.get("date")),
                RELEASE_ID: release_id, GROUP_ID: mbid(as_dict(release.get("release-group")).get("id")),
                "label": tuple(dict.fromkeys(text(as_dict(item.get("label")).get("name")) for item in label_info
                                             if text(as_dict(item.get("label")).get("name")))),
                "catalognumber": tuple(dict.fromkeys(text(item.get("catalog-number")) for item in label_info
                                                     if text(item.get("catalog-number")))),
            }
            details.update(release_id=release_id, release_title=release_values["album"],
                           track_status="exact" if len(candidates) == 1 else "ambiguous")
            if len(candidates) == 1:
                disc, track, _ = candidates[0]
                track_id = mbid(track.get("id"))
                track_values = {"discnumber": str(disc) if disc else "",
                                "tracknumber": str(position) if (position := positive(track.get("position"))) else "",
                                TRACK_ID: track_id}
                sources.update(dict.fromkeys(track_values, track_id or release_id))
                values.update({key: value for key, value in track_values.items() if value})
                if track_title := text(track.get("title")):
                    values["title"] = track_title
                    sources["title"] = track_id or release_id
                if track_artist := credited(track)[0]:
                    values["artist"] = track_artist
                    sources["artist"] = track_id or release_id
            sources.update(dict.fromkeys(release_values, release_id))
            values.update({key: value for key, value in release_values.items() if value})
        return TrackMatch("exact", identifier, {key: values[key] for key in fields if key in values}, details, sources)
