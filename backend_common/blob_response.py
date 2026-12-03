"""HTTP response for a stored blob: plain files go out as ``FileResponse``, encrypted ones are decrypted on the fly.
Both support a single ``Range`` (resumable downloads, video seeking)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from starlette.concurrency import iterate_in_threadpool

from backend_common.blob_crypto import is_encrypted_file, plain_size
from backend_common.blob_store import BlobStore

SEND_BLOCK = 256 * 1024
_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _byte_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Inclusive (start, end) of a single satisfiable range, None for the whole file; raises 416 if unsatisfiable."""
    match = _RANGE.match((header or "").strip())
    if not match:
        return None
    first, last = match.groups()
    if not first and not last:
        return None
    if not first:
        length = int(last)
        if length == 0:
            raise HTTPException(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        return max(0, size - length), size - 1
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    if start >= size or end < start:
        raise HTTPException(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    return start, end


def blob_response(store: BlobStore, sha: str, *, media_type: str, headers: dict[str, str],
                  request: Request | None = None) -> Response:
    path: Path = store.blob_path(sha)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Файл не найден в хранилище")
    if not is_encrypted_file(path):
        return FileResponse(path, media_type=media_type, headers=headers)
    size = plain_size(path)
    span = _byte_range(request.headers.get("range") if request else None, size)
    start, end = span or (0, size - 1)
    out = {**headers, "Accept-Ranges": "bytes", "Content-Length": str(max(0, end - start + 1))}
    if span:
        out["Content-Range"] = f"bytes {start}-{end}/{size}"

    def body() -> Iterator[bytes]:
        with store.open_path(path) as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                block = fh.read(min(SEND_BLOCK, left))
                if not block:
                    break
                left -= len(block)
                yield block

    return StreamingResponse(iterate_in_threadpool(body()), status_code=206 if span else 200, media_type=media_type, headers=out)
