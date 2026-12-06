"""
Nested filesystem API: ``client.runtime.file.read``, ``.write``, ``.delete``, etc.

Text writes use ``write`` (JSON API). Multipart upload uses ``upload``; batch multipart
uses ``write_many``.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any, AsyncIterator, BinaryIO, Callable, Dict, Iterator, List, Optional, Union
from urllib.parse import urlencode

from .. import telemetry
from .._resource_utils import aiter_sse_payloads, iter_sse_payloads

from ..types.exceptions import GravixLayerConnectionError, GravixLayerError
from ..types.runtime import (
    ChangeOwnerResponse,
    DirectoryCreateResponse,
    FileCopyResponse,
    FileDeleteResponse,
    FileFindResponse,
    FileGetInfoResponse,
    FileInfo,
    FileListResponse,
    FileMoveResponse,
    FileReadResponse,
    FileReplaceResponse,
    FileUploadResponse,
    FileWriteResponse,
    SetPermissionsResponse,
    WatchEvent,
    WriteEntry,
    WriteFilesResponse,
    WriteResult,
    _validate_path,
    _validate_runtime_id,
)


#: How many files ``write_many`` sends at the same time.
DEFAULT_WRITE_CONCURRENCY = 8

#: Largest ``files/write`` JSON body the API accepts is 2 MiB; JSON escapes
#: inflate the body past the raw content length, so writes switch to the
#: binary upload endpoint with headroom.
WRITE_JSON_MAX_BYTES = 1024 * 1024

#: Largest file part the upload endpoints accept per request. A bigger
#: payload is split into sequential appended requests — append order is
#: the file's byte order, so chunks cannot run concurrently.
UPLOAD_CHUNK_BYTES = 64 * 1024 * 1024
# Parallel ranged upload engages only past this size — below it a serial
# upload is already at the round-trip floor and splitting buys nothing.
UPLOAD_PARALLEL_MIN_BYTES = 16 * 1024 * 1024
# Bounded writer count — measured aggregate throughput plateaus here.
UPLOAD_PARALLEL_STREAMS = 4

#: Largest file body a single read/download request returns; the guest
#: rejects a wider range. A whole-file download pages fixed-size reads and
#: joins them, so downloads of any size succeed. Explicit ``offset``/
#: ``length`` callers own the range and are served by one request.
DOWNLOAD_CHUNK_BYTES = 64 * 1024 * 1024

# Parallel range width for whole-file downloads. Ranges are absolute, so
# concurrent readers never interfere; wide parallelism is what fills a
# long-fat pipe a single stream cannot. Four lanes is the point past
# which measured aggregate throughput stops growing.
DOWNLOAD_PARALLEL_STREAMS = 4


def _utf8_nbytes(text: str) -> int:
    """Byte length of ``text`` as UTF-8 without copying ASCII payloads."""
    return len(text) if text.isascii() else len(text.encode("utf-8"))


def _json_nbytes(text: str) -> int:
    """Byte length of ``text`` as it appears inside a JSON string body."""
    return len(json.dumps(text).encode("utf-8"))


def _file_read_response(result: Dict[str, Any], path: str) -> FileReadResponse:
    """Map a files/read JSON body onto :class:`FileReadResponse`."""
    content = result.get("content", "")
    size = result.get("size")
    if size is None and isinstance(content, str):
        size = _utf8_nbytes(content)
    body_path = result.get("path")
    return FileReadResponse(
        content=content,
        path=path if body_path is None else body_path,
        size=size,
        content_base64=result.get("content_base64"),
    )


def _format_mode(mode: int) -> str:
    """Render permission bits the way the API parses them: four octal digits."""
    return format(mode, "04o")


def _write_many_failure(entry: WriteEntry, error: GravixLayerError) -> WriteResult:
    return WriteResult(
        path=entry.path,
        name=os.path.basename(entry.path),
        type="file",
        error=str(error),
    )


def _validate_write_many(entries: List[WriteEntry], runtime_id: str, concurrency: int) -> None:
    _validate_runtime_id(runtime_id)
    for entry in entries:
        _validate_path(entry.path)
    if concurrency <= 0:
        raise ValueError("concurrency must be positive")


def _write_result_from_upload(
    result: Any,
    path: str,
    filename: str,
    nbytes: int,
) -> WriteResult:
    """Map ``POST .../files`` JSON onto :class:`WriteResult`.

    Accepts the live object ``{ files: [...] }``, a bare list (older mocks),
    or a single file object.
    """
    entry: Dict[str, Any] = {}
    if isinstance(result, list) and result and isinstance(result[0], dict):
        entry = result[0]
    elif isinstance(result, dict):
        files = result.get("files")
        if isinstance(files, list) and files and isinstance(files[0], dict):
            entry = files[0]
        elif "path" in result or "name" in result:
            entry = result
    size = entry.get("size")
    if size is None:
        size = nbytes
    return WriteResult(
        path=entry.get("path", path),
        name=entry.get("name", filename),
        type=entry.get("type", "file"),
        size=size,
        error=entry.get("error"),
    )


def _file_info_from_dict(file_info: Dict[str, Any]) -> FileInfo:
    return FileInfo(
        name=file_info.get("name", ""),
        size=file_info.get("size", 0),
        is_dir=file_info.get("is_dir", False),
        modified_at=file_info.get("modified_at") or file_info.get("mod_time", ""),
        mode=file_info.get("mode"),
        path=file_info.get("path"),
        permissions=file_info.get("permissions"),
    )


def _optional_file_info(payload: Optional[Dict[str, Any]]) -> Optional[FileInfo]:
    if not isinstance(payload, dict) or not payload:
        return None
    return _file_info_from_dict(payload)


def _find_payload(
    path: str,
    pattern: Optional[str],
    glob: Optional[str],
    regex: bool,
    case_sensitive: bool,
    include_hidden: bool,
    max_results: Optional[int],
    max_depth: Optional[int],
) -> Dict[str, Any]:
    """Validate and build the ``files/find`` request body."""
    _validate_path(path)
    if not pattern and not glob:
        raise ValueError("at least one of pattern or glob must be provided")
    payload: Dict[str, Any] = {
        "path": path,
        "regex": bool(regex),
        "case_sensitive": bool(case_sensitive),
        "include_hidden": bool(include_hidden),
    }
    if pattern:
        payload["pattern"] = pattern
    if glob:
        payload["glob"] = glob
    if max_results is not None:
        if max_results <= 0:
            raise ValueError("max_results must be positive")
        payload["max_results"] = int(max_results)
    if max_depth is not None:
        if max_depth <= 0:
            raise ValueError("max_depth must be positive")
        payload["max_depth"] = int(max_depth)
    return payload


def _replace_payload(
    path: str,
    pattern: str,
    replacement: str,
    glob: Optional[str],
    regex: bool,
    case_sensitive: bool,
    include_hidden: bool,
    max_depth: Optional[int],
    dry_run: bool,
) -> Dict[str, Any]:
    """Validate and build the ``files/replace`` request body."""
    _validate_path(path)
    if not pattern:
        raise ValueError("pattern must not be empty")
    payload: Dict[str, Any] = {
        "path": path,
        "pattern": pattern,
        "replacement": replacement,
        "regex": bool(regex),
        "case_sensitive": bool(case_sensitive),
        "include_hidden": bool(include_hidden),
        "dry_run": bool(dry_run),
    }
    if glob:
        payload["glob"] = glob
    if max_depth is not None:
        if max_depth <= 0:
            raise ValueError("max_depth must be positive")
        payload["max_depth"] = int(max_depth)
    return payload


class RuntimeFileResource:
    """Filesystem operations under ``client.runtime.file``."""

    __slots__ = ("_r",)

    def __init__(self, runtimes: Any):
        self._r = runtimes

    def _req(self, method: str, endpoint: str, data: Optional[Dict[str, Any]] = None, **kwargs: Any):
        return self._r._make_agents_request(method, endpoint, data, **kwargs)

    def read(
        self,
        runtime_id: str,
        path: str,
        offset: Optional[int] = None,
        length: Optional[int] = None,
    ) -> FileReadResponse:
        """Read file contents from the runtime.

        ``offset``/``length`` page a byte range; ``size`` in the response
        reports the file's total size. For whole large files, ``download_file``
        avoids JSON/base64 entirely.
        """
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        data: Dict[str, Any] = {"path": path}
        if offset is not None:
            data["offset"] = offset
        if length is not None:
            data["length"] = length
        with telemetry.runtime_span("file.read", runtime_id) as span:
            response = self._req("POST", f"runtime/{runtime_id}/files/read", data)
            result = response.json()
            parsed = _file_read_response(result, path)
            if span is not None:
                telemetry.record_outputs(span, {"path": path, "size": parsed.size})
            return parsed

    def write(
        self,
        runtime_id: str,
        path: str,
        content: str,
        append: bool = False,
    ) -> FileWriteResponse:
        """Write text content, creating or replacing the file.

        ``append=True`` extends the file instead. Content that would exceed
        the JSON request cap is routed through the binary upload endpoint
        automatically — callers never see a size error.
        """
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        # Escapes inflate the JSON body past the raw content length, so
        # measure the encoded form before choosing the transport.
        if _json_nbytes(content) > WRITE_JSON_MAX_BYTES:
            written = self.upload(runtime_id, path, content.encode("utf-8"), append=append)
            return FileWriteResponse(
                message="File written", path=written.path, bytes_written=written.size
            )
        payload: Dict[str, Any] = {"path": path, "content": content}
        if append:
            payload["append"] = True
        with telemetry.runtime_span("file.write", runtime_id) as span:
            response = self._req("POST", f"runtime/{runtime_id}/files/write", payload)
            result = response.json()
            if span is not None:
                telemetry.record_outputs(span, {"path": path, "size": len(content)})
            return FileWriteResponse(**result)

    def delete(self, runtime_id: str, path: str, recursive: bool = False) -> FileDeleteResponse:
        """Delete a file or directory.

        Args:
            runtime_id: Target runtime ID.
            path: Absolute path to delete.
            recursive: Required to delete a directory and its contents.
        """
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        payload = {"path": path, "recursive": recursive}
        with telemetry.runtime_span("file.delete", runtime_id) as span:
            response = self._req("POST", f"runtime/{runtime_id}/files/delete", payload)
            result = response.json()
            if span is not None:
                telemetry.record_outputs(span, {"path": path})
            return FileDeleteResponse(**result)

    def list(self, runtime_id: str, path: str) -> FileListResponse:
        """List files and directories at ``path``."""
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        payload = {"path": path}
        with telemetry.runtime_span("file.list", runtime_id) as span:
            response = self._req("POST", f"runtime/{runtime_id}/files/list", payload)
            result = response.json()
            files = [_file_info_from_dict(f) for f in result.get("files", ())]
            if span is not None:
                telemetry.record_outputs(
                    span,
                    {"path": path, "count": len(files), "names": [f.name for f in files[:32]]},
                )
            return FileListResponse(files=files)

    def upload(
        self,
        runtime_id: str,
        path: str,
        data: Union[str, bytes, BinaryIO],
        user: Optional[str] = None,
        mode: Optional[int] = None,
        append: bool = False,
    ) -> WriteResult:
        """Write raw content through the streaming upload endpoint.

        Bytes are the request body — no multipart framing and no per-part
        buffering at any hop. ``append=True`` extends the destination
        instead of replacing it. A payload larger than the per-request cap
        is split into sequential appended requests and still lands as one
        file. File-like objects are read a part at a time, so the payload
        never needs to sit in memory.
        """
        _validate_runtime_id(runtime_id)
        filename = os.path.basename(path)
        base: Dict[str, str] = {"path": path}
        if user:
            base["username"] = user
        if mode is not None:
            base["mode"] = _format_mode(mode)
        written: Optional[WriteResult] = None
        with telemetry.runtime_span("file.upload", runtime_id) as span:
            if isinstance(data, (bytes, str)):
                content = data.encode("utf-8") if isinstance(data, str) else data
                chunks = max(1, -(-len(content) // UPLOAD_CHUNK_BYTES))
                if not append and len(content) >= UPLOAD_PARALLEL_MIN_BYTES:
                    written = self._upload_parallel(runtime_id, base, content, path, filename)
                else:
                    for index in range(chunks):
                        part = (
                            content[index * UPLOAD_CHUNK_BYTES : (index + 1) * UPLOAD_CHUNK_BYTES]
                            if chunks > 1
                            else content
                        )
                        written = self._upload_part(runtime_id, base, part, index, append, path, filename, len(content))
            else:
                index = 0
                total = 0
                while True:
                    part = data.read(UPLOAD_CHUNK_BYTES)
                    if not part and index > 0:
                        break
                    total += len(part)
                    written = self._upload_part(runtime_id, base, part, index, append, path, filename, total)
                    index += 1
                chunks = index
            if span is not None:
                telemetry.record_outputs(
                    span,
                    {
                        "path": written.path,
                        "size": written.size,
                        "name": written.name,
                        "chunks": chunks,
                    },
                )
            return written

    def _upload_part(
        self,
        runtime_id: str,
        base: Dict[str, str],
        part: bytes,
        index: int,
        append: bool,
        path: str,
        filename: str,
        total: int,
        offset: Optional[int] = None,
    ) -> WriteResult:
        """One raw upload request: the part bytes are the whole body."""
        params = dict(base)
        if offset is not None:
            # A positioned range lands at its absolute offset — mutually
            # exclusive with append at every layer of the chain.
            params["offset"] = str(offset)
        elif index > 0 or append:
            # The first chunk honors the caller's append flag; every
            # later chunk must extend what the previous one wrote.
            params["append"] = "true"
        endpoint = f"runtime/{runtime_id}/upload?{urlencode(params)}"
        response = self._req(
            "POST",
            endpoint,
            data=None,
            content=part,
            headers={"Content-Type": "application/octet-stream"},
        )
        return _write_result_from_upload(response.json(), path, filename, total)

    def _upload_parallel(
        self,
        runtime_id: str,
        base: Dict[str, str],
        content: bytes,
        path: str,
        filename: str,
    ) -> WriteResult:
        """Ranged parallel upload for a large in-memory payload.

        Disjoint absolute ranges write in parallel: the first range lands
        serially so no writer races the file's creation, and every later
        range carries its own position — completion order is irrelevant
        because the ranges never overlap, and retrying a range is idempotent
        because an absolute write always lands the same bytes.
        """
        total = len(content)
        range_bytes = min(UPLOAD_CHUNK_BYTES, -(-total // UPLOAD_PARALLEL_STREAMS))
        ranges = -(-total // range_bytes)

        def write_range(index: int) -> WriteResult:
            part = content[index * range_bytes : (index + 1) * range_bytes]
            offset = index * range_bytes if index > 0 else None
            return self._upload_part(runtime_id, base, part, index, False, path, filename, total, offset)

        written = write_range(0)
        with ThreadPoolExecutor(max_workers=min(UPLOAD_PARALLEL_STREAMS, ranges - 1)) as pool:
            futures = [pool.submit(write_range, index) for index in range(1, ranges)]
            for future in futures:
                written = future.result()
        return written

    def write_many(
        self,
        runtime_id: str,
        entries: List[WriteEntry],
        user: Optional[str] = None,
        concurrency: int = DEFAULT_WRITE_CONCURRENCY,
        append: bool = False,
    ) -> WriteFilesResponse:
        """Write several files, each to its own destination path.

        Every entry names its own absolute destination and may carry its own
        permission bits. Entries are sent concurrently, ``concurrency`` at a
        time, and the results come back in the order the entries were given.

        When some files are written and others are rejected, ``partial_failure``
        is set and each rejected entry carries its own ``error``. When every
        entry is rejected, the first failure is raised, since that means the
        batch as a whole did not apply.
        """
        if not entries:
            return WriteFilesResponse(files=[], partial_failure=False)
        _validate_write_many(entries, runtime_id, concurrency)

        results: List[Optional[WriteResult]] = [None] * len(entries)
        failures: List[Optional[GravixLayerError]] = [None] * len(entries)

        def write_one(index: int) -> None:
            entry = entries[index]
            try:
                results[index] = self.upload(
                    runtime_id, entry.path, entry.data, user=user, mode=entry.mode, append=append
                )
            except GravixLayerConnectionError:
                # The transport failed, so this says nothing about one file.
                raise
            except GravixLayerError as error:
                failures[index] = error
                results[index] = _write_many_failure(entry, error)

        with telemetry.runtime_span("file.write_many", runtime_id) as span:
            workers = min(concurrency, len(entries))
            if workers == 1:
                for index in range(len(entries)):
                    write_one(index)
            elif telemetry._spans_active():
                # Each worker runs under its own copy of the calling context so
                # that the spans it opens stay children of this one. The copies
                # are taken here, on the calling thread, because a single
                # context cannot be entered from two threads at once.
                contexts = [contextvars.copy_context() for _ in entries]
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [
                        pool.submit(contexts[index].run, write_one, index)
                        for index in range(len(entries))
                    ]
                    for future in futures:
                        future.result()
            else:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [
                        pool.submit(write_one, index) for index in range(len(entries))
                    ]
                    for future in futures:
                        future.result()

            file_results = [result for result in results if result is not None]
            failed = [error for error in failures if error is not None]
            if len(failed) == len(entries):
                raise failed[0]

            partial_failure = bool(failed)
            written = WriteFilesResponse(files=file_results, partial_failure=partial_failure)
            if span is not None:
                telemetry.record_outputs(
                    span,
                    {
                        "count": len(file_results),
                        "partial_failure": partial_failure,
                        "paths": [f.path for f in file_results[:32]],
                    },
                )
                if partial_failure:
                    telemetry.mark_span_error(span, "partial_failure")
            return written

    def create_directory(
        self,
        runtime_id: str,
        path: str,
        *,
        recursive: bool = True,
        mode: Optional[str] = None,
    ) -> DirectoryCreateResponse:
        """Create a directory using the native filesystem path (no shell ``mkdir``)."""
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        payload: Dict[str, Any] = {"path": path, "recursive": recursive}
        if mode is not None:
            payload["mode"] = mode
        with telemetry.runtime_span("file.create_directory", runtime_id) as span:
            response = self._req("POST", f"runtime/{runtime_id}/files/create-directory", payload)
            result = response.json()
            created = DirectoryCreateResponse(
                message=str(result.get("message", "Directory created successfully")),
                path=result.get("path", path),
                success=result.get("success"),
            )
            if span is not None:
                telemetry.record_outputs(
                    span, {"path": created.path, "success": created.success, "message": created.message}
                )
            return created

    def get_info(self, runtime_id: str, path: str) -> FileGetInfoResponse:
        """Return stat metadata (permissions, size, mtime, etc.) for a path."""
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        payload = {"path": path}
        with telemetry.runtime_span("file.get_info", runtime_id) as span:
            response = self._req("POST", f"runtime/{runtime_id}/files/info", payload)
            result = response.json()
            if not result.get("exists"):
                info = FileGetInfoResponse(exists=False, info=None)
            else:
                info_raw = result.get("info") or {}
                info = FileGetInfoResponse(exists=True, info=_file_info_from_dict(info_raw))
            if span is not None:
                telemetry.record_outputs(span, {"path": path, "exists": info.exists})
            return info

    def set_permissions(self, runtime_id: str, path: str, mode: str) -> SetPermissionsResponse:
        """Set Unix permission bits using an octal string (e.g. ``\"644\"`` or ``\"0755\"``)."""
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        if not str(mode).strip():
            raise ValueError("mode must be a non-empty chmod-style octal string")
        payload = {"path": path, "mode": mode}
        with telemetry.runtime_span("file.set_permissions", runtime_id) as span:
            response = self._req("POST", f"runtime/{runtime_id}/files/set-mode", payload)
            result = response.json()
            perms = SetPermissionsResponse(
                message=str(result.get("message", "")), success=bool(result.get("success", True))
            )
            if span is not None:
                telemetry.record_outputs(span, {"path": path, "mode": mode, "success": perms.success})
            return perms

    def move(
        self, runtime_id: str, source: str, destination: str, overwrite: bool = False
    ) -> FileMoveResponse:
        """Move or rename a path inside the runtime.

        Uses the guest's native ``rename`` syscall when source and destination share a
        filesystem, falling back to a copy plus unlink across filesystems.

        Args:
            runtime_id: Target runtime ID.
            source: Existing absolute path.
            destination: New absolute path.
            overwrite: Replace ``destination`` if it already exists.
        """
        _validate_runtime_id(runtime_id)
        _validate_path(source)
        _validate_path(destination)
        payload = {"source": source, "destination": destination, "overwrite": overwrite}
        with telemetry.runtime_span("file.move", runtime_id) as span:
            response = self._req("POST", f"runtime/{runtime_id}/files/move", payload)
            result = response.json()
            moved = FileMoveResponse(
                success=bool(result.get("success", True)),
                source=source,
                destination=destination,
                entry=_optional_file_info(result.get("entry")),
            )
            if span is not None:
                telemetry.record_outputs(span, {"destination": destination, "success": moved.success})
            return moved

    def copy(
        self,
        runtime_id: str,
        source: str,
        destination: str,
        recursive: bool = False,
        overwrite: bool = False,
    ) -> FileCopyResponse:
        """Copy a file or directory inside the runtime.

        Args:
            runtime_id: Target runtime ID.
            source: Existing absolute path.
            destination: Destination absolute path.
            recursive: Required to copy a directory tree.
            overwrite: Replace ``destination`` if it already exists.
        """
        _validate_runtime_id(runtime_id)
        _validate_path(source)
        _validate_path(destination)
        payload = {
            "source": source,
            "destination": destination,
            "recursive": recursive,
            "overwrite": overwrite,
        }
        with telemetry.runtime_span("file.copy", runtime_id) as span:
            response = self._req("POST", f"runtime/{runtime_id}/files/copy", payload)
            result = response.json()
            copied = FileCopyResponse(
                success=bool(result.get("success", True)),
                source=source,
                destination=destination,
                entry=_optional_file_info(result.get("entry")),
            )
            if span is not None:
                telemetry.record_outputs(span, {"destination": destination, "success": copied.success})
            return copied

    def chown(
        self,
        runtime_id: str,
        path: str,
        user: Optional[str] = None,
        group: Optional[str] = None,
        recursive: bool = False,
    ) -> ChangeOwnerResponse:
        """Change the owning user and/or group of a path.

        At least one of ``user`` or ``group`` must be supplied. Names are resolved
        inside the guest, so both names and numeric IDs are accepted.
        """
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        if not (user or group):
            raise ValueError("at least one of user or group must be provided")
        payload: Dict[str, Any] = {"path": path, "recursive": recursive}
        if user:
            payload["user"] = user
        if group:
            payload["group"] = group
        with telemetry.runtime_span("file.chown", runtime_id) as span:
            response = self._req("POST", f"runtime/{runtime_id}/files/chown", payload)
            result = response.json()
            owner = ChangeOwnerResponse(
                success=bool(result.get("success", True)),
                path=path,
                message=str(result.get("message", "")),
            )
            if span is not None:
                telemetry.record_outputs(span, {"path": path, "success": owner.success})
            return owner

    def watch(
        self,
        runtime_id: str,
        path: str,
        recursive: bool = False,
        on_event: Optional[Callable[[WatchEvent], None]] = None,
    ) -> Iterator[WatchEvent]:
        """Watch a directory for filesystem changes.

        Yields :class:`~gravixlayer.types.runtime.WatchEvent` objects as they occur.
        The first event is always ``start``, which confirms the watch is armed; only
        after receiving it are subsequent changes guaranteed to be observed.

        The stream is open ended: iterate it for as long as you want notifications and
        break out (or close the generator) to stop watching. The underlying HTTP
        response is always released.

        Args:
            runtime_id: Target runtime ID.
            path: Absolute directory path to watch.
            recursive: Also watch subdirectories, including ones created later.
            on_event: Optional callable invoked with each event before it is yielded.

        Example:
            >>> for event in client.runtime.file.watch(rid, "/workspace", recursive=True):
            ...     if event.type == "write":
            ...         print("changed:", event.path)
        """
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        payload = {"path": path, "recursive": recursive}
        return self._watch_stream(runtime_id, payload, on_event)

    def _watch_stream(
        self,
        runtime_id: str,
        payload: Dict[str, Any],
        on_event: Optional[Callable[[WatchEvent], None]],
    ) -> Iterator[WatchEvent]:
        response = self._req("POST", f"runtime/{runtime_id}/files/watch", payload, stream=True)
        try:
            for raw in iter_sse_payloads(response.iter_lines()):
                try:
                    evt = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if evt.get("type") == "error":
                    raise GravixLayerError(str(evt.get("message") or "filesystem watch failed"))
                event = WatchEvent.from_api(evt)
                if on_event is not None:
                    on_event(event)
                yield event
        finally:
            response.close()

    def find(
        self,
        runtime_id: str,
        path: str,
        pattern: Optional[str] = None,
        glob: Optional[str] = None,
        *,
        regex: bool = False,
        case_sensitive: bool = False,
        include_hidden: bool = False,
        max_results: Optional[int] = None,
        max_depth: Optional[int] = None,
    ) -> FileFindResponse:
        """Find files by name glob and/or content pattern.

        The search runs natively inside the guest: no shell, no ``find`` and no
        ``grep`` process is spawned. Binary files and files above the guest's size
        ceiling are skipped, and directory symlinks are never followed.

        Supply ``glob`` to select which files are considered (``"*.py"``), and/or
        ``pattern`` to match their contents. With ``glob`` alone you get one match
        per file with ``line == 0``. With ``pattern`` you get one match per matching
        line.

        Args:
            runtime_id: Target runtime ID.
            path: Absolute directory to search under.
            pattern: Content pattern. Literal by default; set ``regex`` for a regex.
            glob: Shell-style name pattern applied to the path relative to ``path``.
            regex: Treat ``pattern`` as a regular expression.
            case_sensitive: Match case exactly. Defaults to case-insensitive.
            include_hidden: Descend into and match dot-files.
            max_results: Stop after this many matches. Server-capped.
            max_depth: Directory recursion limit. Server-capped.

        Returns:
            :class:`~gravixlayer.types.runtime.FileFindResponse`.

        Example:
            >>> hits = client.runtime.file.find(rid, "/workspace", "TODO", glob="*.py")
            >>> for m in hits:
            ...     print(f"{m.path}:{m.line}: {m.content}")
        """
        _validate_runtime_id(runtime_id)
        payload = _find_payload(
            path, pattern, glob, regex, case_sensitive, include_hidden, max_results, max_depth
        )
        with telemetry.runtime_span("file.find", runtime_id) as span:
            response = self._req("POST", f"runtime/{runtime_id}/files/find", payload)
            found = FileFindResponse.from_api(response.json())
            if span is not None:
                telemetry.record_outputs(
                    span,
                    {
                        "matches": len(found.matches),
                        "truncated": found.truncated,
                        "files_scanned": found.files_scanned,
                    },
                )
            return found

    def replace(
        self,
        runtime_id: str,
        path: str,
        pattern: str,
        replacement: str,
        glob: Optional[str] = None,
        *,
        regex: bool = False,
        case_sensitive: bool = False,
        include_hidden: bool = False,
        max_depth: Optional[int] = None,
        dry_run: bool = False,
    ) -> FileReplaceResponse:
        """Replace a pattern across every matching file, in place.

        Each file is rewritten through a temporary sibling and renamed into place,
        so a reader never observes a partially written file. Mode and ownership are
        preserved. Set ``dry_run`` to count replacements without writing anything.

        Args:
            runtime_id: Target runtime ID.
            path: Absolute directory to search under.
            pattern: Pattern to replace. Literal by default; set ``regex`` for a regex.
            replacement: Replacement text. With ``regex`` it may reference capture
                groups as ``$1``; without it the text is inserted verbatim.
            glob: Shell-style name pattern limiting which files are rewritten.
            regex: Treat ``pattern`` as a regular expression.
            case_sensitive: Match case exactly. Defaults to case-insensitive.
            include_hidden: Descend into and match dot-files.
            max_depth: Directory recursion limit. Server-capped.
            dry_run: Report counts without modifying any file.

        Returns:
            :class:`~gravixlayer.types.runtime.FileReplaceResponse`.

        Example:
            >>> res = client.runtime.file.replace(rid, "/workspace", "v1", "v2", glob="*.py")
            >>> print(res.total_replacements, "replacements in", len(res.files), "files")
        """
        _validate_runtime_id(runtime_id)
        payload = _replace_payload(
            path, pattern, replacement, glob, regex, case_sensitive, include_hidden, max_depth, dry_run
        )
        with telemetry.runtime_span("file.replace", runtime_id) as span:
            response = self._req("POST", f"runtime/{runtime_id}/files/replace", payload)
            replaced = FileReplaceResponse.from_api(response.json())
            if span is not None:
                telemetry.record_outputs(
                    span,
                    {
                        "files": len(replaced.files),
                        "total_replacements": replaced.total_replacements,
                        "files_scanned": replaced.files_scanned,
                    },
                )
            return replaced

    def upload_file(self, runtime_id: str, file: BinaryIO, path: Optional[str] = None) -> FileUploadResponse:
        """Upload a file object through the streaming ``POST .../upload`` endpoint.

        Reads stream as the raw request body in part-sized pieces — no
        multipart framing and no per-part buffering at any hop. A file
        larger than the per-request cap lands as one file through
        sequential appended requests, so the whole payload never needs to
        sit in memory.
        """
        _validate_runtime_id(runtime_id)
        uploaded: Optional[FileUploadResponse] = None
        with telemetry.runtime_span("file.upload_file", runtime_id) as span:
            index = 0
            while True:
                part = file.read(UPLOAD_CHUNK_BYTES)
                if not part and index > 0:
                    break
                # Every chunk after the first extends what the previous one
                # wrote; each names the same destination so the server
                # resolves the same file.
                params = {}
                if path:
                    params["path"] = path
                if index > 0:
                    params["append"] = "true"
                endpoint = f"runtime/{runtime_id}/upload"
                if params:
                    endpoint += f"?{urlencode(params)}"
                response = self._req(
                    "POST",
                    endpoint,
                    data=None,
                    content=part,
                    headers={"Content-Type": "application/octet-stream"},
                )
                uploaded = FileUploadResponse(**response.json())
                index += 1
            if span is not None:
                telemetry.record_outputs(
                    span, {"path": path or getattr(uploaded, "path", None), "chunks": index}
                )
            return uploaded

    def download_file(
        self,
        runtime_id: str,
        path: str,
        offset: Optional[int] = None,
        length: Optional[int] = None,
    ) -> bytes:
        """Download a file's raw bytes.

        ``offset``/``length`` page a byte range. With no ``length`` (or
        ``0``), the download pages fixed-size reads and joins them — whole
        files of any size come back in one call. A short or empty read ends
        the sequence.
        """
        _validate_runtime_id(runtime_id)
        _validate_path(path)

        def _get(off: int, span_length: Optional[int]) -> bytes:
            params: Dict[str, Any] = {"path": path}
            if off:
                params["offset"] = off
            if span_length is not None:
                params["length"] = span_length
            endpoint = f"runtime/{runtime_id}/download?{urlencode(params)}"
            return self._req("GET", endpoint).content

        with telemetry.runtime_span("file.download", runtime_id) as span:
            if length is not None and length > 0:
                content = _get(offset or 0, length)
            else:
                # The first chunk is the probe: a short read ends the file
                # in one round trip — the exact small-file cost the serial
                # loop always paid. A full chunk means the file is large, so
                # one stat pins the exact size and the remaining ranges are
                # exact: no speculative reads, no termination guessing.
                # Ranges are absolute, so concurrent readers never interfere
                # and ordered assembly is trivially correct. Parallelism is
                # what fills a long-fat pipe a single stream cannot.
                start = offset or 0
                first = _get(start, DOWNLOAD_CHUNK_BYTES)
                if len(first) < DOWNLOAD_CHUNK_BYTES:
                    content = first
                else:
                    try:
                        size = self._file_size(runtime_id, path)
                    except Exception:
                        size = None
                    if size is None or size < start + len(first):
                        # No size — or a stat inconsistent with what the
                        # probe already read, as virtual filesystems report
                        # size 0 for files that yield content: fall back to
                        # serial paging for the remainder rather than
                        # trusting a size that cannot be true.
                        parts = [first]
                        at = start + len(first)
                        while True:
                            part = _get(at, DOWNLOAD_CHUNK_BYTES)
                            parts.append(part)
                            at += len(part)
                            if len(part) < DOWNLOAD_CHUNK_BYTES:
                                break
                        content = b"".join(parts)
                    else:
                        end = size
                        ranges = [
                            (at, min(DOWNLOAD_CHUNK_BYTES, end - at))
                            for at in range(start + len(first), end, DOWNLOAD_CHUNK_BYTES)
                            if end - at > 0
                        ]
                        with ThreadPoolExecutor(max_workers=DOWNLOAD_PARALLEL_STREAMS) as pool:
                            rest = list(pool.map(lambda r: _get(r[0], r[1]), ranges))
                        content = b"".join([first, *rest])
            if span is not None:
                telemetry.record_outputs(span, {"path": path, "size": len(content)})
            return content

    def _file_size(self, runtime_id: str, path: str) -> Optional[int]:
        """Exact size of a regular file, or None when unknown/not a file."""
        info = self.get_info(runtime_id, path)
        if info.exists and info.info is not None and not info.info.is_dir:
            if isinstance(info.info.size, int) and info.info.size >= 0:
                return info.info.size
        return None

    @staticmethod
    def _coerce_to_bytes(data: Union[str, bytes, BinaryIO]) -> bytes:
        if isinstance(data, str):
            return data.encode("utf-8")
        if isinstance(data, bytes):
            return data
        if hasattr(data, "read"):
            return data.read()
        raise TypeError(f"Expected str, bytes, or file-like object, got {type(data).__name__}")


class AsyncRuntimeFileResource:
    """Async filesystem operations under ``await client.runtime.file.*``."""

    __slots__ = ("_r",)

    def __init__(self, runtimes: Any):
        self._r = runtimes

    async def _req(self, method: str, endpoint: str, data: Optional[Dict[str, Any]] = None, **kwargs: Any):
        return await self._r._make_agents_request(method, endpoint, data, **kwargs)

    async def read(
        self,
        runtime_id: str,
        path: str,
        offset: Optional[int] = None,
        length: Optional[int] = None,
    ) -> FileReadResponse:
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        payload: Dict[str, Any] = {"path": path}
        if offset is not None:
            payload["offset"] = offset
        if length is not None:
            payload["length"] = length
        with telemetry.runtime_span("file.read", runtime_id) as span:
            response = await self._req("POST", f"runtime/{runtime_id}/files/read", payload)
            result = response.json()
            parsed = _file_read_response(result, path)
            if span is not None:
                telemetry.record_outputs(span, {"path": path, "size": parsed.size})
            return parsed

    async def write(
        self,
        runtime_id: str,
        path: str,
        content: str,
        append: bool = False,
    ) -> FileWriteResponse:
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        # Escapes inflate the JSON body past the raw content length, so
        # measure the encoded form before choosing the transport.
        if _json_nbytes(content) > WRITE_JSON_MAX_BYTES:
            written = await self.upload(
                runtime_id, path, content.encode("utf-8"), append=append
            )
            return FileWriteResponse(
                message="File written", path=written.path, bytes_written=written.size
            )
        payload: Dict[str, Any] = {"path": path, "content": content}
        if append:
            payload["append"] = True
        with telemetry.runtime_span("file.write", runtime_id) as span:
            response = await self._req("POST", f"runtime/{runtime_id}/files/write", payload)
            result = response.json()
            if span is not None:
                telemetry.record_outputs(span, {"path": path, "size": len(content)})
            return FileWriteResponse(**result)

    async def delete(
        self, runtime_id: str, path: str, recursive: bool = False
    ) -> FileDeleteResponse:
        """Delete a file or directory.

        Args:
            runtime_id: Target runtime ID.
            path: Absolute path to delete.
            recursive: Required to delete a directory and its contents.
        """
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        payload = {"path": path, "recursive": recursive}
        with telemetry.runtime_span("file.delete", runtime_id) as span:
            response = await self._req("POST", f"runtime/{runtime_id}/files/delete", payload)
            result = response.json()
            if span is not None:
                telemetry.record_outputs(span, {"path": path})
            return FileDeleteResponse(**result)

    async def list(self, runtime_id: str, path: str) -> FileListResponse:
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        payload = {"path": path}
        with telemetry.runtime_span("file.list", runtime_id) as span:
            response = await self._req("POST", f"runtime/{runtime_id}/files/list", payload)
            result = response.json()
            files = [_file_info_from_dict(f) for f in result.get("files", ())]
            if span is not None:
                telemetry.record_outputs(
                    span,
                    {"path": path, "count": len(files), "names": [f.name for f in files[:32]]},
                )
            return FileListResponse(files=files)

    async def upload(
        self,
        runtime_id: str,
        path: str,
        data: Union[str, bytes, BinaryIO],
        user: Optional[str] = None,
        mode: Optional[int] = None,
        append: bool = False,
    ) -> WriteResult:
        _validate_runtime_id(runtime_id)
        filename = os.path.basename(path)
        base: Dict[str, str] = {"path": path}
        if user:
            base["username"] = user
        if mode is not None:
            base["mode"] = _format_mode(mode)
        written: Optional[WriteResult] = None
        with telemetry.runtime_span("file.upload", runtime_id) as span:
            if isinstance(data, (bytes, str)):
                content = data.encode("utf-8") if isinstance(data, str) else data
                chunks = max(1, -(-len(content) // UPLOAD_CHUNK_BYTES))
                if not append and len(content) >= UPLOAD_PARALLEL_MIN_BYTES:
                    written = await self._upload_parallel(runtime_id, base, content, path, filename)
                else:
                    for index in range(chunks):
                        part = (
                            content[index * UPLOAD_CHUNK_BYTES : (index + 1) * UPLOAD_CHUNK_BYTES]
                            if chunks > 1
                            else content
                        )
                        written = await self._upload_part(runtime_id, base, part, index, append, path, filename, len(content))
            else:
                index = 0
                total = 0
                while True:
                    part = data.read(UPLOAD_CHUNK_BYTES)
                    if not part and index > 0:
                        break
                    total += len(part)
                    written = await self._upload_part(runtime_id, base, part, index, append, path, filename, total)
                    index += 1
                chunks = index
            if span is not None:
                telemetry.record_outputs(
                    span,
                    {
                        "path": written.path,
                        "size": written.size,
                        "name": written.name,
                        "chunks": chunks,
                    },
                )
            return written

    async def _upload_part(
        self,
        runtime_id: str,
        base: Dict[str, str],
        part: bytes,
        index: int,
        append: bool,
        path: str,
        filename: str,
        total: int,
        offset: Optional[int] = None,
    ) -> WriteResult:
        """One raw upload request: the part bytes are the whole body."""
        params = dict(base)
        if offset is not None:
            # A positioned range lands at its absolute offset — mutually
            # exclusive with append at every layer of the chain.
            params["offset"] = str(offset)
        elif index > 0 or append:
            # The first chunk honors the caller's append flag; every
            # later chunk must extend what the previous one wrote.
            params["append"] = "true"
        endpoint = f"runtime/{runtime_id}/upload?{urlencode(params)}"
        response = await self._req(
            "POST",
            endpoint,
            data=None,
            content=part,
            headers={"Content-Type": "application/octet-stream"},
        )
        return _write_result_from_upload(response.json(), path, filename, total)

    async def _upload_parallel(
        self,
        runtime_id: str,
        base: Dict[str, str],
        content: bytes,
        path: str,
        filename: str,
    ) -> WriteResult:
        """Ranged parallel upload for a large in-memory payload.

        Disjoint absolute ranges write in parallel: the first range lands
        serially so no writer races the file's creation, and every later
        range carries its own position — completion order is irrelevant
        because the ranges never overlap, and retrying a range is idempotent
        because an absolute write always lands the same bytes.
        """
        total = len(content)
        range_bytes = min(UPLOAD_CHUNK_BYTES, -(-total // UPLOAD_PARALLEL_STREAMS))
        ranges = -(-total // range_bytes)

        async def write_range(index: int) -> WriteResult:
            part = content[index * range_bytes : (index + 1) * range_bytes]
            offset = index * range_bytes if index > 0 else None
            return await self._upload_part(runtime_id, base, part, index, False, path, filename, total, offset)

        written = await write_range(0)
        indexes = iter(range(1, ranges))

        async def worker() -> WriteResult:
            result = written
            for index in indexes:
                result = await write_range(index)
            return result

        workers = min(UPLOAD_PARALLEL_STREAMS, ranges - 1)
        results = await asyncio.gather(*[worker() for _ in range(workers)])
        if results:
            written = results[-1]
        return written

    async def write_many(
        self,
        runtime_id: str,
        entries: List[WriteEntry],
        user: Optional[str] = None,
        concurrency: int = DEFAULT_WRITE_CONCURRENCY,
        append: bool = False,
    ) -> WriteFilesResponse:
        """Write several files, each to its own destination path.

        Every entry names its own absolute destination and may carry its own
        permission bits. Entries are sent concurrently, ``concurrency`` at a
        time, and the results come back in the order the entries were given.

        When some files are written and others are rejected, ``partial_failure``
        is set and each rejected entry carries its own ``error``. When every
        entry is rejected, the first failure is raised, since that means the
        batch as a whole did not apply.
        """
        if not entries:
            return WriteFilesResponse(files=[], partial_failure=False)
        _validate_write_many(entries, runtime_id, concurrency)

        results: List[Optional[WriteResult]] = [None] * len(entries)
        failures: List[Optional[GravixLayerError]] = [None] * len(entries)
        limit = asyncio.Semaphore(min(concurrency, len(entries)))

        async def write_one(index: int) -> None:
            entry = entries[index]
            async with limit:
                try:
                    results[index] = await self.upload(
                        runtime_id, entry.path, entry.data, user=user, mode=entry.mode,
                        append=append,
                    )
                except GravixLayerConnectionError:
                    # The transport failed, so this says nothing about one file.
                    raise
                except GravixLayerError as error:
                    failures[index] = error
                    results[index] = _write_many_failure(entry, error)

        with telemetry.runtime_span("file.write_many", runtime_id) as span:
            await asyncio.gather(*(write_one(index) for index in range(len(entries))))

            file_results = [result for result in results if result is not None]
            failed = [error for error in failures if error is not None]
            if len(failed) == len(entries):
                raise failed[0]

            partial_failure = bool(failed)
            written = WriteFilesResponse(files=file_results, partial_failure=partial_failure)
            if span is not None:
                telemetry.record_outputs(
                    span,
                    {
                        "count": len(file_results),
                        "partial_failure": partial_failure,
                        "paths": [f.path for f in file_results[:32]],
                    },
                )
                if partial_failure:
                    telemetry.mark_span_error(span, "partial_failure")
            return written

    async def create_directory(
        self,
        runtime_id: str,
        path: str,
        *,
        recursive: bool = True,
        mode: Optional[str] = None,
    ) -> DirectoryCreateResponse:
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        payload: Dict[str, Any] = {"path": path, "recursive": recursive}
        if mode is not None:
            payload["mode"] = mode
        with telemetry.runtime_span("file.create_directory", runtime_id) as span:
            response = await self._req("POST", f"runtime/{runtime_id}/files/create-directory", payload)
            result = response.json()
            created = DirectoryCreateResponse(
                message=str(result.get("message", "Directory created successfully")),
                path=result.get("path", path),
                success=result.get("success"),
            )
            if span is not None:
                telemetry.record_outputs(
                    span, {"path": created.path, "success": created.success, "message": created.message}
                )
            return created

    async def get_info(self, runtime_id: str, path: str) -> FileGetInfoResponse:
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        payload = {"path": path}
        with telemetry.runtime_span("file.get_info", runtime_id) as span:
            response = await self._req("POST", f"runtime/{runtime_id}/files/info", payload)
            result = response.json()
            if not result.get("exists"):
                info = FileGetInfoResponse(exists=False, info=None)
            else:
                info_raw = result.get("info") or {}
                info = FileGetInfoResponse(exists=True, info=_file_info_from_dict(info_raw))
            if span is not None:
                telemetry.record_outputs(span, {"path": path, "exists": info.exists})
            return info

    async def set_permissions(self, runtime_id: str, path: str, mode: str) -> SetPermissionsResponse:
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        if not str(mode).strip():
            raise ValueError("mode must be a non-empty chmod-style octal string")
        payload = {"path": path, "mode": mode}
        with telemetry.runtime_span("file.set_permissions", runtime_id) as span:
            response = await self._req("POST", f"runtime/{runtime_id}/files/set-mode", payload)
            result = response.json()
            perms = SetPermissionsResponse(
                message=str(result.get("message", "")), success=bool(result.get("success", True))
            )
            if span is not None:
                telemetry.record_outputs(span, {"path": path, "mode": mode, "success": perms.success})
            return perms

    async def move(
        self, runtime_id: str, source: str, destination: str, overwrite: bool = False
    ) -> FileMoveResponse:
        """Move or rename a path inside the runtime."""
        _validate_runtime_id(runtime_id)
        _validate_path(source)
        _validate_path(destination)
        payload = {"source": source, "destination": destination, "overwrite": overwrite}
        with telemetry.runtime_span("file.move", runtime_id) as span:
            response = await self._req("POST", f"runtime/{runtime_id}/files/move", payload)
            result = response.json()
            moved = FileMoveResponse(
                success=bool(result.get("success", True)),
                source=source,
                destination=destination,
                entry=_optional_file_info(result.get("entry")),
            )
            if span is not None:
                telemetry.record_outputs(span, {"destination": destination, "success": moved.success})
            return moved

    async def copy(
        self,
        runtime_id: str,
        source: str,
        destination: str,
        recursive: bool = False,
        overwrite: bool = False,
    ) -> FileCopyResponse:
        """Copy a file or directory inside the runtime."""
        _validate_runtime_id(runtime_id)
        _validate_path(source)
        _validate_path(destination)
        payload = {
            "source": source,
            "destination": destination,
            "recursive": recursive,
            "overwrite": overwrite,
        }
        with telemetry.runtime_span("file.copy", runtime_id) as span:
            response = await self._req("POST", f"runtime/{runtime_id}/files/copy", payload)
            result = response.json()
            copied = FileCopyResponse(
                success=bool(result.get("success", True)),
                source=source,
                destination=destination,
                entry=_optional_file_info(result.get("entry")),
            )
            if span is not None:
                telemetry.record_outputs(span, {"destination": destination, "success": copied.success})
            return copied

    async def chown(
        self,
        runtime_id: str,
        path: str,
        user: Optional[str] = None,
        group: Optional[str] = None,
        recursive: bool = False,
    ) -> ChangeOwnerResponse:
        """Change the owning user and/or group of a path."""
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        if not (user or group):
            raise ValueError("at least one of user or group must be provided")
        payload: Dict[str, Any] = {"path": path, "recursive": recursive}
        if user:
            payload["user"] = user
        if group:
            payload["group"] = group
        with telemetry.runtime_span("file.chown", runtime_id) as span:
            response = await self._req("POST", f"runtime/{runtime_id}/files/chown", payload)
            result = response.json()
            owner = ChangeOwnerResponse(
                success=bool(result.get("success", True)),
                path=path,
                message=str(result.get("message", "")),
            )
            if span is not None:
                telemetry.record_outputs(span, {"path": path, "success": owner.success})
            return owner

    async def watch(
        self,
        runtime_id: str,
        path: str,
        recursive: bool = False,
        on_event: Optional[Callable[[WatchEvent], Any]] = None,
    ) -> AsyncIterator[WatchEvent]:
        """Watch a directory for filesystem changes.

        Async generator yielding :class:`~gravixlayer.types.runtime.WatchEvent`. The
        first event is always ``start``. ``on_event`` may be a coroutine function.

        Example:
            >>> async for event in client.runtime.file.watch(rid, "/workspace"):
            ...     print(event.type, event.path)
        """
        _validate_runtime_id(runtime_id)
        _validate_path(path)
        payload = {"path": path, "recursive": recursive}

        response = await self._req(
            "POST", f"runtime/{runtime_id}/files/watch", payload, stream=True
        )
        try:
            async for raw in aiter_sse_payloads(response.aiter_lines()):
                try:
                    evt = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if evt.get("type") == "error":
                    raise GravixLayerError(str(evt.get("message") or "filesystem watch failed"))
                event = WatchEvent.from_api(evt)
                if on_event is not None:
                    maybe = on_event(event)
                    if inspect.isawaitable(maybe):
                        await maybe
                yield event
        finally:
            await response.aclose()

    async def find(
        self,
        runtime_id: str,
        path: str,
        pattern: Optional[str] = None,
        glob: Optional[str] = None,
        *,
        regex: bool = False,
        case_sensitive: bool = False,
        include_hidden: bool = False,
        max_results: Optional[int] = None,
        max_depth: Optional[int] = None,
    ) -> FileFindResponse:
        """Find files by name glob and/or content pattern (native guest search)."""
        _validate_runtime_id(runtime_id)
        payload = _find_payload(
            path, pattern, glob, regex, case_sensitive, include_hidden, max_results, max_depth
        )
        with telemetry.runtime_span("file.find", runtime_id) as span:
            response = await self._req("POST", f"runtime/{runtime_id}/files/find", payload)
            found = FileFindResponse.from_api(response.json())
            if span is not None:
                telemetry.record_outputs(
                    span,
                    {
                        "matches": len(found.matches),
                        "truncated": found.truncated,
                        "files_scanned": found.files_scanned,
                    },
                )
            return found

    async def replace(
        self,
        runtime_id: str,
        path: str,
        pattern: str,
        replacement: str,
        glob: Optional[str] = None,
        *,
        regex: bool = False,
        case_sensitive: bool = False,
        include_hidden: bool = False,
        max_depth: Optional[int] = None,
        dry_run: bool = False,
    ) -> FileReplaceResponse:
        """Replace a pattern across every matching file, atomically per file."""
        _validate_runtime_id(runtime_id)
        payload = _replace_payload(
            path, pattern, replacement, glob, regex, case_sensitive, include_hidden, max_depth, dry_run
        )
        with telemetry.runtime_span("file.replace", runtime_id) as span:
            response = await self._req("POST", f"runtime/{runtime_id}/files/replace", payload)
            replaced = FileReplaceResponse.from_api(response.json())
            if span is not None:
                telemetry.record_outputs(
                    span,
                    {
                        "files": len(replaced.files),
                        "total_replacements": replaced.total_replacements,
                        "files_scanned": replaced.files_scanned,
                    },
                )
            return replaced

    async def upload_file(self, runtime_id: str, file: BinaryIO, path: Optional[str] = None) -> FileUploadResponse:
        """Upload a file object through the streaming ``POST .../upload`` endpoint.

        Reads stream as the raw request body in part-sized pieces — no
        multipart framing and no per-part buffering at any hop. A file
        larger than the per-request cap lands as one file through
        sequential appended requests, so the whole payload never needs to
        sit in memory.
        """
        _validate_runtime_id(runtime_id)
        uploaded: Optional[FileUploadResponse] = None
        with telemetry.runtime_span("file.upload_file", runtime_id) as span:
            index = 0
            while True:
                part = file.read(UPLOAD_CHUNK_BYTES)
                if not part and index > 0:
                    break
                # Every chunk after the first extends what the previous one
                # wrote; each names the same destination so the server
                # resolves the same file.
                params = {}
                if path:
                    params["path"] = path
                if index > 0:
                    params["append"] = "true"
                endpoint = f"runtime/{runtime_id}/upload"
                if params:
                    endpoint += f"?{urlencode(params)}"
                response = await self._req(
                    "POST",
                    endpoint,
                    data=None,
                    content=part,
                    headers={"Content-Type": "application/octet-stream"},
                )
                uploaded = FileUploadResponse(**response.json())
                index += 1
            if span is not None:
                telemetry.record_outputs(
                    span, {"path": path or getattr(uploaded, "path", None), "chunks": index}
                )
            return uploaded

    async def download_file(
        self,
        runtime_id: str,
        path: str,
        offset: Optional[int] = None,
        length: Optional[int] = None,
    ) -> bytes:
        """Download a file's raw bytes.

        ``offset``/``length`` page a byte range. With no ``length`` (or
        ``0``), the download pages fixed-size reads and joins them — whole
        files of any size come back in one call. A short or empty read ends
        the sequence.
        """
        _validate_runtime_id(runtime_id)
        _validate_path(path)

        async def _get(off: int, span_length: Optional[int]) -> bytes:
            params: Dict[str, Any] = {"path": path}
            if off:
                params["offset"] = off
            if span_length is not None:
                params["length"] = span_length
            endpoint = f"runtime/{runtime_id}/download?{urlencode(params)}"
            return (await self._req("GET", endpoint)).content

        with telemetry.runtime_span("file.download", runtime_id) as span:
            if length is not None and length > 0:
                content = await _get(offset or 0, length)
            else:
                # Same exact-range design as the sync path: the probe chunk
                # carries data either way, a full probe pins the size with
                # one stat, and the remaining ranges run bounded-parallel.
                start = offset or 0
                first = await _get(start, DOWNLOAD_CHUNK_BYTES)
                if len(first) < DOWNLOAD_CHUNK_BYTES:
                    content = first
                else:
                    try:
                        size = await self._file_size(runtime_id, path)
                    except Exception:
                        size = None
                    if size is None or size < start + len(first):
                        # Same guard as the sync path: a stat inconsistent
                        # with what the probe already read cannot be true.
                        parts = [first]
                        at = start + len(first)
                        while True:
                            part = await _get(at, DOWNLOAD_CHUNK_BYTES)
                            parts.append(part)
                            at += len(part)
                            if len(part) < DOWNLOAD_CHUNK_BYTES:
                                break
                        content = b"".join(parts)
                    else:
                        end = size
                        ranges = [
                            (at, min(DOWNLOAD_CHUNK_BYTES, end - at))
                            for at in range(start + len(first), end, DOWNLOAD_CHUNK_BYTES)
                            if end - at > 0
                        ]
                        gate = asyncio.Semaphore(DOWNLOAD_PARALLEL_STREAMS)

                        async def _ranged(r):
                            async with gate:
                                return await _get(r[0], r[1])

                        rest = await asyncio.gather(*(_ranged(r) for r in ranges))
                        content = b"".join([first, *rest])
            if span is not None:
                telemetry.record_outputs(span, {"path": path, "size": len(content)})
            return content

    async def _file_size(self, runtime_id: str, path: str) -> Optional[int]:
        """Exact size of a regular file, or None when unknown/not a file."""
        info = await self.get_info(runtime_id, path)
        if info.exists and info.info is not None and not info.info.is_dir:
            if isinstance(info.info.size, int) and info.info.size >= 0:
                return info.info.size
        return None

    @staticmethod
    def _coerce_to_bytes(data: Union[str, bytes, BinaryIO]) -> bytes:
        if isinstance(data, str):
            return data.encode("utf-8")
        if isinstance(data, bytes):
            return data
        if hasattr(data, "read"):
            return data.read()
        raise TypeError(f"Expected str, bytes, or file-like object, got {type(data).__name__}")
