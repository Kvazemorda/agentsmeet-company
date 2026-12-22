"""Загрузка и скачивание файлов рабочей части по подписанным ссылкам и уборка каталога файлов.

Это HTTP с потоком байтов мимо MCP, поэтому отдельный модуль. PUT /files/u/<подпись> пишет тело запроса порциями
на диск рядом с базой и считает SHA-256, без буфера всего файла в памяти и без /tmp. GET /files/d/<подпись> отдает
файл как вложение. Любой отказ по ссылке одинаков: 404 link_unavailable без названия компании и причины.
Хаб не читает содержимое и не пишет в журнал имена файлов; в строке запроса видна только подпись.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

import anyio.to_thread
from starlette.requests import ClientDisconnect, Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from agent_hub import filelinks, store, texts

SWEEP_SECONDS = 600
_PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_CHUNK = 1024 * 1024


def _refused() -> JSONResponse:
    return JSONResponse({"error": "link_unavailable", "summary": texts.FILE_LINK_UNAVAILABLE}, status_code=404,
                        headers=_PRIVATE)


def _upload_error(status: int, code: str, received: int, expected: int) -> JSONResponse:
    return JSONResponse({"error": code, "summary": texts.FILE_UPLOAD_ERRORS[code].format(received=received, expected=expected)},
                        status_code=status, headers=_PRIVATE)


def _open_part(part: Path) -> int:
    part.parent.mkdir(parents=True, exist_ok=True)
    # O_BINARY на Windows: без него os.write заменяет \n на \r\n и портит файл (найдено живым прогоном на Windows).
    return os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)


def _finish(descriptor: int, part: Path, target: Path) -> None:
    os.fsync(descriptor)
    os.close(descriptor)
    os.replace(part, target)


def _write(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(descriptor, view):]


async def upload(request: Request) -> Response:
    now = int(filelinks.clock())
    key = await anyio.to_thread.run_sync(store.file_link_key)
    checked = filelinks.verify(key, filelinks.UPLOAD, request.path_params["token"], now)
    if checked is None:
        return _refused()
    file_id, address = checked
    target_row = await anyio.to_thread.run_sync(store.upload_target, file_id, address)
    if target_row is None:
        return _refused()
    expected = target_row["size"]
    target = store.file_path(target_row["company_id"], file_id)
    part = target.with_name(file_id + ".part")
    try:
        descriptor = await anyio.to_thread.run_sync(_open_part, part)
    except FileExistsError:
        return JSONResponse({"error": "upload_in_progress", "summary": texts.FILE_UPLOAD_BUSY}, status_code=409,
                            headers=_PRIVATE)
    digest = hashlib.sha256()
    received = 0
    pending = bytearray()
    finished = False
    try:
        try:
            async for chunk in request.stream():
                received += len(chunk)
                if received > expected:
                    return _upload_error(413, "upload_too_large", received, expected)
                digest.update(chunk)
                pending += chunk
                if len(pending) >= _CHUNK:
                    data, pending = bytes(pending), bytearray()
                    await anyio.to_thread.run_sync(_write, descriptor, data)
        except ClientDisconnect:
            return _upload_error(400, "upload_incomplete", received, expected)
        if received != expected:
            return _upload_error(400, "upload_incomplete", received, expected)
        if pending:
            await anyio.to_thread.run_sync(_write, descriptor, bytes(pending))
        await anyio.to_thread.run_sync(_finish, descriptor, part, target)
        finished = True
    finally:
        if not finished:
            try:
                os.close(descriptor)
            except OSError:
                pass
            part.unlink(missing_ok=True)
    sha256 = digest.hexdigest()
    stored = await anyio.to_thread.run_sync(store.mark_stored, file_id, address, sha256, int(filelinks.clock()))
    if stored is None:
        target.unlink(missing_ok=True)
        return _refused()
    stored.pop("company_id")
    next_step = texts.FILE_STORED_TASK if stored["attached_to"]["kind"] == "task" else texts.FILE_STORED_MESSAGE
    return JSONResponse({"stored": True, **stored, "next_step": next_step},
                        headers={**_PRIVATE, "X-Content-SHA256": sha256})


async def download(request: Request) -> Response:
    now = int(filelinks.clock())
    key = await anyio.to_thread.run_sync(store.file_link_key)
    checked = filelinks.verify(key, filelinks.DOWNLOAD, request.path_params["token"], now)
    if checked is None:
        return _refused()
    file_id, address = checked
    row = await anyio.to_thread.run_sync(store.download_target, file_id, address, now)
    path = store.file_path(row["company_id"], file_id) if row else None
    if row is None or not path.is_file():
        return _refused()
    disposition = f"attachment; filename*=UTF-8''{quote(row['name'], safe='')}"
    return FileResponse(path, media_type="application/octet-stream", headers={
        **_PRIVATE, "Content-Disposition": disposition, "X-Content-SHA256": row["sha256"],
    })


def routes() -> list[Route]:
    return [Route("/files/u/{token}", upload, methods=["PUT"]),
            Route("/files/d/{token}", download, methods=["GET"])]


def sweep() -> None:
    """Сроки хранения в базе, затем потерянные байты: файлы без живой записи и старые .part."""
    if not store.db_path().exists():
        return
    now = int(filelinks.clock())
    store.purge_files(now)
    root = store.files_root()
    if not root.is_dir():
        return
    live = store.file_inventory()
    companies = {company for company, _ in live}
    oldest_pending = now - filelinks.UPLOAD_SECONDS - filelinks.UPLOAD_GRACE_SECONDS
    for folder in root.iterdir():
        if not folder.is_dir():
            continue
        for path in folder.iterdir():
            name = path.name
            file_id = name[:-5] if name.endswith(".part") else name
            record = live.get((folder.name, file_id))
            if name.endswith(".part"):
                keep = record is not None and record[0] == "pending" and record[1] > oldest_pending
            else:
                keep = record is not None
            if not keep:
                store.erase([path])
        if folder.name not in companies and not any(folder.iterdir()):
            store.erase([folder])


async def sweeping() -> None:
    while True:
        try:
            await anyio.to_thread.run_sync(sweep)
        except Exception:  # уборка повторится через SWEEP_SECONDS; причины в журнал не пишем
            pass
        await asyncio.sleep(SWEEP_SECONDS)


class Sweeper:
    """Фоновая уборка в жизненном цикле приложения: при старте и затем раз в SWEEP_SECONDS."""

    enabled = True

    def __init__(self) -> None:
        self.task: asyncio.Task[Any] | None = None

    async def __aenter__(self) -> "Sweeper":
        if self.enabled:
            self.task = asyncio.create_task(sweeping())
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except BaseException:
                pass
