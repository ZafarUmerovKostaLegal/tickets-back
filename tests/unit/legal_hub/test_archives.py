import io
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
