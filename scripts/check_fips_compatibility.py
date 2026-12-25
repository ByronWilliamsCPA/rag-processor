#!/usr/bin/env python3
"""Check code and dependencies for FIPS 140-2/140-3 compatibility issues.

This script detects common patterns and packages that may cause issues when
running on FIPS-enabled systems (like Ubuntu LTS with fips-updates).

FIPS mode restricts cryptographic algorithms to NIST-approved ones:
- Approved: AES, SHA-256/384/512, RSA (2048+), ECDSA, etc.
- Prohibited: MD5, SHA-1 (for signatures), DES, RC4, Blowfish, etc.

Usage:
    python scripts/check_fips_compatibility.py [--strict] [--fix-hints]

Exit codes:
    0: No FIPS compatibility issues found
    1: Issues found (or errors)
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

# Known FIPS-incompatible packages
FIPS_INCOMPATIBLE_PACKAGES: dict[str, str] = {
    "pycrypto": "Deprecated and not FIPS-compliant. Use 'pycryptodome' with FIPS mode.",
    "pycryptodome": "Use 'pycryptodomex' for FIPS compliance or ensure FIPS mode is enabled.",
    "m2crypto": "May use non-FIPS OpenSSL. Verify OpenSSL FIPS module is active.",
    "pyopenssl": "Depends on OpenSSL configuration. Ensure FIPS provider is enabled.",
    "paramiko": "Uses cryptography; ensure FIPS-compliant crypto backend.",
    "bcrypt": "bcrypt algorithm is not FIPS-approved. Use PBKDF2 or scrypt instead.",
    "passlib": "Some hashers (bcrypt, argon2) are not FIPS-approved.",
    "itsdangerous": "May use non-FIPS algorithms for signing. Verify configuration.",
}

# Packages that need verification but may be OK
FIPS_VERIFY_PACKAGES: dict[str, str] = {
    "cryptography": "Ensure version >= 3.4.6 and OpenSSL FIPS provider is enabled.",
    "pyca/cryptography": "Ensure version >= 3.4.6 and OpenSSL FIPS provider is enabled.",
    "requests": "Uses urllib3; TLS settings should use FIPS-compliant ciphers.",
    "urllib3": "Ensure TLS 1.2+ with FIPS-approved cipher suites.",
    "httpx": "Verify TLS configuration uses FIPS-approved algorithms.",
    "aiohttp": "Verify TLS configuration uses FIPS-approved algorithms.",
    "boto3": "AWS SDK; ensure FIPS endpoints are used for gov/compliance.",
    "azure-identity": "Azure SDK; ensure FIPS-compliant configuration.",
    "google-cloud-core": "GCP SDK; verify crypto configuration.",
    "jwt": "PyJWT; ensure RS256/ES256 algorithms (not HS256 with weak keys).",
    "pyjwt": "Ensure RS256/ES256 algorithms (not HS256 with weak keys).",
    "python-jose": "Verify algorithm configuration for FIPS compliance.",
}

# Non-FIPS approved hash algorithms
NON_FIPS_HASHES = {"md5", "md4", "sha1", "sha", "ripemd160"}

# Non-FIPS approved ciphers, as the crypto libraries name them (lowercase, without
# underscores)
NON_FIPS_CIPHERS = {
    "des",
    "des3",
    "3des",
    "tripledes",
    "rc2",
    "arc2",
    "rc4",
    "arc4",
    "rc5",
    "blowfish",
    "idea",
    "cast",
    "cast5",
    "cast128",
    "seed",
}

# These cipher names are also ordinary function names (random.seed, typing.cast), so
# they only count when they come from a crypto library.
AMBIGUOUS_CIPHERS = {"idea", "seed", "cast"}

# Top-level packages whose members are cryptographic algorithms
CRYPTO_LIBRARIES = {"crypto", "cryptodome", "cryptography"}


@dataclass
class FipsIssue:
    """Represents a FIPS compatibility issue."""

    file_path: Path
    line_number: int
    severity: str  # "error", "warning", "info"
    category: str  # "hash", "cipher", "package", "config"
    message: str
    fix_hint: str | None = None


def _find_algorithm(names: list[str], prohibited: set[str]) -> str | None:
    """Return the first name that is a prohibited algorithm.

    Compares whole names. Searching for "des" inside a name would also report
    ``evict_oldest`` and ``modes``.
    """
    return next((n for n in names if n.replace("_", "") in prohibited), None)


def _find_cipher(names: list[str], prohibited: set[str]) -> str | None:
    """Return the first prohibited cipher that is a name or a word in a name.

    Wrappers and bindings put the cipher among other words, as in
    ``EVP_des_ede3_cbc``. Words are only the parts between underscores, so
    ``oldest`` still does not count.
    """
    if whole := _find_algorithm(names, prohibited):
        return whole
    words = [w for name in names for w in name.split("_")]
    return _find_algorithm(words, prohibited - AMBIGUOUS_CIPHERS)


class FipsCodeVisitor(ast.NodeVisitor):
    """AST visitor to detect FIPS-incompatible code patterns."""

    def __init__(self, file_path: Path) -> None:
        self.file_path = file_path
        self.issues: list[FipsIssue] = []
        # Local name -> what it was imported as, e.g. "md5" -> ["hashlib", "md5"]
        self._imported: dict[str, list[str]] = {}

    def _add(
        self, node: ast.AST, severity: str, category: str, message: str, fix_hint: str
    ) -> None:
        """Record an issue at the position of ``node``."""
        self.issues.append(
            FipsIssue(
                file_path=self.file_path,
                line_number=getattr(node, "lineno", 0),
                severity=severity,
                category=category,
                message=message,
                fix_hint=fix_hint,
            )
        )

    def _full_name(self, node: ast.expr) -> list[str]:
        """Return the lowercase dotted name of an expression, imports resolved.

        With ``from Crypto.Cipher import DES as D``, ``D.new`` gives
        ``["crypto", "cipher", "des", "new"]``.
        """
        if isinstance(node, ast.Attribute):
            return [*self._full_name(node.value), node.attr.lower()]
        if isinstance(node, ast.Name):
            return self._imported.get(node.id, [node.id.lower()])
        # The result of a call, an index, ...: its origin is unknown.
        return [""]

    def visit_Call(self, node: ast.Call) -> None:
        """Visit function calls to detect crypto usage."""
        full_name = self._full_name(node.func)
        library, function = full_name[0], full_name[-1]
        # The algorithm of a new() call may be given by position or by name.
        named = [
            *node.args,
            *(k.value for k in node.keywords if k.arg in {"name", "digestmod"}),
        ]
        requested = {
            arg.value.lower()
            for arg in named
            if function == "new"
            and isinstance(arg, ast.Constant)
            and isinstance(arg.value, str)
        }

        if library == "hashlib":
            self._check_hashlib(node, function, requested)
        else:
            self._check_call(node, full_name, requested)

        self.generic_visit(node)

    def _check_call(
        self, node: ast.Call, full_name: list[str], requested: set[str]
    ) -> None:
        """Check a call that does not go through ``hashlib``.

        Inside a crypto library every part of the name is an algorithm name.
        Elsewhere only the function itself counts, and not if its name has an
        ordinary meaning too.
        """
        hash_name = None
        if full_name[0] in CRYPTO_LIBRARIES:
            cipher = _find_cipher(full_name, NON_FIPS_CIPHERS)
            hash_name = _find_algorithm(full_name, NON_FIPS_HASHES)
        else:
            cipher = _find_cipher(full_name[-1:], NON_FIPS_CIPHERS - AMBIGUOUS_CIPHERS)

        if cipher:
            self._report_cipher(node, cipher)
            return

        # An algorithm may also be passed to new() as a string.
        named = [hash_name] if hash_name else sorted(requested)
        for algorithm in named:
            if algorithm in NON_FIPS_HASHES | NON_FIPS_CIPHERS:
                self._add(
                    node,
                    "error",
                    "cipher" if algorithm in NON_FIPS_CIPHERS else "hash",
                    f"Non-FIPS algorithm: {algorithm}",
                    "Use FIPS-approved algorithms (AES, SHA-256, etc.)",
                )

    def _check_hashlib(
        self, node: ast.Call, function: str, requested: set[str]
    ) -> None:
        """Check ``hashlib.md5(...)`` and ``hashlib.new("md5", ...)``."""
        not_for_security = any(
            keyword.arg == "usedforsecurity"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value is False
            for keyword in node.keywords
        )
        if not_for_security:
            return

        for algorithm in sorted(({function} | requested) & NON_FIPS_HASHES):
            by_name = function == "new"
            severity = "error" if by_name or algorithm in {"md5", "md4"} else "warning"
            self._add(
                node,
                severity,
                "hash",
                f"hashlib {algorithm} is not FIPS-approved",
                "Add usedforsecurity=False if not used for security, "
                "otherwise use hashlib.sha256()",
            )

    def _report_cipher(self, node: ast.Call, cipher: str) -> None:
        """Report the use of a prohibited cipher."""
        self._add(
            node,
            "error",
            "cipher",
            f"Non-FIPS cipher detected: {cipher}",
            "Use AES or another FIPS-approved algorithm",
        )

    def visit_Import(self, node: ast.Import) -> None:
        """Remember imported names and check for prohibited modules."""
        for alias in node.names:
            parts = alias.name.lower().split(".")
            if alias.asname:
                self._imported[alias.asname] = parts
            else:
                # `import a.b` binds only `a`.
                self._imported[alias.name.split(".")[0]] = parts[:1]
            self._check_import(node, alias.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Remember imported names and check for prohibited modules."""
        for alias in node.names:
            name = f"{node.module or ''}.{alias.name}"
            if node.level:
                # A relative import is this project's own module, even one that
                # is called "crypto".
                name = f".{name}"
            self._imported[alias.asname or alias.name] = name.lower().split(".")
            self._check_import(node, name)

    def _check_import(self, node: ast.Import | ast.ImportFrom, name: str) -> None:
        """Warn about importing a prohibited cipher from a crypto library."""
        parts = name.lower().split(".")
        if parts[0] in CRYPTO_LIBRARIES and _find_algorithm(parts, NON_FIPS_CIPHERS):
            self._add(
                node,
                "warning",
                "cipher",
                f"Import of potentially non-FIPS module: {name}",
                "Verify this module uses FIPS-approved algorithms",
            )


