import time

from office.todos.infrastructure.oauth_state import decode_oauth_state_bound, email_binding, encode_oauth_state

SECRET = "s" * 32


def test_bound_state_round_trip():
    state = encode_oauth_state(42, SECRET, bind=email_binding("A.User@Example.com"))
    assert decode_oauth_state_bound(state, SECRET) == (42, email_binding("a.user@example.com"))


def test_legacy_state_decodes_unbound():
    assert decode_oauth_state_bound(encode_oauth_state(42, SECRET), SECRET) == (42, "")


def test_bound_state_rejects_tampering_and_expiry():
    state = encode_oauth_state(42, SECRET, bind=email_binding("x@y.z"))
    assert decode_oauth_state_bound(state + "x", SECRET) is None
    assert decode_oauth_state_bound(state, "other" * 8) is None
    old = encode_oauth_state(42, SECRET, issued_at=int(time.time()) - 7200, bind=email_binding("x@y.z"))
    assert decode_oauth_state_bound(old, SECRET) is None
