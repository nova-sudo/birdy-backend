"""Finding 20: sandbox credentials are never signed with a key written in the source.

With neither SANDBOX_CREDENTIAL_SECRET nor JWT_SECRET set, the key used to fall back to
"birdy-sandbox", so anyone could sign a credential for any sandbox account. Now there is no key:
making a credential fails loudly and nothing parses as a valid one.
"""

import base64
import hashlib
import hmac

import pytest

from sandbox import credentials
from sandbox.credentials import SandboxSecretMissing, make_credential, parse_credential

SBX = "tester@sandbox.birdy.test"
OTHER = "other@sandbox.birdy.test"


@pytest.fixture
def no_secret(monkeypatch):
    monkeypatch.delenv("SANDBOX_CREDENTIAL_SECRET", raising=False)
    monkeypatch.delenv("JWT_SECRET", raising=False)


def _forge_with_old_default(user_id, kind="meta"):
    """What anyone could build from the source before: a credential signed with "birdy-sandbox"."""
    payload = base64.urlsafe_b64encode(f"{kind}~n~{user_id}".encode()).decode().rstrip("=")
    sig = hmac.new(b"sandbox-credential:birdy-sandbox", payload.encode(), hashlib.sha256).digest()
    return f"sbx_{payload}.{base64.urlsafe_b64encode(sig).decode().rstrip('=')[:12]}"


def test_making_a_credential_without_a_secret_fails(no_secret):
    with pytest.raises(SandboxSecretMissing):
        make_credential(SBX, "meta")


def test_a_credential_forged_with_the_old_default_never_parses(no_secret):
    assert parse_credential(_forge_with_old_default(OTHER)) is None
    assert credentials.find_credentials(f"token={_forge_with_old_default(OTHER)}") == []


def test_the_old_default_is_not_accepted_when_a_secret_is_set(monkeypatch):
    monkeypatch.setenv("SANDBOX_CREDENTIAL_SECRET", "a-real-secret")
    assert parse_credential(_forge_with_old_default(OTHER)) is None


def test_with_a_secret_credentials_still_round_trip(monkeypatch):
    monkeypatch.delenv("SANDBOX_CREDENTIAL_SECRET", raising=False)
    monkeypatch.setenv("JWT_SECRET", "jwt-secret")
    cred = parse_credential(make_credential(SBX, "meta"))
    assert cred is not None and cred.user_id == SBX and cred.kind == "meta"


def test_a_credential_from_one_secret_fails_under_another(monkeypatch):
    monkeypatch.setenv("SANDBOX_CREDENTIAL_SECRET", "first")
    token = make_credential(SBX, "meta")
    monkeypatch.setenv("SANDBOX_CREDENTIAL_SECRET", "second")
    assert parse_credential(token) is None
