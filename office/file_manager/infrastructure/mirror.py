"""Readable tree of the file manager on disk: ``<mirror_dir>/<Client>/<Matter>/<folders…>/<file>``.

Files are stored once, by content hash (infrastructure/blobs.py). The tree only shows them the way people see them
in the portal: every file in it is a hard link to its blob, so it takes no extra space. The database is the source of
truth; after any change to a matter's folders, documents or versions the matter's tree is rebuilt in a staging
folder and swapped in. Files in the tree are read-only: writing into them would change the stored blob.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import stat
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from office.file_manager.infrastructure import blobs
from office.file_manager.infrastructure.config import get_settings
from office.file_manager.infrastructure.models import DocumentModel, FolderModel, MatterWorkspaceModel, VersionModel

_log = logging.getLogger(__name__)

INDEX_FILE = ".index.json"
STAGING_DIR = ".staging"
README = "README.txt"
_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
_MAX_NAME = 120


def root() -> Path:
    settings = get_settings()
    configured = (settings.mirror_dir or "").strip()
    path = (Path(configured) if configured else Path(settings.blob_dir).parent / "matters").resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def safe_name(name: str, fallback: str = "без названия") -> str:
    """A file or folder name that is valid on Linux and Windows and cannot leave its folder."""
    text = _FORBIDDEN.sub("_", (name or "").strip())
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text or text in {".", ".."}:
        text = fallback
    stem, dot, ext = text.rpartition(".")
    if not dot or not stem or len(ext) > 12:
        stem, ext = text, ""
    if stem.upper() in _RESERVED:
        stem = f"_{stem}"
    room = _MAX_NAME - (len(ext) + 1 if ext else 0)
    stem = stem[:max(1, room)].rstrip(" .") or "_"
    return f"{stem}.{ext}" if ext else stem


def unique_name(name: str, taken: set[str]) -> str:
    """Case-insensitive unique name inside one folder: «Договор.pdf», «Договор (2).pdf», …"""
    candidate = name
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    n = 2
    while candidate.lower() in taken:
        candidate = f"{stem} ({n}).{ext}" if ext else f"{stem} ({n})"
        n += 1
    taken.add(candidate.lower())
    return candidate


@dataclass
class _Names:
    client: dict[str, str] = field(default_factory=dict)
    matter: dict[str, str] = field(default_factory=dict)
    code: dict[str, str] = field(default_factory=dict)


_names = _Names()
_dirty: set[str] = set()
_status: dict = {"lastSyncAt": None, "lastFullSyncAt": None, "matters": 0, "files": 0, "errors": 0, "lastError": ""}
_wake: asyncio.Event | None = None
_task: asyncio.Task | None = None


def note_directory(directory) -> None:
    """Remember client and matter names from the time-tracking directory; rebuild matters whose name changed."""
    changed: set[str] = set()
    for cid, client in directory.clients.items():
        if _names.client.get(cid) != client.name:
            _names.client[cid] = client.name
            changed.update(mid for mid, m in directory.matters.items() if m.client_id == cid)
    for mid, matter in directory.matters.items():
        if _names.matter.get(mid) != matter.name or _names.code.get(mid) != matter.code:
            _names.matter[mid] = matter.name
            _names.code[mid] = matter.code
            changed.add(mid)
    if changed:
        mark(changed)


def mark(matter_ids: Iterable[str]) -> None:
    ids = {m for m in matter_ids if m}
    if ids:
        _dirty.update(ids)
        _poke()


def _poke() -> None:
    if _wake is not None:
        _wake.set()


def status() -> dict:
    return {**_status, "pending": len(_dirty), "root": str(root()), "encrypted": blobs.store.encrypting()}


def clear_tree() -> int:
    """Remove the whole readable tree. It only holds links to the blobs (or copies made from them), so nothing is
    lost: with encryption on its plain-text links would keep unencrypted copies of every file on disk."""
    removed = 0
    base = root()
    for child in base.iterdir():
        if child.is_dir():
            _remove_tree(child)
        else:
            try:
                child.chmod(stat.S_IWUSR | stat.S_IRUSR)
            except OSError:
                pass
            child.unlink(missing_ok=True)
        removed += 1
    return removed


# ---------- change tracking (no route has to remember to call the mirror) ----------

def _track(session: Session, _ctx) -> None:
    matters: set[str] = session.info.setdefault("mirror_matters", set())
    documents: set[str] = session.info.setdefault("mirror_documents", set())
    for obj in (*session.new, *session.dirty, *session.deleted):
        if isinstance(obj, (FolderModel, DocumentModel)):
            matters.add(obj.matter_id)
        elif isinstance(obj, VersionModel):
            documents.add(obj.document_id)


def _commit(session: Session) -> None:
    matters = session.info.pop("mirror_matters", set())
    documents = session.info.pop("mirror_documents", set())
    if documents:
        _pending_documents.update(documents)
    mark(matters)
    if documents:
        _poke()


def _rollback(session: Session) -> None:
    session.info.pop("mirror_matters", None)
    session.info.pop("mirror_documents", None)


_pending_documents: set[str] = set()
_listening = False


def install_tracking() -> None:
    global _listening
    if _listening:
        return
    event.listen(Session, "after_flush", _track)
    event.listen(Session, "after_commit", _commit)
    event.listen(Session, "after_rollback", _rollback)
    _listening = True


# ---------- building one matter ----------

@dataclass
class _Entry:
    parts: tuple[str, ...]
    sha: str | None = None
    content: bytes | None = None


def _read_index(base: Path) -> dict:
    try:
        return json.loads((base / INDEX_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_index(base: Path, index: dict) -> None:
    tmp = base / f"{INDEX_FILE}.{uuid.uuid4().hex}"
    tmp.write_text(json.dumps(index, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, base / INDEX_FILE)


def _matter_dir_names(index: dict, matter_id: str, client_id: str) -> tuple[str, str]:
    """Client folder and matter folder, unique across the whole tree."""
    saved = index.get(matter_id, {})
    client_label = _names.client.get(client_id) or saved.get("client") or client_id or "Без клиента"
    matter_label = _names.matter.get(matter_id) or saved.get("matter") or matter_id
    code = _names.code.get(matter_id) or saved.get("code") or ""
    client_dir = safe_name(client_label)
    owners = {v.get("clientDir", "").lower(): v.get("clientId") for k, v in index.items() if k != matter_id}
    if owners.get(client_dir.lower()) not in (None, client_id):
        client_dir = safe_name(f"{client_label} [{client_id[:8]}]")
    matter_dir = safe_name(f"{code} {matter_label}".strip() if code else matter_label)
    siblings = {v.get("matterDir", "").lower() for k, v in index.items() if k != matter_id and v.get("clientDir", "").lower() == client_dir.lower()}
    if matter_dir.lower() in siblings:
        matter_dir = safe_name(f"{matter_label} [{matter_id[:8]}]")
    return client_dir, matter_dir


async def _entries(session: AsyncSession, matter_id: str) -> tuple[list[tuple[str, ...]], list[_Entry]]:
    folders = list(await session.scalars(
        select(FolderModel).where(FolderModel.matter_id == matter_id, FolderModel.deleted_at.is_(None))
    ))
    docs = list(await session.scalars(
        select(DocumentModel).where(DocumentModel.matter_id == matter_id, DocumentModel.deleted_at.is_(None))
    ))
    by_parent: dict[str | None, list[FolderModel]] = {}
    for folder in folders:
        by_parent.setdefault(folder.parent_id, []).append(folder)
    live_ids = {folder.id for folder in folders}
    paths: dict[str, tuple[str, ...]] = {}
    taken: dict[tuple[str, ...], set[str]] = {(): set()}

    def walk(parent_id: str | None, prefix: tuple[str, ...]) -> None:
        for folder in sorted(by_parent.get(parent_id, []), key=lambda f: (f.name.lower(), f.id)):
            name = unique_name(safe_name(folder.name), taken.setdefault(prefix, set()))
            path = (*prefix, name)
            paths[folder.id] = path
            taken.setdefault(path, set())
            walk(folder.id, path)

    walk(None, ())
    # Folders whose parent is gone (deleted parent, broken link) still show up at the matter root.
    for folder in folders:
        if folder.id not in paths and folder.parent_id not in live_ids:
            name = unique_name(safe_name(folder.name), taken[()])
            paths[folder.id] = (name,)
            taken.setdefault((name,), set())
            walk(folder.id, (name,))

    current: dict[str, VersionModel] = {}
    if docs:
        rows = await session.scalars(select(VersionModel).where(VersionModel.document_id.in_([d.id for d in docs])))
        wanted = {d.id: d.current_version for d in docs}
        for row in rows:
            if wanted.get(row.document_id) == row.version:
                current[row.document_id] = row
    entries: list[_Entry] = []
    for doc in sorted(docs, key=lambda d: (d.name.lower(), d.doc_number)):
        version = current.get(doc.id)
        if version is None:
            continue
        folder_path = paths.get(doc.folder_id or "", ())
        name = doc.name or version.name
        if "." not in name and "." in (version.name or ""):
            name = f"{name}.{version.name.rsplit('.', 1)[1]}"
        name = unique_name(safe_name(name, f"документ-{doc.doc_number}"), taken.setdefault(folder_path, set()))
        if version.blob_sha and blobs.has_blob(version.blob_sha):
            entries.append(_Entry((*folder_path, name), sha=version.blob_sha))
        elif version.content:
            entries.append(_Entry((*folder_path, name), content=bytes(version.content)))
    return sorted(set(paths.values())), entries


def _read_only(path: Path) -> None:
    if os.name != "nt":
        path.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)


def _place(entry: _Entry, target: Path) -> bool:
    """Hard link to the blob; a copy only if linking is impossible (another disk). Returns True for a link."""
    if entry.sha:
        source = blobs.blob_path(entry.sha)
        try:
            os.link(source, target)
            _read_only(target)
            return True
        except OSError:
            shutil.copyfile(source, target)
    else:
        target.write_bytes(entry.content or b"")
    _read_only(target)
    return False


def _remove_tree(path: Path) -> None:
    def unlock(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWUSR | stat.S_IRUSR)
            func(p)
        except OSError:
            pass
    shutil.rmtree(path, onerror=unlock)


def _build(base: Path, matter_id: str, client_id: str, folders: list[tuple[str, ...]], entries: list[_Entry]) -> dict:
    index = _read_index(base)
    client_dir, matter_dir = _matter_dir_names(index, matter_id, client_id)
    staging = base / STAGING_DIR / f"{matter_id}-{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True)
    links = copies = 0
    try:
        for parts in folders:
            (staging.joinpath(*parts)).mkdir(parents=True, exist_ok=True)
        for entry in entries:
            target = staging.joinpath(*entry.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            if _place(entry, target):
                links += 1
            else:
                copies += 1
        target_dir = base / client_dir / matter_dir
        old = index.get(matter_id)
        if old:
            previous = base / old.get("clientDir", "") / old.get("matterDir", "")
            if previous.exists() and previous != target_dir:
                _remove_tree(previous)
                try:
                    previous.parent.rmdir()
                except OSError:
                    pass
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        if target_dir.exists():
            _remove_tree(target_dir)
        os.replace(staging, target_dir)
    except Exception:
        _remove_tree(staging)
        raise
    index[matter_id] = {
        "clientId": client_id,
        "client": _names.client.get(client_id) or index.get(matter_id, {}).get("client", ""),
        "matter": _names.matter.get(matter_id) or index.get(matter_id, {}).get("matter", ""),
        "code": _names.code.get(matter_id) or index.get(matter_id, {}).get("code", ""),
        "clientDir": client_dir,
        "matterDir": matter_dir,
        "files": len(entries),
        "syncedAt": datetime.now(timezone.utc).isoformat(),
    }
    _write_index(base, index)
    _write_readme(base)
    return {"files": len(entries), "links": links, "copies": copies, "path": f"{client_dir}/{matter_dir}"}


def _write_readme(base: Path) -> None:
    path = base / README
    if path.exists():
        return
    path.write_text(
        "Дерево файлового менеджера Kosta Legal: Клиент / Matter / папки / файлы.\n"
        "Файлы — жёсткие ссылки на хранилище (data/blobs) и доступны только для чтения.\n"
        "Не редактируйте и не перемещайте их здесь: дерево пересобирается из базы автоматически,\n"
        "все изменения делайте в портале.\n",
        encoding="utf-8",
    )


async def sync_matter(session: AsyncSession, matter_id: str) -> dict:
    if blobs.store.encrypting():
        return {"files": 0, "disabled": "encrypted"}
    workspace = await session.get(MatterWorkspaceModel, matter_id)
    client_id = workspace.client_id if workspace else ""
    if not client_id:
        any_doc = await session.scalar(select(DocumentModel.client_id).where(DocumentModel.matter_id == matter_id).limit(1))
        client_id = any_doc or ""
    folders, entries = await _entries(session, matter_id)
    return await asyncio.to_thread(_build, root(), matter_id, client_id, folders, entries)


async def all_matter_ids(session: AsyncSession) -> set[str]:
    ids = set(await session.scalars(select(MatterWorkspaceModel.matter_id)))
    ids.update(await session.scalars(select(DocumentModel.matter_id).distinct()))
    ids.update(await session.scalars(select(FolderModel.matter_id).distinct()))
    return {m for m in ids if m}


async def sync_all(session_factory) -> dict:
    if blobs.store.encrypting():
        return {"matters": 0, "files": 0, "disabled": "encrypted"}
    async with session_factory() as session:
        ids = await all_matter_ids(session)
    done = files = 0
    for matter_id in sorted(ids):
        async with session_factory() as session:
            try:
                result = await sync_matter(session, matter_id)
                done += 1
                files += result["files"]
            except Exception as exc:  # noqa: BLE001 — one broken matter must not stop the rest
                _status["errors"] += 1
                _status["lastError"] = f"{matter_id}: {exc}"
                _log.warning("mirror sync failed matter=%s err=%r", matter_id, exc)
    shutil.rmtree(root() / STAGING_DIR, ignore_errors=True)
    stamp = datetime.now(timezone.utc).isoformat()
    _status.update({"lastFullSyncAt": stamp, "lastSyncAt": stamp, "matters": done, "files": files})
    return {"matters": done, "files": files}


async def _drain(session_factory) -> None:
    if _pending_documents:
        ids = list(_pending_documents)
        _pending_documents.clear()
        async with session_factory() as session:
            mark(await session.scalars(select(DocumentModel.matter_id).where(DocumentModel.id.in_(ids))))
    while _dirty:
        matter_id = _dirty.pop()
        async with session_factory() as session:
            try:
                await sync_matter(session, matter_id)
                _status["lastSyncAt"] = datetime.now(timezone.utc).isoformat()
            except Exception as exc:  # noqa: BLE001
                _status["errors"] += 1
                _status["lastError"] = f"{matter_id}: {exc}"
                _log.warning("mirror sync failed matter=%s err=%r", matter_id, exc)


async def _loop(session_factory) -> None:
    assert _wake is not None
    try:
        await sync_all(session_factory)
    except Exception as exc:  # noqa: BLE001
        _log.warning("mirror full sync failed err=%r", exc)
    full_every = max(60, get_settings().mirror_full_sync_minutes * 60)
    waited = 0.0
    while True:
        try:
            await asyncio.wait_for(_wake.wait(), timeout=30)
        except asyncio.TimeoutError:
            waited += 30
        _wake.clear()
        await asyncio.sleep(1.5)  # let a burst of changes (a folder upload) settle
        try:
            if waited >= full_every:
                waited = 0
                await sync_all(session_factory)
            else:
                await _drain(session_factory)
        except Exception as exc:  # noqa: BLE001
            _log.warning("mirror loop error err=%r", exc)


def start(session_factory) -> None:
    global _task, _wake
    if blobs.store.encrypting():
        if os.environ.get("FILE_MANAGER_MIRROR_CLEAR_ON_ENCRYPT", "").strip().lower() in {"1", "true", "yes"}:
            _log.warning("file tree mirror is off: files are stored encrypted; clearing the old tree as configured")
            _task = asyncio.create_task(asyncio.to_thread(clear_tree), name="file-tree-mirror-clear")
        else:
            _log.warning(
                "file tree mirror is off: files are stored encrypted (BLOB_ENCRYPTION_KEY). The old readable tree is "
                "kept untouched; set FILE_MANAGER_MIRROR_CLEAR_ON_ENCRYPT=1 to remove it after checking backups"
            )
        return
    if not get_settings().mirror_enabled:
        _log.info("file tree mirror is off (FILE_MANAGER_MIRROR_ENABLED)")
        return
    install_tracking()
    _wake = asyncio.Event()
    if _dirty:
        _wake.set()
    if _task is None or _task.done():
        _task = asyncio.create_task(_loop(session_factory), name="file-tree-mirror")


async def stop() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        _task = None


def disk_usage() -> dict:
    """Free space of the disk that holds the file store (blobs and the tree share one volume)."""
    settings = get_settings()
    usage = shutil.disk_usage(blobs.root())
    reserve = int(settings.disk_reserve_bytes)
    percent = round(usage.used / usage.total * 100, 1) if usage.total else 0.0
    if usage.free <= reserve or percent >= settings.disk_critical_percent:
        level = "critical"
    elif usage.free <= reserve * 2 or percent >= settings.disk_warn_percent:
        level = "warning"
    else:
        level = "ok"
    return {
        "totalBytes": usage.total,
        "usedBytes": usage.used,
        "freeBytes": usage.free,
        "reserveBytes": reserve,
        "usedPercent": percent,
        "level": level,
        "warnPercent": settings.disk_warn_percent,
        "criticalPercent": settings.disk_critical_percent,
    }