def check_python_file(file_path: Path) -> list[FipsIssue]:
    """Check a Python file for FIPS compatibility issues."""
    issues: list[FipsIssue] = []

    try:
        content = file_path.read_text(encoding="utf-8")
        tree = ast.parse(content, filename=str(file_path))

        visitor = FipsCodeVisitor(file_path)
        visitor.visit(tree)
        issues.extend(visitor.issues)

    except SyntaxError as e:
        issues.append(
            FipsIssue(
                file_path=file_path,
                line_number=e.lineno or 0,
                severity="warning",
                category="parse",
                message=f"Could not parse file: {e.msg}",
            )
        )
    except Exception as e:
        issues.append(
            FipsIssue(
                file_path=file_path,
                line_number=0,
                severity="warning",
                category="parse",
                message=f"Error reading file: {e}",
            )
        )

    return issues


def check_pyproject_toml(file_path: Path) -> list[FipsIssue]:
    """Check pyproject.toml for FIPS-incompatible dependencies."""
    issues: list[FipsIssue] = []

    if not file_path.exists():
        return issues

    try:
        content = file_path.read_text(encoding="utf-8")

        # Check for incompatible packages
        for package, message in FIPS_INCOMPATIBLE_PACKAGES.items():
            # Match package in dependencies (various formats)
            patterns = [
                rf'"{package}["\s\[<>=]',
                rf"'{package}['\s\[<>=]",
                rf"^{package}\s*[<>=\[]",
            ]
            for pattern in patterns:
                matches = list(
                    re.finditer(pattern, content, re.MULTILINE | re.IGNORECASE)
                )
                for match in matches:
                    line_num = content[: match.start()].count("\n") + 1
                    issues.append(
                        FipsIssue(
                            file_path=file_path,
                            line_number=line_num,
                            severity="error",
                            category="package",
                            message=f"FIPS-incompatible package: {package}",
                            fix_hint=message,
                        )
                    )

        # Check for packages that need verification
        for package, message in FIPS_VERIFY_PACKAGES.items():
            patterns = [
                rf'"{package}["\s\[<>=]',
                rf"'{package}['\s\[<>=]",
            ]
            for pattern in patterns:
                matches = list(
                    re.finditer(pattern, content, re.MULTILINE | re.IGNORECASE)
                )
                for match in matches:
                    line_num = content[: match.start()].count("\n") + 1
                    issues.append(
                        FipsIssue(
                            file_path=file_path,
                            line_number=line_num,
                            severity="info",
                            category="package",
                            message=f"Package may need FIPS verification: {package}",
                            fix_hint=message,
                        )
                    )

    except Exception as e:
        issues.append(
            FipsIssue(
                file_path=file_path,
                line_number=0,
                severity="warning",
                category="parse",
                message=f"Error reading pyproject.toml: {e}",
            )
        )

    return issues


