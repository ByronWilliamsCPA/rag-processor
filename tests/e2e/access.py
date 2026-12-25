"""A local Cloudflare Access: signing keys and tokens for real token checking.

The gateway fetches its keys from `https://<team domain>/cdn-cgi/access/certs`,
and the team domain may not carry a port. So the gateway process is given this
server as its `HTTPS_PROXY` and a certificate authority to trust
(`SSL_CERT_FILE`). The gateway runs unchanged: it fetches the keys over TLS and
verifies signature, issuer, audience and expiry as it does in production.

The server only answers for the made-up team domain, so the gateway can reach
nothing else over HTTPS during the test.

# #ASSUME: External Resources: the gateway's HTTP client honours `HTTPS_PROXY`
# and `SSL_CERT_FILE` (httpx does while `trust_env` is on).
# #VERIFY: a client that stops doing so fails the test: no token verifies.
"""

from __future__ import annotations

import json
import socketserver
import ssl
import threading
import time
import uuid
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from jwt.algorithms import RSAAlgorithm

if TYPE_CHECKING:
    import socket
    from collections.abc import Generator
    from pathlib import Path

TEAM_DOMAIN = "team.e2e.test"
AUDIENCE = "e2e-audience-tag"
_KEY_ID = "e2e-key-1"


def _new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _read_head(connection: socket.socket) -> bytes:
    """Read one HTTP request without a body.

    Args:
        connection (socket.socket): Plain or TLS connection.

    Returns:
        bytes: Request line and headers, or less if the peer hung up.
    """
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = connection.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


def _certificates(directory: Path) -> tuple[Path, ssl.SSLContext]:
    """Create a throwaway CA and a server certificate for the team domain.

    Args:
        directory (Path): Where to write the files.

    Returns:
        tuple[Path, ssl.SSLContext]: CA certificate file and server TLS context.
    """
    now = datetime.now(tz=UTC)
    ca_key, server_key = _new_key(), _new_key()
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "rag e2e CA")])

    def builder(name: x509.Name, key: rsa.RSAPrivateKey) -> x509.CertificateBuilder:
        return (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(ca_name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                critical=False,
            )
        )

    def usage(*, ca: bool) -> x509.KeyUsage:
        return x509.KeyUsage(
            digital_signature=not ca,
            content_commitment=False,
            key_encipherment=not ca,
            data_encipherment=False,
            key_agreement=False,
            key_cert_sign=ca,
            crl_sign=ca,
            encipher_only=False,
            decipher_only=False,
        )

    ca_cert = (
        builder(ca_name, ca_key)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(usage(ca=True), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    server_cert = (
        builder(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, TEAM_DOMAIN)]),
            server_key,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(usage(ca=False), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(TEAM_DOMAIN)]), critical=False
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )

    pem = serialization.Encoding.PEM
    ca_file = directory / "ca.pem"
    ca_file.write_bytes(ca_cert.public_bytes(pem))
    chain_file = directory / "server.pem"
    chain_file.write_bytes(
        server_key.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        + server_cert.public_bytes(pem)
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(chain_file)
    return ca_file, context


class LocalAccess:
    """Issues tokens and serves the keys that verify them.

    Args:
        directory (Path): Where to write the certificates.
    """

    def __init__(self, directory: Path) -> None:
        self.ca_file, self.tls = _certificates(directory)
        self.proxy_url = ""
        self.key_requests = 0
        self._key = _new_key()
        self._user_ids: dict[str, str] = {}

    def jwks(self) -> bytes:
        """Return the key set in Cloudflare's format.

        Returns:
            bytes: JSON document with the public signing key.
        """
        key = json.loads(RSAAlgorithm.to_jwk(self._key.public_key()))
        key |= {"kid": _KEY_ID, "alg": "RS256", "use": "sig"}
        return json.dumps({"keys": [key]}).encode()

    def token(
        self, email: str, *, forged: bool = False, lifetime_seconds: int = 600
    ) -> str:
        """Sign an application token as Cloudflare Access does.

        Args:
            email (str): The user.
            forged (bool): Sign with a key the gateway does not know, under the
                real key ID.
            lifetime_seconds (int): How long the token stays valid.

        Returns:
            str: The token for `Cf-Access-Jwt-Assertion`.
        """
        now = int(time.time())
        claims = {
            "iss": f"https://{TEAM_DOMAIN}",
            "aud": [AUDIENCE],
            "sub": self._user_ids.setdefault(email, str(uuid.uuid4())),
            "email": email,
            "type": "app",
            "iat": now,
            "nbf": now,
            "exp": now + lifetime_seconds,
        }
        key = _new_key() if forged else self._key
        return jwt.encode(claims, key, algorithm="RS256", headers={"kid": _KEY_ID})


@contextmanager
def serve_access(directory: Path, port: int = 0) -> Generator[LocalAccess, None, None]:
    """Run the local Access on a loopback port while the block runs.

    Args:
        directory (Path): Where to write the certificates.
        port (int): Port to listen on, or 0 for any free one.

    Yields:
        LocalAccess: With `proxy_url` set.
    """
    access = LocalAccess(directory)

    class Proxy(socketserver.BaseRequestHandler):
        """Answers one CONNECT tunnel itself instead of forwarding it."""

        def handle(self) -> None:
            connection: socket.socket = self.request
            connection.settimeout(10)
            if not _read_head(connection).startswith(
                f"CONNECT {TEAM_DOMAIN}:443 ".encode()
            ):
                connection.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                return
            connection.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            # A client that rejects the certificate breaks the handshake; the
            # gateway logs why, which is where a failed test shows it.
            with (
                suppress(OSError),
                access.tls.wrap_socket(connection, server_side=True) as secure,
            ):
                found = _read_head(secure).startswith(b"GET /cdn-cgi/access/certs ")
                body = access.jwks() if found else b""
                access.key_requests += found
                secure.sendall(
                    f"HTTP/1.1 {'200 OK' if found else '404 Not Found'}\r\n"
                    "Content-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    "Connection: close\r\n\r\n".encode()
                    + body
                )

    with socketserver.ThreadingTCPServer(("127.0.0.1", port), Proxy) as server:
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        access.proxy_url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            yield access
        finally:
            server.shutdown()
            thread.join(10)
