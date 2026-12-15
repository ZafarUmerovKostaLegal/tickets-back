"""Archives (ZIP, RAR, 7z, TAR, GZ) attached to a task: unpacked into separate files when that is reasonable, kept whole otherwise."""

from __future__ import annotations

import io
import mimetypes
import posixpath
import zipfile
from dataclasses import dataclass, field

from backend_common.archive_convert import ArchiveProblem, archive_format, to_zip

MAX_FILE_BYTES = 15 * 1024 * 1024
MAX_ARCHIVE_BYTES = 50 * 1024 * 1024
MAX_ARCHIVE_FILES = 30
MAX_UNPACKED_BYTES = 200 * 1024 * 1024
_JUNK_NAMES = {".ds_store", "thumbs.db", "desktop.ini"}


@dataclass
class Part:
    name: str
    content: bytes
    content_type: str


@dataclass
class Expanded:
    parts: list[Part] = field(default_factory=list)
    archive: str = ""
    unpacked: int = 0
    kept_whole: str = ""
    skipped: list[str] = field(default_factory=list)


class UploadRejected(ValueError):
    pass


def is_zip(name: str, content: bytes) -> bool:
    return name.lower().endswith(".zip") and content[:4] in (b"PK\x03\x04", b"PK\x05\x06")


def _entry_name(info: zipfile.ZipInfo) -> str:
    """Windows archivers write Cyrillic names in CP866 without the UTF-8 flag; zipfile reads them as CP437."""
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        raw = name.encode("cp437")
    except UnicodeEncodeError:
        return name
    for encoding in ("utf-8", "cp866"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return name


def _wanted(info: zipfile.ZipInfo, name: str) -> bool:
    if info.is_dir():
        return False
    parts = [p for p in name.replace("\\", "/").split("/") if p]
    if not parts or parts[0] == "__MACOSX":
        return False
    base = parts[-1]
    return not (base.lower() in _JUNK_NAMES or base.startswith("._"))


def _unique(name: str, taken: set[str]) -> str:
    stem, ext = posixpath.splitext(name)
    candidate, n = name, 2
    while candidate.lower() in taken:
        candidate = f"{stem} ({n}){ext}"
        n += 1
    taken.add(candidate.lower())
    return candidate


def _kept_whole(name: str, content: bytes, content_type: str, reason: str) -> Expanded:
    if len(content) > MAX_FILE_BYTES:
        raise UploadRejected(f"Архив «{name}» не добавлен: {reason}, а целиком он больше 15 МБ")
    return Expanded(parts=[Part(name, content, content_type or "application/zip")], archive=name, kept_whole=reason)


def expand_upload(name: str, content: bytes, content_type: str, *, unpack: bool) -> Expanded:
    """One uploaded file → the files to store. Raises UploadRejected with a message for the user."""
    other_format = archive_format(name, content[:16]) is not None
    if not (unpack and (other_format or is_zip(name, content))):
        if len(content) > MAX_FILE_BYTES:
            raise UploadRejected(f"Файл «{name}» больше 15 МБ")
        return Expanded(parts=[Part(name, content, content_type)])
    if len(content) > MAX_ARCHIVE_BYTES:
        raise UploadRejected(f"Архив «{name}» больше 50 МБ")
    try:
        packed = to_zip(name, content) if other_format else content
    except ArchiveProblem as exc:
        return _kept_whole(name, content, content_type, str(exc))
    try:
        archive = zipfile.ZipFile(io.BytesIO(packed))
        entries = [(info, _entry_name(info)) for info in archive.infolist()]
    except (zipfile.BadZipFile, OSError, ValueError):
        return _kept_whole(name, content, content_type, "архив повреждён и не распакован")
    entries = [(info, entry) for info, entry in entries if _wanted(info, entry)]
    if not entries:
        return _kept_whole(name, content, content_type, "в архиве нет файлов")
    if len(entries) > MAX_ARCHIVE_FILES:
        return _kept_whole(name, content, content_type, f"в нём {len(entries)} файлов — распаковываем не больше {MAX_ARCHIVE_FILES}")
    if any(info.flag_bits & 0x1 for info, _ in entries):
        return _kept_whole(name, content, content_type, "архив защищён паролем")
    if sum(info.file_size for info, _ in entries) > MAX_UNPACKED_BYTES:
        return _kept_whole(name, content, content_type, "после распаковки он больше 200 МБ")
    out = Expanded(archive=name)
    taken: set[str] = set()
    for info, entry in entries:
        base = posixpath.basename(entry.replace("\\", "/"))[:300] or "file"
        if info.file_size > MAX_FILE_BYTES:
            out.skipped.append(f"{base}: больше 15 МБ")
            continue
        try:
            with archive.open(info) as handle:
                data = handle.read(MAX_FILE_BYTES + 1)
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError, OSError, EOFError):
            out.skipped.append(f"{base}: не удалось распаковать")
            continue
        if len(data) > MAX_FILE_BYTES:
            out.skipped.append(f"{base}: больше 15 МБ")
            continue
        if not data:
            continue
        guessed = mimetypes.guess_type(base)[0] or "application/octet-stream"
        out.parts.append(Part(_unique(base, taken), data, guessed))
    if not out.parts:
        return _kept_whole(name, content, content_type, "ни один файл из архива не удалось распаковать")
    out.unpacked = len(out.parts)
    return out
