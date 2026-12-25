#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025 Byron Williams <byron@williamscpa.dev>
# SPDX-License-Identifier: MIT
"""Fuzz harness for JWT token parsing.

Tests JWT header parsing and validation logic with random string input
to detect crashes, hangs, and security vulnerabilities.
"""

from __future__ import annotations

import contextlib
import sys

import atheris

# Instrument jwt library for better coverage
with atheris.instrument_imports():
    import jwt


def test_one_input(data: bytes) -> None:
    """Fuzz target for JWT parsing functions.

    Args:
        data (bytes): Random byte sequence from the fuzzer.
    """
    # The application handles InvalidTokenError as "not logged in". Anything else is
    # a finding.
    token_str = data.decode("utf-8", errors="replace")

    # Test jwt.get_unverified_header - used in cloudflare.py
    with contextlib.suppress(jwt.InvalidTokenError):
        jwt.get_unverified_header(token_str)

    # Test jwt.decode without verification (header parsing)
    with contextlib.suppress(jwt.InvalidTokenError):
        jwt.decode(
            token_str,
            options={
                "verify_signature": False,
                "verify_exp": False,
                "verify_aud": False,
            },
        )

    # Test with bytes directly
    with contextlib.suppress(jwt.InvalidTokenError):
        jwt.get_unverified_header(data)


def main() -> None:
    """Entry point for fuzzing."""
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
