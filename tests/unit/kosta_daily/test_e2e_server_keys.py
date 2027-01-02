"""Keys kept by the server: signing in is enough to open encrypted chats on a new device."""

import base64

import pytest

from unit.kosta_daily.test_e2e_encryption import SEALED, chat  # noqa: F401

SECRET = "s" * 64


def key_pair():
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    secret = key.private_bytes(ser.Encoding.DER, ser.PrivateFormat.PKCS8, ser.NoEncryption())
    public = key.public_key().public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint)
    return base64.b64encode(public).decode(), base64.b64encode(secret).decode()


@pytest.fixture()
def auto(chat, monkeypatch):  # noqa: F811
    from infrastructure.config import get_settings

    monkeypatch.setattr(get_settings(), "chat_e2e_server_secret", SECRET)
    return chat


def register(client, uid, public, **extra):
    return client.call(uid, "POST", "/e2e/me", json={"publicKey": public, **extra})


def test_key_is_kept_and_given_to_its_owner_only(auto):
    public, secret = key_pair()
    assert register(auto, 2, public).status_code == 201
    assert auto.call(2, "POST", "/e2e/me/server-key/open").status_code == 404
    assert auto.call(2, "GET", "/e2e/status").json()["serverKey"] is False

    for _ in range(2):
        assert auto.call(2, "POST", "/e2e/me/server-key", json={"secret": secret}).status_code == 201
    status = auto.call(2, "GET", "/e2e/status").json()
    assert status["autoKeys"] is True and status["serverKey"] is True
    assert auto.call(2, "POST", "/e2e/me/server-key/open").json() == {"secret": secret}
    assert auto.call(3, "POST", "/e2e/me/server-key/open").status_code == 404

    rows = auto.rows(auto.models.ChatE2eServerKeyModel)
    assert len(rows) == 1 and secret not in rows[0].sealed
    assert auto.events[-1]["recipient_user_ids"] == [2]


def test_a_key_that_does_not_match_is_refused(auto):
    public, _secret = key_pair()
    register(auto, 2, public)
    for wrong in (key_pair()[1], SEALED):
        assert auto.call(2, "POST", "/e2e/me/server-key", json={"secret": wrong}).status_code == 400
    assert auto.call(3, "POST", "/e2e/me/server-key", json={"secret": _secret}).status_code == 404
    assert auto.rows(auto.models.ChatE2eServerKeyModel) == []


def test_chats_are_encrypted_without_a_company_key(auto):
    public, _secret = key_pair()
    register(auto, 1, public)
    assert auto.call(1, "GET", "/e2e/rooms/7").json()["supported"] is True
    assert auto.epoch(1, 1, [1]).status_code == 201
    assert auto.boss("GET", "/e2e/users/1/escrow").status_code == 404


def test_company_copy_stays_required_when_the_company_key_exists(auto):
    auto.company()
    public, _secret = key_pair()
    assert register(auto, 2, public).status_code == 400
    assert register(auto, 2, public, escrow=SEALED).status_code == 201


def test_manager_hands_over_keys_of_employees_without_devices(auto):
    public, secret = key_pair()
    register(auto, 2, public)
    assert auto.boss("GET", "/e2e/users").json() == {"userIds": [2], "withoutServerKey": [2]}
    assert auto.call(3, "POST", "/e2e/users/2/server-key", json={"secret": secret}).status_code == 403
    assert auto.boss("POST", "/e2e/users/2/server-key", json={"secret": secret}).status_code == 201
    assert auto.boss("GET", "/e2e/users").json()["withoutServerKey"] == []
    assert auto.call(2, "POST", "/e2e/me/server-key/open").json()["secret"] == secret


def test_another_server_secret_asks_devices_for_the_key_again(auto, monkeypatch):
    from infrastructure.config import get_settings

    public, secret = key_pair()
    register(auto, 2, public)
    auto.call(2, "POST", "/e2e/me/server-key", json={"secret": secret})
    monkeypatch.setattr(get_settings(), "chat_e2e_server_secret", "x" * 64)
    assert auto.call(2, "GET", "/e2e/status").json()["serverKey"] is False
    assert auto.call(2, "POST", "/e2e/me/server-key", json={"secret": secret}).status_code == 201
    assert auto.call(2, "POST", "/e2e/me/server-key/open").json()["secret"] == secret
    assert len(auto.rows(auto.models.ChatE2eServerKeyModel)) == 2


def test_without_a_server_secret_nothing_changes(chat, monkeypatch):  # noqa: F811
    from infrastructure.config import get_settings

    monkeypatch.setattr(get_settings(), "chat_e2e_server_secret", "short")
    chat.company()
    public, secret = key_pair()
    register(chat, 2, public, escrow=SEALED)
    status = chat.call(2, "GET", "/e2e/status").json()
    assert status["autoKeys"] is False and status["serverKey"] is False
    assert chat.call(2, "POST", "/e2e/me/server-key", json={"secret": secret}).status_code == 409
