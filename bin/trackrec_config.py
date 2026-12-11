"""Read and update the private TrackRec assignment files as data."""

import os
from pathlib import Path
import re
import shlex
import sys
import tempfile


ASSIGNMENT = re.compile(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)")
CONFIG_KEY = re.compile(r"TRACKREC_[A-Z0-9_]+")
CREDENTIALS = {"SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET"}
PATH_KEYS = {"TRACKREC_OUTDIR", "TRACKREC_STEM_CMD", "TRACKREC_STEM_REMOTE_BASE"}


def expand_home(value):
    for prefix in ("~", "$HOME", "${HOME}"):
        if value == prefix or value.startswith(prefix + "/"):
            return str(Path.home()) + value[len(prefix):]
    return value


def config_lines(path):
    try:
        return path.read_text(encoding="utf-8").removesuffix("\n").split("\n")
    except FileNotFoundError:
        return []


def assignments(path, lines, credentials=False):
    for number, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        pair = ASSIGNMENT.fullmatch(line)
        if not pair:
            if not credentials and re.match(r"(?:export\s+)?TRACKREC_", line):
                raise ValueError(f"{path}:{number}: expected KEY=value")
            continue
        key, value = pair.groups()
        if not (key in CREDENTIALS if credentials else CONFIG_KEY.fullmatch(key)):
            continue
        try:
            lexer = shlex.shlex(value, posix=True)
            lexer.whitespace_split = True
            lexer.commenters = ""
            value = lexer.get_token() or ""
            tail = lexer.instream.read().lstrip()
            if (tail and not tail.startswith("#")) or "\0" in value:
                raise ValueError
        except ValueError:
            raise ValueError(f"{path}:{number}: invalid value for {key}; quote values containing spaces") from None
        yield number - 1, key, value


def load_config(path, credentials=False):
    return {key: value for _, key, value in assignments(path, config_lines(path), credentials)}


def save_config(path, updates):
    lines = config_lines(path)
    existing = {key: (number, value) for number, key, value in assignments(path, lines)}
    for key, value in updates.items():
        if not CONFIG_KEY.fullmatch(key) or any(c in value for c in "\r\n\0"):
            raise ValueError(f"cannot save a multiline value or invalid key: {key}")
        line = f"{key}={shlex.quote(value)}"
        if key in existing:
            number, previous = existing[key]
            if previous != value:
                lines[number] = line
        else:
            lines.append(line)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"cannot replace a symbolic link: {path}")
    fd, temporary = tempfile.mkstemp(prefix=".trackrec-conf-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write("\n".join(lines) + "\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


if __name__ == "__main__":
    action, filename, *options = sys.argv[1:]
    path = Path(filename)
    try:
        if action == "write":
            save_config(path, dict(option.split("=", 1) for option in options))
        else:
            for key, value in load_config(path, credentials=action == "credentials").items():
                print(key + "=" + (expand_home(value) if key in PATH_KEYS else value))
    except (OSError, ValueError) as exc:
        print(f"trackrec config: {exc}", file=sys.stderr)
        sys.exit(2)
