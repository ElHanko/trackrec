"""Native tags and atomic tag-only updates for TrackRec audio files."""

import base64
from dataclasses import dataclass
import math
import os
from pathlib import Path
import shutil
import stat
import tempfile

from mutagen import File, MutagenError
from mutagen import id3
from mutagen.flac import FLAC, Picture
from mutagen.mp3 import MP3
from mutagen.mp4 import AtomDataType, MP4, MP4Cover, MP4FreeForm
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis


FORMATS = {
    ".flac": (FLAC,), ".mp3": (MP3,), ".ogg": (OggVorbis, OggOpus),
    ".opus": (OggOpus,), ".m4a": (MP4,),
}
FREEFORM = "----:com.apple.iTunes:"
PICTURE_BLOCK = "metadata_block_picture"
FRONT = id3.PictureType.COVER_FRONT

# Vorbis comments use the field name. ID3 and MP4 have native slots where
# defined and format-specific storage for free-form text.
TEXT_FIELDS = {
    "title": ("TIT2", "\xa9nam"),
    "artist": ("TPE1", "\xa9ART"),
    "albumartist": ("TPE2", "aART"),
    "album": ("TALB", "\xa9alb"),
    "date": ("TDRC", "\xa9day"),
    "year": ("TDRC", "\xa9day"),
    "tracknumber": ("TRCK", "trkn"),
    "discnumber": ("TPOS", "disk"),
    "genre": ("TCON", "\xa9gen"),
    "isrc": ("TSRC", FREEFORM + "ISRC"),
    "label": ("TPUB", FREEFORM + "LABEL"),
    "catalognumber": ("TXXX:CATALOGNUMBER", FREEFORM + "CATALOGNUMBER"),
    "bpm": ("TBPM", "tmpo"),
    "initialkey": ("TKEY", FREEFORM + "initialkey"),
    "MUSICBRAINZ_TRACKID": ("UFID:http://musicbrainz.org", FREEFORM + "MusicBrainz Track Id"),
    "MUSICBRAINZ_ALBUMID": ("TXXX:MusicBrainz Album Id", FREEFORM + "MusicBrainz Album Id"),
    "MUSICBRAINZ_RELEASEGROUPID": ("TXXX:MusicBrainz Release Group Id", FREEFORM + "MusicBrainz Release Group Id"),
    "MUSICBRAINZ_RELEASETRACKID": ("TXXX:MusicBrainz Release Track Id", FREEFORM + "MusicBrainz Release Track Id"),
}


@dataclass(frozen=True)
class Cover:
    data: bytes
    mime: str

    def __post_init__(self):
        signatures = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}
        if self.mime not in signatures or not self.data.startswith(signatures[self.mime]):
            raise ValueError("cover must contain JPEG or PNG data")


