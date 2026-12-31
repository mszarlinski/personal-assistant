"""Signed tokens. The user in a token is the only way to choose whose permissions apply."""

from datetime import UTC, datetime, timedelta

import jwt


class InvalidToken(Exception):
    """The token is missing, malformed, expired, altered or signed with another secret."""


def issue(secret: str, user_id: str, hours: int = 12) -> str:
    if not secret or not user_id:
        raise ValueError("the secret and the user are required")
    now = datetime.now(UTC)
    claims = {"sub": user_id, "iat": now, "exp": now + timedelta(hours=hours)}
    return jwt.encode(claims, secret, algorithm="HS256")


def verify(secret: str, token: str) -> str:
    """The user ID in a valid token. Every failure raises the same error, with the same message."""
    if not secret:
        raise ValueError("the secret is required")
    try:
        claims = jwt.decode(
            token, secret, algorithms=["HS256"], options={"require": ["sub", "exp"]}
        )
        user_id = claims["sub"]
    except (jwt.PyJWTError, KeyError, TypeError, ValueError):  # the caller learns nothing more
        raise InvalidToken("invalid token") from None
    if not isinstance(user_id, str) or not user_id:
        raise InvalidToken("invalid token")
    return user_id
