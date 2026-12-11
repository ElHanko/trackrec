"""Provider-neutral matching, field selection and provenance."""

from dataclasses import dataclass, field
from datetime import date
from email.utils import parsedate_to_datetime
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Literal, Mapping, Protocol

from trackrec_identity import SOURCE_URL_TAG, SPOTIFY_URL_TAG, spotify_track_id
from trackrec_tags import AudioTags, Cover, FORMATS, TEXT_FIELDS


PROVENANCE_TAG = "TRACKREC_METADATA"
TagValue = str | tuple[str, ...] | Cover


@dataclass(frozen=True)
class RecordingQuery:
    source_url: str
    fields: Mapping[str, tuple[str, ...]]
    provider_ids: Mapping[str, str]
    duration_ms: int


@dataclass(frozen=True)
class TrackMatch:
    confidence: Literal["exact", "likely", "ambiguous", "missing"]
    identifier: str = ""
    # Omitted fields are unknown. None marks a field explicitly unavailable.
    fields: Mapping[str, TagValue | None] = field(default_factory=dict)
    details: Mapping[str, object] = field(default_factory=dict)
    field_sources: Mapping[str, str] = field(default_factory=dict)


class MetadataProvider(Protocol):
    name: str

    def lookup(self, identifier: str, fields: frozenset[str]) -> TrackMatch: ...

    def search(self, query: RecordingQuery, fields: frozenset[str]) -> TrackMatch: ...


class ProviderError(RuntimeError):
    pass


class AuthenticationError(ProviderError):
    pass


class TemporaryProviderError(ProviderError):
    pass


class RateLimited(TemporaryProviderError):
    def __init__(self, retry_after: float):
        self.retry_after = retry_after
        super().__init__(f"provider rate limit (retry after {retry_after:.1f}s)")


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


def release_date(value: str) -> str:
    if re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}(?:-[0-9]{2})?)?", value):
        try:
            date.fromisoformat(value + {4: "-01-01", 7: "-01", 10: ""}[len(value)])
        except ValueError:
            return ""
        return value
    return ""