def file_version(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def picture_block(value):
    try:
        return Picture(base64.b64decode(value, validate=True))
    except (ValueError, MutagenError):
        return None


class AudioTags:
    def __init__(self, path):
        self.path = Path(path)
        self.original = self.path.lstat()
        if not stat.S_ISREG(self.original.st_mode):
            raise ValueError("tagging requires a regular audio file")
        kind = FORMATS.get(self.path.suffix.lower())
        if not kind:
            raise ValueError("unsupported audio extension")
        self.audio = self.open_audio(self.path, kind)
        self.kind = type(self.audio)
        version = getattr(self.audio.tags, "version", ())
        self.id3_version = version[1] if version[:1] == (2,) else 4
        self.shared_date = self.kind in (MP3, MP4)

    @staticmethod
    def open_audio(path, kinds):
        if kinds == (MP3,):
            audio = MP3(path, translate=False)
        else:
            audio = File(path, options=kinds)
        if audio is None or audio.info.length <= 0 or audio.info.channels <= 0:
            raise ValueError("unsupported or unreadable audio stream")
        return audio

    def values(self, field: str) -> tuple[str, ...]:
        tags = self.audio.tags
        if not tags:
            return ()
        keys = TEXT_FIELDS.get(field)
        if self.kind is MP3:
            key = keys[0] if keys else "TXXX:" + field
            if key.startswith(("TXXX:", "UFID:")):
                descriptions = {field.casefold(), key.removeprefix("TXXX:").casefold()}
                values = [value for frame in tags.getall("TXXX")
                          if frame.desc.casefold() in descriptions for value in frame.text]
                if key.startswith("UFID:") and key in tags:
                    values.insert(0, tags[key].data.decode("ascii", "replace"))
            elif field in {"date", "year"} and self.id3_version == 3 and "TYER" in tags:
                year = str(tags["TYER"].text[0])
                day_month = str(tags["TDAT"].text[0]) if "TDAT" in tags else ""
                values = [f"{year}-{day_month[2:]}-{day_month[:2]}" if len(day_month) == 4 else year]
            else:
                frame = tags.get(key)
                values = frame.text if frame else []
        elif self.kind is MP4:
            key = keys[1] if keys else FREEFORM + field
            if key.startswith(FREEFORM):
                names = {key.casefold(), (FREEFORM + field).casefold()}
                values = [bytes(value).decode("utf-8", "replace") for name, entries in tags.items()
                          if name.casefold() in names for value in entries
                          if value.dataformat in (AtomDataType.UTF8, AtomDataType.IMPLICIT)]
            else:
                values = tags.get(key, [])
                if key in {"trkn", "disk"}:
                    values = [f"{number}/{total}" if total else str(number) for number, total in values if number]
        else:
            values = tags.get(field, [])
        if field == "year":
            values = [str(value)[:4] for value in values]
        return tuple(text for value in values if (text := str(value).strip()))

    def set_text(self, field: str, values: tuple[str, ...]):
        tags = self.audio.tags
        if tags is None:
            self.audio.add_tags()
            tags = self.audio.tags
        keys = TEXT_FIELDS.get(field)
        if self.kind is MP3:
            key = keys[0] if keys else "TXXX:" + field
            if key.startswith(("TXXX:", "UFID:")):
                description = key.removeprefix("TXXX:")
                for frame in tags.getall("TXXX"):
                    if frame.desc.casefold() in {description.casefold(), field.casefold()}:
                        del tags[frame.HashKey]
                if key.startswith("UFID:"):
                    tags.add(id3.UFID(owner=key.removeprefix("UFID:"), data=values[0].encode("ascii")))
                else:
                    tags.add(id3.TXXX(encoding=3, desc=description, text=list(values)))
            elif field in {"date", "year"} and self.id3_version == 3:
                parts = values[0].split("-")
                tags.add(id3.TYER(encoding=3, text=[parts[0]]))
                if field == "date":
                    if len(parts) == 3:
                        tags.add(id3.TDAT(encoding=3, text=[parts[2] + parts[1]]))
                    else:
                        tags.delall("TDAT")
            else:
                tags.add(id3.Frames[key](encoding=3, text=list(values)))
        elif self.kind is MP4:
            key = keys[1] if keys else FREEFORM + field
            if key.startswith(FREEFORM):
                names = {key.casefold(), (FREEFORM + field).casefold()}
                for existing in list(tags):
                    if existing.casefold() in names:
                        del tags[existing]
                tags[key] = [MP4FreeForm(value.encode("utf-8")) for value in values]
            elif key in {"trkn", "disk"}:
                number, _, total = values[0].partition("/")
                old_total = tags.get(key, [(0, 0)])[0][1]
                tags[key] = [(int(number), int(total) if total else old_total)]
            elif key == "tmpo":
                tags[key] = [int(values[0])]
            else:
                tags[key] = list(values)
        else:
            tags[field] = list(values)

    def has_cover(self) -> bool:
        if self.kind is FLAC:
            return bool(self.audio.pictures)
        tags = self.audio.tags
        if not tags:
            return False
        if self.kind is MP3:
            return bool(tags.getall("APIC"))
        if self.kind is MP4:
            return bool(tags.get("covr"))
        return bool(tags.get(PICTURE_BLOCK) or tags.get("coverart"))

    def set_cover(self, cover: Cover):
        if self.audio.tags is None:
            self.audio.add_tags()
        tags = self.audio.tags
        if self.kind is MP3:
            for frame in tags.getall("APIC"):
                if frame.type == FRONT:
                    del tags[frame.HashKey]
            desc = "Front cover"
            while "APIC:" + desc in tags:
                desc += " "
            tags.add(id3.APIC(encoding=3, mime=cover.mime, type=FRONT, desc=desc, data=cover.data))
        elif self.kind is MP4:
            kind = MP4Cover.FORMAT_PNG if cover.mime == "image/png" else MP4Cover.FORMAT_JPEG
            tags["covr"] = [MP4Cover(cover.data, imageformat=kind), *tags.get("covr", [])[1:]]
        else:
            picture = Picture()
            picture.type = FRONT
            picture.mime = cover.mime
            picture.data = cover.data
            if self.kind is FLAC:
                retained = [item for item in self.audio.pictures if item.type != FRONT]
                self.audio.clear_pictures()
                for item in [picture, *retained]:
                    self.audio.add_picture(item)
            else:
                retained = [value for value in tags.get(PICTURE_BLOCK, [])
                            if (existing := picture_block(value)) is None or existing.type != FRONT]
                encoded = base64.b64encode(picture.write()).decode("ascii")
                tags[PICTURE_BLOCK] = [encoded, *retained]

    def save(self):
        if self.kind is MP3 and self.id3_version not in (3, 4):
            raise ValueError("tag writing requires ID3v2.3 or ID3v2.4")
        if self.original.st_nlink != 1 or not os.access(self.path, os.W_OK):
            raise ValueError("tag writing requires a writable file without other hard links")
        self.check_version()
        fd, name = tempfile.mkstemp(prefix=".trackrec-tags-", suffix=".part", dir=self.path.parent)
        os.close(fd)
        staged = Path(name)
        try:
            shutil.copyfile(self.path, staged)
            if self.kind is MP3:
                self.audio.save(staged, v2_version=self.id3_version)
            else:
                self.audio.save(staged)
            before = self.audio.info
            after = self.open_audio(staged, (self.kind,)).info
            if (getattr(before, "sample_rate", None) != getattr(after, "sample_rate", None)
                    or before.channels != after.channels
                    or not math.isclose(before.length, after.length, rel_tol=0, abs_tol=0.01)
                    or getattr(before, "md5_signature", None) != getattr(after, "md5_signature", None)):
                raise ValueError("audio stream changed while saving tags")
            original = self.original
            stat_after = staged.stat()
            if (stat_after.st_uid, stat_after.st_gid) != (original.st_uid, original.st_gid):
                os.chown(staged, original.st_uid, original.st_gid)
            shutil.copystat(self.path, staged)
            self.check_version()
            os.replace(staged, self.path)
        finally:
            staged.unlink(missing_ok=True)

    def check_version(self):
        if file_version(self.path.lstat()) != file_version(self.original):
            raise ValueError("audio file changed during enrichment")
