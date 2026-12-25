"""The FIPS checker finds real uses of prohibited algorithms and nothing else."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.check_fips_compatibility import check_python_file

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _errors(tmp_path: Path, source: str) -> list[str]:
    path = tmp_path / "sample.py"
    path.write_text(source)
    return [i.message for i in check_python_file(path) if i.severity == "error"]


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("self._evict_oldest_if_over_cap()", id="des-inside-oldest"),
        pytest.param("router.includes(x)\ntree.nodes()", id="des-inside-words"),
        pytest.param("query.sort_desc(x)\nshow.add_description(x)", id="des-as-prefix"),
        pytest.param(
            "generator.set_seed(1)\nbatch.cast_column(x)", id="ordinary-words"
        ),
        pytest.param("import random\nrandom.seed(1)", id="seed-is-not-the-cipher"),
        pytest.param("import typing\ntyping.cast(int, x)", id="cast-is-not-cast5"),
        pytest.param(
            "from cryptography.hazmat.primitives.ciphers import modes\nmodes.CBC(iv)",
            id="des-inside-modes",
        ),
        pytest.param(
            "from cryptography.hazmat.primitives.ciphers import algorithms\n"
            "algorithms.AES(key)",
            id="approved-cipher",
        ),
        pytest.param(
            "import hashlib\nhashlib.md5(b'', usedforsecurity=False)",
            id="hash-not-for-security",
        ),
        pytest.param(
            "import hashlib\nhashlib.new('md5', b'', usedforsecurity=False)",
            id="named-hash-not-for-security",
        ),
        pytest.param("from .crypto import seed\nseed(1)", id="local-module"),
    ],
)
def test_harmless_code_is_not_reported(tmp_path: Path, source: str) -> None:
    """A prohibited name inside a longer word, or in another sense, is not a use."""
    path = tmp_path / "sample.py"
    path.write_text(source)

    assert check_python_file(path) == []


@pytest.mark.parametrize(
    ("source", "algorithm"),
    [
        ("from Crypto.Cipher import DES\nDES.new(key, 1)", "des"),
        ("from Crypto.Cipher import DES3 as triple\ntriple.new(key, 1)", "des3"),
        ("import Crypto.Cipher.ARC4\nCrypto.Cipher.ARC4.new(key)", "arc4"),
        (
            """
from cryptography.hazmat.primitives.ciphers import algorithms
algorithms.TripleDES(key)
""",
            "tripledes",
        ),
        (
            """
from cryptography.hazmat.primitives.ciphers.algorithms import SEED
SEED(key)
""",
            "seed",
        ),
        ("pyDes.triple_des(key)", "triple_des"),
        ("lib.EVP_des_ede3_cbc()", "des"),
        ("legacy.blowfish_encrypt(data)", "blowfish"),
        ("import hashlib\nhashlib.md5(b'x')", "md5"),
        ("from hashlib import md5\nmd5(b'x')", "md5"),
        ("import hashlib\nhashlib.new('md5')", "md5"),
        ("import hashlib\nhashlib.new(name='md5')", "md5"),
        ("from Crypto import Hash\nHash.new('md5')", "md5"),
        ("from Cryptodome import Cipher\nCipher.new('seed', key)", "seed"),
        ("import hmac\nhmac.new(key, message, digestmod='md5')", "md5"),
        (
            "from cryptography.hazmat.primitives import hashes\nhashes.MD5()",
            "md5",
        ),
    ],
)
def test_prohibited_algorithm_is_an_error(
    tmp_path: Path, source: str, algorithm: str
) -> None:
    """Each common way to reach a prohibited algorithm is one error."""
    errors = _errors(tmp_path, source)

    assert len(errors) == 1
    assert algorithm in errors[0].lower()


def test_application_code_has_no_errors() -> None:
    """The check passes on this repository, run the way CI runs it."""
    result = subprocess.run(
        [sys.executable, "scripts/check_fips_compatibility.py", "--include-tests"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout
