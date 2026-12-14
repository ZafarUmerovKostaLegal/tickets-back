import os
import tempfile
from pathlib import Path

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ.setdefault("FILE_MANAGER_MIRROR_DIR", tempfile.mkdtemp(prefix="fm-tree-"))

import pytest
from support.service_path import ensure_service_in_path


@pytest.fixture()
def env(monkeypatch):
    # The tree is made of hard links to plain files; with encryption on it is switched off (test below).
    monkeypatch.delenv("BLOB_ENCRYPTION_KEY", raising=False)
    ensure_service_in_path("file_manager")
    from fastapi.testclient import TestClient

    import office.file_manager.infrastructure.tt_directory as tt
    import office.file_manager.presentation.common as common
    import office.file_manager.presentation.monitoring_lock as monitoring_lock
    from office.file_manager.infrastructure import mirror
    from office.file_manager.presentation.api import app
    from office.file_manager.presentation.deps import Viewer, get_viewer

    directory = tt.Directory(
        clients={"c1": tt.Client("c1", "Acme LLC", False)},
        matters={"m1": tt.Matter("m1", "c1", "Acme v. Beta", "KL-1", False)},
    )

    async def fake_directory(_auth, *, force=False):
        return directory

    async def fake_projects(_auth, _uid):
        return frozenset({"m1"})

    monkeypatch.setattr(common, "load_directory", fake_directory)
    monkeypatch.setattr(common, "my_project_ids", fake_projects)
    monkeypatch.setattr(monitoring_lock, "configured_password", lambda: "test-monitoring")
    app.dependency_overrides[get_viewer] = lambda: Viewer(1, "Partner P", True, False, "Bearer x")
    mirror.install_tracking()
    with TestClient(app) as client:
        yield client, mirror
    app.dependency_overrides.clear()


def test_tree_mirrors_client_matter_folders_and_files(env):
    client, mirror = env
    from office.file_manager.infrastructure import blobs
    from office.file_manager.infrastructure.database import async_session_factory

    base = "/api/v1/files"
    folders = {f["name"]: f["id"] for f in client.get(f"{base}/matters/m1/browse").json()["folders"]}
    agreements = folders["Agreements"]
    for name, body in (("SPA.docx", b"share purchase"), ("SPA.docx", b"share purchase v2"), ("Bad:name?.pdf", b"x")):
        res = client.post(f"{base}/matters/m1/documents", data={"folderId": agreements},
                          files={"files": (name, body, "application/octet-stream")})
        assert res.status_code == 201, res.text
    assert "m1" in mirror._dirty  # every commit that touches a matter queues its rebuild
    client.portal.call(lambda: mirror._drain(async_session_factory))
    assert not mirror._dirty

    root = mirror.root()
    matter_dir = root / "Acme LLC" / "KL-1 Acme v. Beta"
    spa = matter_dir / "Agreements" / "SPA.docx"
    assert spa.read_bytes() == b"share purchase v2"  # the current version, under the portal's name
    assert (matter_dir / "Agreements" / "Bad_name_.pdf").is_file()
    assert (matter_dir / "Correspondence").is_dir()  # empty folders are kept too
    sha = __import__("hashlib").sha256(b"share purchase v2").hexdigest()
    assert os.path.samefile(spa, blobs.blob_path(sha))  # a hard link: no second copy on disk
    if os.name != "nt":
        assert not os.access(spa, os.W_OK)

    renamed = client.patch(f"{base}/folders/{agreements}", json={"name": "Договоры"})
    assert renamed.status_code == 200, renamed.text
    doc_id = next(d["id"] for d in client.get(f"{base}/matters/m1/browse", params={"folderId": agreements}).json()["documents"] if d["name"].startswith("Bad"))
    assert client.delete(f"{base}/documents/{doc_id}").status_code == 200
    client.portal.call(lambda: mirror._drain(async_session_factory))
    assert not (matter_dir / "Agreements").exists()
    assert (matter_dir / "Договоры" / "SPA.docx").read_bytes() == b"share purchase v2"
    assert not (matter_dir / "Договоры" / "Bad_name_.pdf").exists()  # documents in the trash leave the tree

    unlocked = {"X-Monitoring-Token": client.post(f"{base}/stats/unlock", json={"password": "test-monitoring"}).json()["token"]}
    stats = client.get(f"{base}/stats", headers=unlocked).json()
    assert stats["disk"]["totalBytes"] > 0 and stats["disk"]["level"] in {"ok", "warning", "critical"}
    assert stats["uniqueBytes"] >= len(b"share purchase v2")
    rebuilt = client.post(f"{base}/stats/tree/rebuild", headers=unlocked).json()
    assert rebuilt["matters"] >= 1 and rebuilt["tree"]["lastFullSyncAt"]
    assert (matter_dir / "Договоры" / "SPA.docx").is_file()
    assert (root / ".index.json").is_file() and (root / "README.txt").is_file()


def test_safe_names_and_unique_names():
    ensure_service_in_path("file_manager")
    from office.file_manager.infrastructure.mirror import safe_name, unique_name

    assert safe_name('a<b>c:"d"/e\\f|g?h*.pdf') == "a_b_c__d__e_f_g_h_.pdf"
    assert safe_name("..") == "без названия"
    assert safe_name("CON.txt") == "_CON.txt"
    assert len(safe_name("x" * 400 + ".docx")) <= 120 and safe_name("x" * 400 + ".docx").endswith(".docx")
    taken: set[str] = set()
    assert [unique_name(n, taken) for n in ("Договор.pdf", "договор.PDF", "Договор.pdf")] == ["Договор.pdf", "договор (2).PDF", "Договор (3).pdf"]
    assert Path(safe_name("../../etc/passwd")).name == safe_name("../../etc/passwd")


def test_tree_is_off_and_kept_when_files_are_encrypted_unless_clearing_is_asked(monkeypatch, tmp_path):
    ensure_service_in_path("file_manager")
    import asyncio
    import base64

    from office.file_manager.infrastructure import mirror
    from office.file_manager.infrastructure.config import get_settings

    monkeypatch.setattr(get_settings(), "mirror_dir", str(tmp_path))
    (tmp_path / "Acme LLC" / "KL-1").mkdir(parents=True)
    (tmp_path / "Acme LLC" / "KL-1" / "contract.pdf").write_bytes(b"plain copy")
    (tmp_path / "README.txt").write_text("tree")
    monkeypatch.setenv("BLOB_ENCRYPTION_KEY", base64.b64encode(bytes(32)).decode())
    monkeypatch.delenv("FILE_MANAGER_MIRROR_CLEAR_ON_ENCRYPT", raising=False)

    async def run():
        mirror.start(None)
        if mirror._task is not None:
            await mirror._task
        return await mirror.sync_all(None)

    assert asyncio.run(run())["disabled"] == "encrypted"
    assert (tmp_path / "Acme LLC" / "KL-1" / "contract.pdf").read_bytes() == b"plain copy"
    mirror._task = None

    monkeypatch.setenv("FILE_MANAGER_MIRROR_CLEAR_ON_ENCRYPT", "1")
    assert asyncio.run(run())["disabled"] == "encrypted"
    assert list(tmp_path.iterdir()) == [] and mirror.status()["encrypted"] is True
    mirror._task = None
