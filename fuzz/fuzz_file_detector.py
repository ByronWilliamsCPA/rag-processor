#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025 Byron Williams <byron@williamscpa.dev>
# SPDX-License-Identifier: MIT
"""Fuzz harness for FileTypeDetector.

Tests the MIME type detection logic with random binary input to detect
crashes, hangs, and unexpected behavior in magic byte parsing.
"""

from __future__ import annotations

import sys

import atheris


def test_one_input(data: bytes) -> None:
    """Fuzz target for FileTypeDetector.detect_from_bytes().

    Args:
        data (bytes): Random byte sequence from the fuzzer.
    """
    # Import inside function to ensure proper coverage tracking
    from rag_processor.routing.detector import FileTypeDetector

    # Unknown content is a normal result, so every exception here is a finding.
    detector = FileTypeDetector()
    detector.detect_from_bytes(data)
    # The filename selects other code: the text rules and the extension fallback.
    detector.detect_from_bytes(data, filename="test.pdf")
    detector.detect_from_bytes(data, filename="test.txt")
    # Archives take a separate path through the ZIP member list.
    detector.detect_from_bytes(b"PK\x03\x04" + data, filename="test.docx")


def main() -> None:
    """Entry point for fuzzing."""
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
