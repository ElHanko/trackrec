#!/usr/bin/env python3
"""MusicBrainz entry point for trackrec enrich."""

import argparse
import json
import math
from pathlib import Path
import sys

from mutagen import MutagenError

from trackrec_config import expand_home, load_config
from trackrec_metadata import AuthenticationError, MetadataFile, ProviderError, RateLimited, audio_paths
from trackrec_musicbrainz import (
    MusicBrainzClient, MusicBrainzProvider, RECORDING_FIELDS, RECORDING_ID, RELEASE_FIELDS, identifiers,
)


def enrich(path, provider, requested, args):
    audio = MetadataFile(path)
    query = audio.query()
    known_id = identifiers(query).get(RECORDING_ID, "")
    pending = audio.pending(provider.name, known_id, requested, args.force)
    if not pending and not args.dump:
        if not args.quiet:
            print(f"[skip] Requested metadata already present or unavailable: {path}")
        return True

    match = provider.search(query, requested if args.dump else pending)
    if args.dump:
        print(json.dumps({"file": str(path), "confidence": match.confidence, "recording_id": match.identifier,
                          "fields": match.fields, **match.details}, ensure_ascii=False))
    if match.confidence != "exact":
        print(f"[{match.confidence}] {match.details.get('reason', 'recording could not be verified')} ({path})",
              file=sys.stderr)
        return False

    changed = audio.apply(provider.name, match, pending, write=args.write, force=args.force,
                          expected_identifier=known_id or None)
    if not args.quiet:
        release_status = match.details["release_status"]
        print(f"[exact] MusicBrainz recording {match.identifier}. Release {release_status}. File {path}")
        if match.details.get("track_status") == "ambiguous":
            print("Track position on this release is ambiguous.")
        if release_status != "exact":
            print("Recording fields only.")
        if not args.write:
            print(f"Dry-run. {changed} tag changes planned.")
        elif changed:
            print(f"Wrote {changed} tag(s).")
        else:
            print("No changes.")
    return True


def main():
    parser = argparse.ArgumentParser(prog="trackrec enrich --provider musicbrainz")
    parser.add_argument("paths", nargs="*", help="Audio files or directories (default: TRACKREC_OUTDIR)")
    parser.add_argument("--write", action="store_true", help="Write tags (default: dry-run)")
    parser.add_argument("--force", action="store_true", help="Replace requested tags when the match is exact")
    parser.add_argument("--set-genre", action="store_true", help="Include MusicBrainz community genres")
    parser.add_argument("--set-date", action="store_true", help="Include the exact release date (also the default)")
    parser.add_argument("--set-year", action="store_true", help="Include the year of an exact release")
    parser.add_argument("--dump", action="store_true", help="Print match and metadata as JSON per file")
    parser.add_argument("--quiet", action="store_true", help="Reduce progress messages")
    parser.add_argument("--max-retries", type=int, default=2, help="Retries per temporary request failure")
    parser.add_argument("--sleep", type=float, default=1.0, help="Seconds between MusicBrainz requests (minimum 1)")
    args = parser.parse_intermixed_args()
    if args.max_retries < 0 or not math.isfinite(args.sleep) or args.sleep < 0:
        parser.error("--max-retries and --sleep must be non-negative and finite")

    requested = (RECORDING_FIELDS | RELEASE_FIELDS) - {"genre", "year"}
    if args.set_genre:
        requested |= {"genre"}
    if args.set_year:
        requested |= {"year"}
    provider = MusicBrainzProvider(MusicBrainzClient(max_retries=args.max_retries, interval=args.sleep))
    ok = fail = 0
    try:
        paths = args.paths
        if not paths:
            config = load_config(Path.home() / ".config" / "trackrec" / "trackrec.conf")
            paths = [expand_home(config.get("TRACKREC_OUTDIR") or "~/recordings")]
        for path in audio_paths(paths):
            try:
                if enrich(path, provider, requested, args):
                    ok += 1
                else:
                    fail += 1
            except (OSError, ProviderError, MutagenError, ValueError, TypeError) as exc:
                fail += 1
                print(f"[err] {exc} ({path})", file=sys.stderr)
                if isinstance(exc, (AuthenticationError, RateLimited)):
                    break
    except (OSError, ValueError) as exc:
        print(f"[err] {exc}", file=sys.stderr)
        fail += 1
    if not ok and not fail:
        print("No supported audio files found.", file=sys.stderr)
        return 2
    if not args.quiet:
        print(f"Done: ok={ok} fail={fail}")
    return int(bool(fail))


if __name__ == "__main__":
    sys.exit(main())