class MetadataFile:
    def __init__(self, path):
        self.tags = AudioTags(path)
        provenance = self.tags.values(PROVENANCE_TAG)
        try:
            state = json.loads(provenance[0]) if provenance else {}
            self.written = state.get("fields", {})
            self.providers = state.get("providers", {})
            if (not isinstance(self.written, dict) or not isinstance(self.providers, dict)
                    or not all(isinstance(record, dict) and isinstance(record.get("id"), str)
                               and isinstance(record.get("unavailable"), list)
                               and all(isinstance(key, str) for key in record["unavailable"])
                               for record in self.providers.values())):
                raise ValueError
        except (AttributeError, ValueError):
            raise ValueError("invalid TrackRec metadata provenance") from None

    def query(self) -> RecordingQuery:
        urls = self.tags.values(SOURCE_URL_TAG)
        if not urls:
            urls = (*self.tags.values(SPOTIFY_URL_TAG), *self.tags.values("SPOTIFYURL"),
                    *self.tags.values("TXXX:SPOTIFY_URL"))
        if len(set(urls)) > 1:
            spotify_ids = {spotify_track_id(url) for url in urls}
            if len(spotify_ids) != 1 or None in spotify_ids:
                raise ValueError("conflicting recording source URLs")
        fields = {key: values for key in TEXT_FIELDS if (values := self.tags.values(key))}
        return RecordingQuery(
            urls[0] if urls else "",
            fields,
            {name: record["id"] for name, record in self.providers.items()},
            round(self.tags.audio.info.length * 1000),
        )

    def unavailable(self, provider: str, identifier: str) -> set[str]:
        record = self.providers.get(provider, {})
        return set(record.get("unavailable", [])) if record.get("id") == identifier else set()

    def pending(self, provider: str, identifier: str, fields: frozenset[str], force=False) -> frozenset[str]:
        if force:
            return fields
        unavailable = self.unavailable(provider, identifier)
        return frozenset(key for key in fields - unavailable if not self.has_value(key))

    def has_value(self, key: str) -> bool:
        if key == "cover":
            return self.tags.has_cover()
        values = self.tags.values(key)
        if (key == "date" and self.tags.shared_date and values and len(values[0]) == 4
                and "year" in self.written and "date" not in self.written):
            # A previous --set-year used the same slot. A later date request
            # can fill in further precision while retaining the year.
            return False
        return bool(values)

    def text(self, key: str, value: TagValue) -> tuple[str, ...]:
        items = (value,) if isinstance(value, str) else value
        if not isinstance(items, tuple):
            raise ValueError(f"{key} requires text")
        values = tuple(item.strip() for item in items if item.strip())
        if not values:
            return ()
        if key in {"date", "year"}:
            day = release_date(values[0])
            if not day:
                return ()
            if key == "year" or (self.tags.id3_version == 3 and len(day) == 7):
                day = day[:4]
            return (day,)
        if key in {"tracknumber", "discnumber"}:
            if not re.fullmatch(r"[1-9][0-9]{0,4}(?:/[0-9]{1,5})?", values[0]):
                return ()
            if any(int(number) > 65535 for number in values[0].split("/")):
                return ()
            return values[:1]
        if key == "bpm":
            try:
                bpm = float(values[0])
            except ValueError:
                return ()
            if not math.isfinite(bpm) or not 1 <= bpm <= 65535:
                return ()
            return (str(round(bpm)),) if self.tags.shared_date else values[:1]
        return values

    def apply(self, provider: str, match: TrackMatch, requested: frozenset[str], *,
              write=False, force=False, expected_identifier=None) -> int:
        if (match.confidence != "exact" or not match.identifier
                or (expected_identifier is not None and match.identifier != expected_identifier)):
            raise ProviderError(f"no exact match for this recording ({match.confidence})")
        if not re.fullmatch(r"[a-z][a-z0-9_]*", provider):
            raise ValueError("invalid metadata provider name")

        unavailable = self.unavailable(provider, match.identifier)
        changes = {}
        for key in sorted(requested & match.fields.keys()):
            custom = key.startswith(provider.upper() + "_") and re.fullmatch(r"[A-Z0-9_]+", key)
            if key != "cover" and key not in TEXT_FIELDS and not custom:
                raise ValueError(f"unsupported metadata field: {key}")
            value = match.fields[key]
            if value is None:
                unavailable.add(key)
                continue
            if key == "cover":
                if not isinstance(value, Cover):
                    raise ValueError("cover requires image data")
                unavailable.discard(key)
                if force or not self.tags.has_cover():
                    changes[key] = value
                continue
            values = self.text(key, value)
            if not values:
                unavailable.add(key)
                continue
            current = self.tags.values(key)
            refines_date = key == "date" and len(current) == 1 and values[0].startswith(current[0] + "-")
            unavailable.discard(key)
            if values != current and (force or not current or refines_date):
                changes[key] = values
            elif key == "date" and not self.has_value(key):
                unavailable.add(key)

        if self.tags.shared_date:
            dates = self.tags.values("date")
            if "date" in changes or any(len(value) > 4 for value in dates):
                changes.pop("year", None)
        fields = {**self.written, **{key: [provider, match.field_sources.get(key, match.identifier)]
                                   for key in changes}}
        if self.tags.shared_date and "date" in changes:
            fields.pop("year", None)
        providers = self.providers
        if changes or unavailable != self.unavailable(provider, match.identifier):
            providers = {**providers, provider: {"id": match.identifier, "unavailable": sorted(unavailable)}}
        provenance_changed = fields != self.written or providers != self.providers
        if write and (changes or provenance_changed):
            for key, value in changes.items():
                if isinstance(value, Cover):
                    self.tags.set_cover(value)
                else:
                    self.tags.set_text(key, value)
            self.tags.set_text(PROVENANCE_TAG, (json.dumps({"fields": fields, "providers": providers},
                                                         ensure_ascii=False, sort_keys=True),))
            self.tags.save()
            self.written, self.providers = fields, providers
        return len(changes) + int(provenance_changed)
