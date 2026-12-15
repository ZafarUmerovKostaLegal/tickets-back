import base64
import io
import tarfile
import zipfile

import pytest

from support.service_path import ensure_service_in_path

ensure_service_in_path("legal_hub")

from office.legal_hub.application.archives import MAX_ARCHIVE_FILES, UploadRejected, expand_upload  # noqa: E402


def make_zip(entries: dict[str, bytes], *, cp866: bool = False) -> bytes:
    """With cp866=True names are written like Russian Windows archivers do: CP866 bytes, no UTF-8 flag."""
    buf = io.BytesIO()
    renames: list[tuple[bytes, bytes]] = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for index, (name, data) in enumerate(entries.items()):
            if cp866:
                raw = name.encode("cp866")
                placeholder = f"{index:0{len(raw)}d}".encode("ascii")
                renames.append((placeholder, raw))
                name = placeholder.decode("ascii")
            archive.writestr(name, data)
    content = buf.getvalue()
    for placeholder, raw in renames:
        content = content.replace(placeholder, raw)
    return content


def test_reasonable_archive_is_unpacked_into_separate_files():
    content = make_zip({
        "docs/Договор.docx": b"doc", "docs/sub/Договор.docx": b"doc2", "scan.pdf": b"%PDF",
        "__MACOSX/._scan.pdf": b"x", "docs/Thumbs.db": b"x", "empty/": b"",
    })
    out = expand_upload("pack.zip", content, "application/zip", unpack=True)
    assert [p.name for p in out.parts] == ["Договор.docx", "Договор (2).docx", "scan.pdf"]
    assert out.unpacked == 3 and out.archive == "pack.zip" and not out.kept_whole
    assert out.parts[2].content_type == "application/pdf"


def test_windows_cyrillic_names_are_decoded():
    out = expand_upload("w.zip", make_zip({"Акт сверки.xlsx": b"x"}, cp866=True), "application/zip", unpack=True)
    assert [p.name for p in out.parts] == ["Акт сверки.xlsx"]


def test_too_many_files_keep_the_archive_whole():
    content = make_zip({f"f{i}.txt": b"x" for i in range(MAX_ARCHIVE_FILES + 1)})
    out = expand_upload("many.zip", content, "application/zip", unpack=True)
    assert [p.name for p in out.parts] == ["many.zip"] and out.unpacked == 0
    assert str(MAX_ARCHIVE_FILES + 1) in out.kept_whole


def test_no_unpack_or_not_a_zip_stores_as_is_and_limits_size():
    content = make_zip({"a.txt": b"x"})
    assert [p.name for p in expand_upload("a.zip", content, "application/zip", unpack=False).parts] == ["a.zip"]
    assert [p.name for p in expand_upload("fake.zip", b"not zip", "application/zip", unpack=True).parts] == ["fake.zip"]
    with pytest.raises(UploadRejected, match="больше 15 МБ"):
        expand_upload("big.bin", b"x" * (15 * 1024 * 1024 + 1), "application/octet-stream", unpack=True)


def test_big_archive_too_many_files_is_rejected_with_reason():
    import os
    entries = {f"f{i}.bin": os.urandom(600 * 1024) for i in range(MAX_ARCHIVE_FILES + 1)}
    content = make_zip(entries)
    with pytest.raises(UploadRejected, match="файлов"):
        expand_upload("huge.zip", content, "application/zip", unpack=True)


# Made with WinRAR: "b.txt" and "Папка/Договор.txt"; the second one has encrypted file names.
RAR = base64.b64decode((
    "UmFyIRoHAQAzkrXlCgEFBgAFAQGAgADv7LTOIQIDC4EABIEAIPnvvnGAAAAFYi50eHQKAwLamoWmXozdAWLcAUGdOQIDC44ABI4A"
    "ICn0sf+AAAAd0J/QsNC/0LrQsC/QlNC+0LPQvtCy0L7RgC50eHQKAwLamoWmXozdAdC00L7Qs9C+0LLQvtGACEnTBCQCAwsABQAQ"
    "AAAAAIAAAArQn9Cw0L/QutCwCgMCxW6Fpl6M3QEdd1ZRAwUEAA=="
))
LOCKED_RAR = base64.b64decode((
    "UmFyIRoHAQDuBCJtIQQAAAEPK7ex8jB8cWTQumv45ZdI5OO2kwKmmNjBgUceJ3cmFKYPhvKLf0fhF/gGTj1S1HMqcxywJO0YmI64"
    "rxnaBAugTg30iq8jmNiyphJYCboCbLjdUmf4sTtR2sNxJAeQG4vfW+V7rwZYBW1gx6R1RHFjl4uy93j9Jrr7RmQKdcTSLfrjoFTf"
    "haDXmQXMG0aEFP4zaSzE8A9MugzJxT1F0BunI+jxGl1tOIkkltQW696GVoaJ606vuYI0KliZJpWRYSesX4RbM5ojVlqmjuIsYfYS"
    "ZpyJ590+jXK64/ihbw=="
))


def make_7z(entries: dict[str, bytes], password: str | None = None) -> bytes:
    py7zr = pytest.importorskip("py7zr")
    buf = io.BytesIO()
    with py7zr.SevenZipFile(buf, "w", password=password) as archive:
        for name, data in entries.items():
            archive.writestr(data, name)
    return buf.getvalue()


def make_tar_gz(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        link = tarfile.TarInfo("link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        archive.addfile(link)
    return buf.getvalue()


def unpacked(name: str, content: bytes) -> dict[str, bytes]:
    out = expand_upload(name, content, "application/octet-stream", unpack=True)
    assert out.unpacked == len(out.parts) and not out.kept_whole and not out.skipped
    return {part.name: part.content for part in out.parts}


def test_rar_7z_and_tar_are_unpacked_like_zip():
    pytest.importorskip("unrar.cffi")
    files = {"b.txt": b"b", "Договор.txt": "договор".encode()}
    assert unpacked("Downloads.rar", RAR) == files
    nested = {"b.txt": files["b.txt"], "Папка/Договор.txt": files["Договор.txt"]}
    assert unpacked("a.7z", make_7z(nested)) == files
    assert unpacked("a.tar.gz", make_tar_gz(nested)) == files


def test_an_archive_that_cannot_be_read_completely_is_kept_whole():
    pytest.importorskip("unrar.cffi")
    cases = {
        "cut.rar": (RAR[:-60], "повреждён"),
        "locked.rar": (LOCKED_RAR, "паролем"),
        "locked.7z": (make_7z({"a.txt": b"a"}, password="x"), "паролем"),
        "cut.7z": (make_7z({"a.txt": b"a" * 100})[:-20], "повреждён"),
        "cut.tar.gz": (make_tar_gz({"a.txt": b"a" * 100})[:60], "повреждён"),
    }
    for name, (content, reason) in cases.items():
        out = expand_upload(name, content, "application/octet-stream", unpack=True)
        assert [(part.name, part.content) for part in out.parts] == [(name, content)], name
        assert reason in out.kept_whole, name


def test_unpacking_stops_at_the_size_limit(monkeypatch):
    from backend_common import archive_convert

    target = zipfile.ZipFile(io.BytesIO(), "w")
    monkeypatch.setattr(archive_convert, "MAX_UNPACKED_BYTES", 10)
    with pytest.raises(archive_convert.ArchiveProblem, match="200 МБ"):
        archive_convert._Writer(target).add("bomb", None, lambda write: [write(b"x" * 6) for _ in range(5)])
