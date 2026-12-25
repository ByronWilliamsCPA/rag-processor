"""Export the FastAPI OpenAPI schema to ``docs/api/openapi.json``.

Builds the FastAPI application and serializes ``app.openapi()`` to a formatted
JSON file. Does not start an HTTP server.

Authentication is enforced by ``CloudflareAuthMiddleware`` rather than by
FastAPI ``Security`` dependencies, so ``app.openapi()`` does not emit a
``components.securitySchemes`` block on its own. This script post-processes
the schema to add the Cloudflare Access JWT scheme and apply it to every
operation the middleware does not let through without a token.

Usage:
    uv run python scripts/export_openapi.py           # write the file
    uv run python scripts/export_openapi.py --check   # exit 1 if it is out of date
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_PATH = ROOT / "docs" / "api" / "openapi.json"

SECURITY_SCHEME_NAME = "CloudflareAccessJwt"


def _apply_security(
    schema: dict[str, object], is_public: Callable[[str], bool]
) -> None:
    """Inject the Cloudflare Access JWT security scheme into ``schema``.

    Args:
        schema (dict[str, object]): The OpenAPI document, changed in place.
        is_public (Callable[[str], bool]): Tells whether a path is reachable without
            a token.
    """
    components = schema.setdefault("components", {})
    if not isinstance(components, dict):
        return
    schemes = components.setdefault("securitySchemes", {})
    if isinstance(schemes, dict):
        schemes[SECURITY_SCHEME_NAME] = {
            "type": "apiKey",
            "in": "header",
            "name": "Cf-Access-Jwt-Assertion",
            "description": (
                "Cloudflare Access JWT assertion forwarded by the Cloudflare "
                "Access edge. Validated by CloudflareAuthMiddleware."
            ),
        }

    paths = schema.get("paths", {})
    if not isinstance(paths, dict):
        return
    for path, methods in paths.items():
        if not isinstance(methods, dict):
            continue
        public = is_public(str(path))
        for op in methods.values():
            if not isinstance(op, dict):
                continue
            if public:
                op.setdefault("security", [])
            else:
                op.setdefault("security", [{SECURITY_SCHEME_NAME: []}])


def build_schema() -> dict[str, object]:
    """Build the OpenAPI document from the current code.

    Returns:
        The document, including the security scheme.
    """
    # #CRITICAL: security: Disable Cloudflare auth + rate limiting so the app
    # object can be imported without secrets for offline OpenAPI export. These
    # defaults must NEVER be set in a runtime/production process.
    # #VERIFY: Confirm this script is only invoked from CI / local dev tooling.
    os.environ.setdefault("RAG_PROCESSOR_CLOUDFLARE_ENABLED", "false")
    os.environ.setdefault("RAG_PROCESSOR_RATE_LIMITING_ENABLED", "false")
    # The committed document must not depend on a developer's .env file.
    os.environ["RAG_PROCESSOR_ENV_FILE"] = ""

    # Import after the environment is configured.
    from rag_processor.auth.cloudflare import CloudflareAuthMiddleware
    from rag_processor.main import create_app

    app = create_app()
    schema = app.openapi()
    # Ask the middleware itself: a second list of public paths here could say
    # something different from what the running service does.
    middleware = CloudflareAuthMiddleware(app)
    _apply_security(schema, middleware._is_public_path)  # noqa: SLF001
    return schema


def main(argv: Sequence[str] | None = None) -> int:
    """Write the OpenAPI document, or check the committed one.

    Args:
        argv (Sequence[str] | None): Command-line arguments; ``sys.argv`` when
            omitted.

    Returns:
        Process exit code: 0 on success, 1 when ``--check`` finds a difference.

    Raises:
        OSError: If the document cannot be created or written.
    """
    parser = argparse.ArgumentParser(description="Export the OpenAPI document.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="compare with the committed document instead of writing it",
    )
    args = parser.parse_args(argv)

    schema = build_schema()
    expected = json.dumps(schema, indent=2) + "\n"

    if args.check:
        committed = OUTPUT_PATH.read_text() if OUTPUT_PATH.exists() else ""
        if committed == expected:
            return 0
        sys.stdout.writelines(
            difflib.unified_diff(
                committed.splitlines(keepends=True),
                expected.splitlines(keepends=True),
                fromfile=f"{OUTPUT_PATH.name} (committed)",
                tofile=f"{OUTPUT_PATH.name} (from the code)",
            )
        )
        sys.stdout.write(
            f"\n{OUTPUT_PATH} is out of date. "
            "Run: uv run python scripts/export_openapi.py\n"
        )
        return 1

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(expected)
    sys.stdout.write(f"Wrote OpenAPI schema to {OUTPUT_PATH}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
