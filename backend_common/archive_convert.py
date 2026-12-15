"""RAR, 7z, TAR and GZ archives repacked into a plain ZIP, so previews and unpacking know one format.

The decoders are native code fed with files from outside, so they run in a separate process with a time
and memory limit: a broken archive ends that process, not the service. Blocking: call through
``run_in_threadpool``.
"""

from __future__ import annotations

import gzip
import os
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

MAX_ENTRIES = 5000
MAX_UNPACKED_BYTES = 200 * 1024 * 1024
TIMEOUT_SECONDS = 60
MEMORY_BYTES = 1536 * 1024 * 1024
BLOCK = 256 * 1024
_REFUSED = 3
_RAR_SPLIT, _RAR_ENCRYPTED = 0x01 | 0x02, 0x04
_RAR_END, _RAR_PASSWORD_CODES = 10, {22, 24}
_ROOT = Path(__file__).resolve().parent.parent


class ArchiveProblem(ValueError):
    """Why the archive cannot be opened, in words for the user."""


def archive_format(name: str, head: bytes) -> str | None:
    """Format of a non-ZIP archive; the name and the first bytes must agree."""
    lowered = name.lower()
    if lowered.endswith(".rar") and head.startswith(b"Rar!\x1a\x07"):
        return "rar"
    if lowered.endswith(".7z") and head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    if lowered.endswith((".tar", ".tar.gz", ".tgz")):
        return "tar"
    if lowered.endswith(".gz") and head.startswith(b"\x1f\x8b"):
        return "gz"
    return None


def to_zip(name: str, content: bytes) -> bytes:
    kind = archive_format(name, content[:16])
    if kind is None:
        raise ArchiveProblem("формат архива не поддерживается")
    with tempfile.TemporaryDirectory(prefix="archive-") as folder:
        source, target = Path(folder, "source"), Path(folder, "target.zip")
        source.write_bytes(content)
        inner = os.path.basename(name.replace("\\", "/"))[:-3] if kind == "gz" else ""
        try:
            done = subprocess.run(
                [sys.executable, "-m", "backend_common.archive_convert", kind, str(source), str(target), inner],
                cwd=_ROOT, stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT_SECONDS,
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
        except subprocess.TimeoutExpired:
            raise ArchiveProblem("архив слишком долго распаковывается") from None
        if done.returncode == _REFUSED:
            raise ArchiveProblem(done.stdout.decode("utf-8", "replace").strip())
        if done.returncode != 0 or not target.is_file():
            raise ArchiveProblem("архив повреждён")
        return target.read_bytes()


class _Writer:
    """Target ZIP that stops as soon as the archive turns out to be too big."""

    def __init__(self, target: zipfile.ZipFile) -> None:
        self._target = target
        self._entries = 0
        self._bytes = 0

    def add(self, name: str, when: datetime | None, copy: Callable[[Callable[[bytes], object]], object]) -> None:
        self._entries += 1
        if self._entries > MAX_ENTRIES:
            raise ArchiveProblem(f"в нём больше {MAX_ENTRIES} файлов")
        info = zipfile.ZipInfo(name.replace("\\", "/").lstrip("/") or "file")
        if when is not None and 1980 <= when.year <= 2107:
            info.date_time = when.timetuple()[:6]
        with self._target.open(info, "w", force_zip64=True) as out:
            def write(block: bytes) -> None:
                self._bytes += len(block)
                if self._bytes > MAX_UNPACKED_BYTES:
                    raise ArchiveProblem("после распаковки он больше 200 МБ")
                out.write(block)

            copy(write)


def _pump(stream) -> Callable[[Callable[[bytes], object]], None]:
    def copy(write: Callable[[bytes], object]) -> None:
        while block := stream.read(BLOCK):
            write(block)

    return copy


def _rar(source: str, out: _Writer, _inner: str) -> None:
    from unrar.cffi.rarfile import RarInfo
    from unrar.cffi.unrarlib import BadRarFile, RarArchive, RARHeaderDataEx, RarHeader, RARReadHeaderEx

    def headers(archive: RarArchive):
        # RarArchive.iterate_headers stops silently at a damaged header; files would go missing unnoticed.
        while True:
            data = RARHeaderDataEx()
            code = RARReadHeaderEx(archive.handle, data)
            if code == _RAR_END:
                return
            if code != 0:
                raise BadRarFile(code, "header")
            yield RarHeader(archive, data)

    problem: list[ArchiveProblem] = []
    try:
        with RarArchive.open_for_processing(source) as archive:
            for header in headers(archive):
                info = RarInfo(header)
                if info.flag_bits & _RAR_ENCRYPTED:
                    raise ArchiveProblem("архив защищён паролем")
                if info.flag_bits & _RAR_SPLIT:
                    raise ArchiveProblem("это часть многотомного архива")
                if info.is_dir():
                    header.skip()
                    continue
                try:
                    when = datetime(*info.date_time)
                except ValueError:
                    when = None

                def copy(write: Callable[[bytes], object], header=header) -> None:
                    def guarded(block: bytes) -> None:
                        # An exception must not cross the native decoder: remember it and stop writing.
                        if problem:
                            return
                        try:
                            write(bytes(block))
                        except ArchiveProblem as exc:
                            problem.append(exc)

                    header.test(guarded)

                out.add(info.filename, when, copy)
                if problem:
                    raise problem[0]
    except BadRarFile as exc:
        raise ArchiveProblem("архив защищён паролем" if exc.code in _RAR_PASSWORD_CODES else "архив повреждён") from exc


def _seven(source: str, out: _Writer, _inner: str) -> None:
    import py7zr

    try:
        with py7zr.SevenZipFile(source) as archive:
            if archive.needs_password():
                raise ArchiveProblem("архив защищён паролем")
            members = archive.list()
            if len(members) > MAX_ENTRIES:
                raise ArchiveProblem(f"в нём больше {MAX_ENTRIES} файлов")
            if sum(item.uncompressed or 0 for item in members) > MAX_UNPACKED_BYTES:
                raise ArchiveProblem("после распаковки он больше 200 МБ")
            folder = Path(source + "-files")
            archive.extractall(folder)
    except py7zr.exceptions.PasswordRequired:
        raise ArchiveProblem("архив защищён паролем") from None
    for path in sorted(folder.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as stream:
            out.add(path.relative_to(folder).as_posix(), datetime.fromtimestamp(path.stat().st_mtime), _pump(stream))


def _tar(source: str, out: _Writer, _inner: str) -> None:
    with tarfile.open(source) as archive:
        for member in archive:
            if member.isreg():
                out.add(member.name.removeprefix("./"), datetime.fromtimestamp(member.mtime), _pump(archive.extractfile(member)))


def _gz(source: str, out: _Writer, inner: str) -> None:
    with gzip.open(source) as stream:
        out.add(inner, None, _pump(stream))


def _limit_memory() -> None:
    try:
        import resource
    except ImportError:
        return
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))


def main(kind: str, source: str, target: str, inner: str) -> int:
    _limit_memory()
    try:
        with zipfile.ZipFile(target, "w", zipfile.ZIP_STORED) as archive:
            {"rar": _rar, "7z": _seven, "tar": _tar, "gz": _gz}[kind](source, _Writer(archive), inner)
    except ArchiveProblem as exc:
        print(exc)
        return _REFUSED
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:5]))
