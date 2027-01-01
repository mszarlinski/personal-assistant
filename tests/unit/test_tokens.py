import base64
import json
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from kb.api.tokens import InvalidToken, issue, verify

SECRET = "unit-secret-" + "x" * 32


def b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def signed(claims: dict, secret: str = SECRET, algorithm: str = "HS256") -> str:
    return jwt.encode(claims, secret, algorithm=algorithm)


def later(**delta) -> datetime:
    return datetime.now(UTC) + timedelta(**delta)


def test_a_token_returns_its_user():
    assert verify(SECRET, issue(SECRET, "ana")) == "ana"


def test_the_token_expires_after_the_given_hours():
    claims = jwt.decode(issue(SECRET, "ana", hours=2), SECRET, algorithms=["HS256"])
    assert timedelta(minutes=119) < datetime.fromtimestamp(claims["exp"], UTC) - datetime.now(UTC)


def test_issue_refuses_an_empty_user_or_secret():
    with pytest.raises(ValueError):
        issue(SECRET, "")
    with pytest.raises(ValueError):
        issue("", "ana")
    with pytest.raises(ValueError):
        verify("", "anything")


@pytest.fixture(
    params=[
        "expired",
        "altered",
        "wrong_secret",
        "alg_none",
        "other_algorithm",
        "no_sub",
        "no_exp",
        "empty_sub",
        "number_sub",
        "not_a_token",
        "empty",
    ]
)
def bad_token(request) -> str:
    good = issue(SECRET, "ana")
    head, payload, signature = good.split(".")
    claims = {"sub": "ana", "exp": later(hours=1)}
    return {
        "expired": signed({"sub": "ana", "exp": later(hours=-1)}),
        "altered": ".".join([head, b64({"sub": "bruno", "exp": 9999999999}), signature]),
        "wrong_secret": signed(claims, "another-secret-" + "y" * 32),
        "alg_none": f"{b64({'alg': 'none', 'typ': 'JWT'})}.{payload}.",
        "other_algorithm": signed(claims, SECRET + "z" * 32, "HS512"),
        "no_sub": signed({"exp": later(hours=1)}),
        "no_exp": signed({"sub": "ana"}),
        "empty_sub": signed({"sub": "", "exp": later(hours=1)}),
        "number_sub": signed({"sub": 7, "exp": later(hours=1)}),
        "not_a_token": "ana",
        "empty": "",
    }[request.param]


def test_every_bad_token_gives_the_same_error(bad_token):
    with pytest.raises(InvalidToken) as error:
        verify(SECRET, bad_token)
    assert str(error.value) == "invalid token"
