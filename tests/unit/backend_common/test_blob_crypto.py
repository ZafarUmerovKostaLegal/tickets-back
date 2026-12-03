import base64
import hashlib
import io
import os
import random

import pytest
from cryptography.exceptions import InvalidTag
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from backend_common.blob_crypto import CHUNK, BlobKeyError, encrypt_bytes, is_encrypted_file, load_key, open_plain, plain_size
from backend_common.blob_response import blob_response
from backend_common.blob_store import BlobStore
from backend_common.media_response import stored_file_headers

KEY = bytes(range(32))


@pytest.mark.parametrize("size", [0, 1, CHUNK - 1, CHUNK, CHUNK + 1, 3 * CHUNK + 5])
def test_roundtrip_and_random_access(tmp_path, size):
    data = os.urandom(size)
    path = tmp_path / "blob"
    path.write_bytes(encrypt_bytes(data, KEY))
    assert is_encrypted_file(path) and plain_size(path) == size
    with open_plain(path, KEY) as fh:
        assert fh.read() == data
        rng = random.Random(size)
        for _ in range(20):
            start = rng.randint(0, size)
            length = rng.randint(0, 2 * CHUNK)
            fh.seek(start)
            assert fh.read(length) == data[start:start + length]


def test_tampering_and_truncation_are_detected(tmp_path):
    data = os.urandom(2 * CHUNK + 10)
    sealed = bytearray(encrypt_bytes(data, KEY))
    sealed[30 + CHUNK] ^= 1
    path = tmp_path / "blob"
    path.write_bytes(bytes(sealed))
    with open_plain(path, KEY) as fh, pytest.raises(InvalidTag):
        fh.read()
    path.write_bytes(encrypt_bytes(data, KEY)[:-5])
    with open_plain(path, KEY) as fh, pytest.raises(OSError):
        fh.read()
    path.write_bytes(encrypt_bytes(data, KEY))
    with open_plain(path, bytes(32)) as fh, pytest.raises(InvalidTag):
        fh.read(1)
    with pytest.raises(BlobKeyError):
        open_plain(path, None)


def test_key_from_env_is_validated():
    assert load_key("") is None
    assert load_key(base64.b64encode(KEY).decode()) == KEY
    assert load_key(base64.urlsafe_b64encode(KEY).decode().rstrip("=")) == KEY
    with pytest.raises(BlobKeyError):
        load_key(base64.b64encode(b"short").decode())


def test_store_encrypts_new_files_and_still_reads_old_ones(tmp_path):
    key = {"value": None}
    store = BlobStore(lambda: tmp_path, key=lambda: key["value"])
    old = b"stored before encryption"
    old_sha = store.put_bytes(old)
    assert store.blob_path(old_sha).read_bytes() == old

    key["value"] = KEY
    new = os.urandom(CHUNK * 2 + 3)
    new_sha = store.put_bytes(new)
    assert new_sha == hashlib.sha256(new).hexdigest()
    assert new not in store.blob_path(new_sha).read_bytes()
    assert store.read_all(new_sha) == new and store.read_all(old_sha) == old
    assert store.read_head(new_sha, 10) == new[:10] and store.blob_size(new_sha) == len(new)

    part = tmp_path / "upload.part"
    big = os.urandom(CHUNK * 3)
    part.write_bytes(big)
    sha, size = store.adopt(part)
    assert size == len(big) and not part.exists() and is_encrypted_file(store.blob_path(sha))
    assert store.read_all(sha) == big
    assert not list(store.tmp_dir().iterdir())


def test_encrypt_existing_keeps_every_file_readable(tmp_path):
    plain_store = BlobStore(lambda: tmp_path, key=lambda: None)
    files = [os.urandom(n) for n in (0, 5, CHUNK + 7)]
    shas = [plain_store.put_bytes(data) for data in files]
    broken = plain_store.blob_path("ab" * 32)
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_bytes(b"content that does not match its name")

    store = BlobStore(lambda: tmp_path, key=lambda: KEY)
    assert store.encrypt_existing(dry_run=True, log=lambda _l: None)["encrypted"] == 4
    assert not any(is_encrypted_file(store.blob_path(sha)) for sha in shas)
    stats = store.encrypt_existing(log=lambda _l: None)
    assert stats["encrypted"] == 3 and stats["failed"] == 1
    assert broken.read_bytes() == b"content that does not match its name"
    for sha, data in zip(shas, files):
        assert is_encrypted_file(store.blob_path(sha)) and store.read_all(sha) == data
    assert store.encrypt_existing(log=lambda _l: None)["already"] == 3


def test_blob_response_serves_ranges_of_encrypted_files(tmp_path):
    store = BlobStore(lambda: tmp_path, key=lambda: KEY)
    data = os.urandom(CHUNK * 2 + 100)
    sha = store.put_bytes(data)
    app = FastAPI()

    @app.get("/f")
    async def get_file(request: Request):
        return blob_response(store, sha, media_type="video/mp4", headers={"X-Test": "1"}, request=request)

    client = TestClient(app)
    whole = client.get("/f")
    assert whole.status_code == 200 and whole.content == data and whole.headers["accept-ranges"] == "bytes"
    part = client.get("/f", headers={"Range": f"bytes={CHUNK - 5}-{CHUNK + 4}"})
    assert part.status_code == 206 and part.content == data[CHUNK - 5:CHUNK + 5]
    assert part.headers["content-range"] == f"bytes {CHUNK - 5}-{CHUNK + 4}/{len(data)}"
    assert client.get("/f", headers={"Range": "bytes=-10"}).content == data[-10:]
    assert client.get("/f", headers={"Range": f"bytes={len(data)}-"}).status_code == 416


@pytest.mark.parametrize(("name", "declared", "inline", "media"), [
    ("x.html", "text/html", True, "text/plain; charset=utf-8"),
    ("x.html", "text/html", False, "application/octet-stream"),
    ("logo.png", "image/svg+xml", True, "text/plain; charset=utf-8"),
    ("feed", "application/rss+xml", True, "text/plain; charset=utf-8"),
    ("x.svg", "image/png", True, "text/plain; charset=utf-8"),
    ("photo.jpg", "image/jpeg", True, "image/jpeg"),
    ("doc.pdf", "application/pdf", True, "application/pdf"),
    ("notes.txt", "", True, "text/plain"),
])
def test_stored_files_never_run_as_pages(name, declared, inline, media):
    got, headers = stored_file_headers(name, declared, inline=inline)
    assert got == media
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Content-Disposition"].startswith("inline" if inline else "attachment")
    assert ("sandbox" in headers.get("Content-Security-Policy", "")) is (media != "application/pdf")


def test_header_file_name_cannot_inject():
    _, headers = stored_file_headers('a"\r\nX-Evil: 1.txt', "text/plain", inline=False)
    assert "\r" not in headers["Content-Disposition"] and "\n" not in headers["Content-Disposition"]


def test_reader_works_with_zipfile(tmp_path):
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("a.txt", "hello " * 50000)
    store = BlobStore(lambda: tmp_path, key=lambda: KEY)
    sha = store.put_bytes(buf.getvalue())
    with store.open_blob(sha) as fh, zipfile.ZipFile(fh) as archive:
        assert archive.read("a.txt") == b"hello " * 50000
