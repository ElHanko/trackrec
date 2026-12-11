#!/usr/bin/env python3
"""Offline compatibility entry point for the retired Spotify Web API adapter."""

import sys


if __name__ == "__main__":
    print("Spotify Web API enrichment is deprecated and disabled.", file=sys.stderr)
    sys.exit(3)
