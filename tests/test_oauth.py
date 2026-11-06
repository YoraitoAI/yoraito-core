import base64
import hashlib

import pytest
from cryptography.exceptions import InvalidTag

from yoraito_core.oauth.sealed import new_keypair, open_sealed, seal
from yoraito_core.oauth.state import PendingLogins, make_state, parse_state, pkce_pair


def test_state_round_trip():
    _, public = new_keypair()
    state = make_state("abc", 8765, public)
    parsed = parse_state(state)
    assert (parsed.nonce, parsed.port, parsed.public_key) == ("abc", 8765, public)
    assert parse_state(make_state("abc", 8765)).public_key is None


@pytest.mark.parametrize("bad", ["", "v2.a.8765", "v1..8765", "v1.a.80", "v1.a.99999", "v1.a.port", "v1.a.8765.k.extra"])
def test_bad_state(bad):
    with pytest.raises(ValueError):
        parse_state(bad)


def test_pkce_s256():
    verifier, challenge = pkce_pair()
    assert 43 <= len(verifier) <= 128
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == expected


def test_pending_login_single_use_and_expiry(clock):
    pending = PendingLogins(clock=clock, ttl=600)
    nonce = pending.start("qbo", environment="sandbox")
    assert "." not in nonce
    assert pending.finish(nonce, "qbo").data == {"environment": "sandbox"}
    with pytest.raises(KeyError):
        pending.finish(nonce, "qbo")
    late = pending.start("qbo")
    clock.now += 601
    with pytest.raises(KeyError):
        pending.finish(late, "qbo")
    other = pending.start("google")
    with pytest.raises(KeyError):
        pending.finish(other, "qbo")


def test_seal_open():
    private, public = new_keypair()
    blob = seal({"access_token": "a", "refresh_token": "r"}, public, aad="nonce1")
    assert "access_token" not in blob
    assert open_sealed(blob, private, aad="nonce1") == {"access_token": "a", "refresh_token": "r"}


def test_sealed_bound_to_nonce_and_key():
    private, public = new_keypair()
    other_private, _ = new_keypair()
    blob = seal({"x": 1}, public, aad="nonce1")
    with pytest.raises(InvalidTag):
        open_sealed(blob, private, aad="nonce2")
    with pytest.raises(InvalidTag):
        open_sealed(blob, other_private, aad="nonce1")
    with pytest.raises(ValueError):
        open_sealed("s0.x.y.z", private, aad="nonce1")
