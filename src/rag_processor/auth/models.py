"""Authentication models for Cloudflare Access.

Defines Pydantic models for JWT claims and user context.
"""

from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel, Field, field_validator

UTC = timezone.utc  # noqa: UP017


class CloudflareUser(BaseModel):
    """Authenticated user from Cloudflare Access.

    Attributes:
        email (str): User's email address from Cloudflare Access.
        user_id (str | None): Cloudflare user identifier (sub claim).
        groups (list[str]): List of group names the user belongs to.
        issued_at (datetime): When the token was issued.
        expires_at (datetime): When the token expires.
    """

    email: str = Field(..., description="User's email address")
    user_id: str | None = Field(None, description="Cloudflare user identifier")
    groups: list[str] = Field(default_factory=list, description="User's groups")
    issued_at: datetime = Field(..., description="Token issue time")
    expires_at: datetime = Field(..., description="Token expiration time")


class TokenClaims(BaseModel):
    """JWT claims structure from Cloudflare Access token.

    Follows Cloudflare Access JWT structure.
    See: https://developers.cloudflare.com/cloudflare-one/identity/authorization-cookie/validating-json/

    Only claims the gateway uses are declared; others are ignored. In particular
    ``custom`` holds whatever the identity provider sends (strings, lists,
    numbers), so validating it here could only lock out valid users.
    """

    # Standard JWT claims
    iss: str = Field(..., description="Issuer (Cloudflare team domain)")
    sub: str = Field(..., description="Subject (user identifier)")
    aud: list[str] | str = Field(..., description="Audience (application audience tag)")
    exp: int = Field(..., description="Expiration time (Unix timestamp)")
    iat: int = Field(..., description="Issued at (Unix timestamp)")
    nbf: int | None = Field(None, description="Not before (Unix timestamp)")

    # Cloudflare Access claims
    email: str = Field(..., description="User's email address")
    type: str | None = Field(None, description="Token type (app)")
    identity_nonce: str | None = Field(None, description="Identity nonce")

    # Group claims (from identity provider)
    groups: list[str] = Field(default_factory=list, description="User's groups")

    @field_validator("groups", mode="before")
    @classmethod
    def keep_group_names(cls, value: object) -> list[str]:
        """Keep the group names of a claim whose shape the gateway cannot control.

        Some identity providers send objects instead of names. Groups are shown to
        the user and grant nothing, so entries that are not names are dropped
        rather than failing the whole token.

        Args:
            value (object): The raw claim.

        Returns:
            list[str]: The entries that are strings.
        """
        if not isinstance(value, list):
            return []
        entries: list[object] = value
        return [entry for entry in entries if isinstance(entry, str)]

    def to_user(self) -> CloudflareUser:
        """Convert token claims to CloudflareUser model.

        Returns:
            CloudflareUser: CloudflareUser with extracted user information.
        """
        return CloudflareUser(
            email=self.email,
            user_id=self.sub,
            groups=self.groups,
            issued_at=datetime.fromtimestamp(self.iat, tz=UTC),
            expires_at=datetime.fromtimestamp(self.exp, tz=UTC),
        )