def check_requirements_file(file_path: Path) -> list[FipsIssue]:
    """Check requirements.txt for FIPS-incompatible dependencies."""
    issues: list[FipsIssue] = []

    if not file_path.exists():
        return issues

    try:
        lines = file_path.read_text(encoding="utf-8").splitlines()

        for line_num, line in enumerate(lines, start=1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue

            # Extract package name (handle various formats)
            package = re.split(r"[<>=\[\s#]", line)[0].lower()

            if package in FIPS_INCOMPATIBLE_PACKAGES:
                issues.append(
                    FipsIssue(
                        file_path=file_path,
                        line_number=line_num,
                        severity="error",
                        category="package",
                        message=f"FIPS-incompatible package: {package}",
                        fix_hint=FIPS_INCOMPATIBLE_PACKAGES[package],
                    )
                )
            elif package in FIPS_VERIFY_PACKAGES:
                issues.append(
                    FipsIssue(
                        file_path=file_path,
                        line_number=line_num,
                        severity="info",
                        category="package",
                        message=f"Package may need FIPS verification: {package}",
                        fix_hint=FIPS_VERIFY_PACKAGES[package],
                    )
                )

    except Exception as e:
        issues.append(
            FipsIssue(
                file_path=file_path,
                line_number=0,
                severity="warning",
                category="parse",
                message=f"Error reading requirements file: {e}",
            )
        )

    return issues


def find_python_files(directories: list[Path]) -> Iterator[Path]:
    """Find all Python files in the given directories."""
    for directory in directories:
        if directory.exists():
            yield from directory.rglob("*.py")


def print_issue(issue: FipsIssue, show_hints: bool = False) -> None:
    """Print a FIPS issue with formatting."""
    severity_symbols = {"error": "✗", "warning": "⚠", "info": "i"}
    severity_colors = {"error": "\033[91m", "warning": "\033[93m", "info": "\033[94m"}
    reset = "\033[0m"

    symbol = severity_symbols.get(issue.severity, "?")
    color = severity_colors.get(issue.severity, "")

    location = (
        f"{issue.file_path}:{issue.line_number}"
        if issue.line_number
        else str(issue.file_path)
    )
    print(f"{color}{symbol}{reset} [{issue.severity.upper()}] {location}")
    print(f"  {issue.message}")

    if show_hints and issue.fix_hint:
        print(f"  💡 {issue.fix_hint}")
    print()


def main() -> int:
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description="Check for FIPS 140-2/140-3 compatibility issues",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s                    # Check src/ directory
  %(prog)s --strict           # Treat warnings as errors
  %(prog)s --fix-hints        # Show fix suggestions
  %(prog)s --include-tests    # Also check test files
        """,
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Treat warnings as errors (exit 1 on warnings)",
    )
    parser.add_argument(
        "--fix-hints",
        action="store_true",
        help="Show fix hints for each issue",
    )
    parser.add_argument(
        "--src-dir",
        type=Path,
        default=Path("src"),
        help="Source directory to check (default: src)",
    )
    parser.add_argument(
        "--include-tests",
        action="store_true",
        help="Also check test files",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output results as JSON",
    )
    args = parser.parse_args()

    all_issues: list[FipsIssue] = []

    # Check Python source files
    dirs_to_check = [args.src_dir]
    if args.include_tests:
        dirs_to_check.append(Path("tests"))

    for file_path in find_python_files(dirs_to_check):
        if "__pycache__" in str(file_path):
            continue
        all_issues.extend(check_python_file(file_path))

    # Check dependency files
    all_issues.extend(check_pyproject_toml(Path("pyproject.toml")))
    all_issues.extend(check_requirements_file(Path("requirements.txt")))
    all_issues.extend(check_requirements_file(Path("requirements-dev.txt")))

    # Filter and count by severity
    errors = [i for i in all_issues if i.severity == "error"]
    warnings = [i for i in all_issues if i.severity == "warning"]
    infos = [i for i in all_issues if i.severity == "info"]

    if args.json:
        import json

        output = {
            "summary": {
                "errors": len(errors),
                "warnings": len(warnings),
                "info": len(infos),
            },
            "issues": [
                {
                    "file": str(i.file_path),
                    "line": i.line_number,
                    "severity": i.severity,
                    "category": i.category,
                    "message": i.message,
                    "fix_hint": i.fix_hint,
                }
                for i in all_issues
            ],
        }
        print(json.dumps(output, indent=2))
    else:
        print("=" * 60)
        print("FIPS 140-2/140-3 Compatibility Check")
        print("=" * 60)
        print()

        if all_issues:
            # Print errors first, then warnings, then info
            for issue in errors + warnings + infos:
                print_issue(issue, show_hints=args.fix_hints)
        else:
            print("✓ No FIPS compatibility issues found")
            print()

        # Summary
        print("-" * 60)
        print(
            f"Summary: {len(errors)} error(s), {len(warnings)} warning(s), {len(infos)} info"
        )
        print()

        if errors:
            print("FIPS Compliance: ❌ FAILED")
            print("  Address errors before deploying to FIPS-enabled systems.")
        elif warnings:
            print("FIPS Compliance: ⚠️  NEEDS REVIEW")
            print("  Review warnings for potential FIPS issues.")
        else:
            print("FIPS Compliance: ✅ PASSED")

    # Determine exit code
    if errors:
        return 1
    if args.strict and warnings:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
