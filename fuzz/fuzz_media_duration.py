#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Byron Williams <byron@williamscpa.dev>
# SPDX-License-Identifier: MIT
"""Fuzz harness for the reader of recording lengths.

The reader parses headers of WAV, FLAC, MP3, Ogg, MP4 and WebM files from
untrusted uploads. Whatever the bytes, it must answer with a length or None.
"""

from __future__ import annotations

import io
import sys

import atheris

# Instrumented, so that coverage guides the fuzzer in a plain local run too.
with atheris.instrument_imports(include=["rag_processor.routing.media_duration"]):
    from rag_processor.routing.media_duration import measure_duration

# One signature per parser, so that the fuzzer gets past each of them quickly.
_PREFIXES = (
    b"",
    b"RIFF\x00\x00\x00\x00WAVE",
    b"fLaC",
    b"OggS\x00\x02",
    b"\x1a\x45\xdf\xa3",
    b"\x00\x00\x00\x10ftypisom\x00\x00\x00\x00",
    b"\xff\xfb\x90\x00",
    b"ID3\x04\x00\x00\x00\x00\x00\x00",
)


def test_one_input(data: bytes) -> None:
    """Fuzz target for measure_duration().

    Args:
        data (bytes): Random byte sequence from the fuzzer.
    """
    # `read_duration` would swallow a bug, so the parsers are called without it.
    for prefix in _PREFIXES:
        content = prefix + data
        measure_duration(io.BytesIO(content), len(content))


def main() -> None:
    """Entry point for fuzzing."""
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
