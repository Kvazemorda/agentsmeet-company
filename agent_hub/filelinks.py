"""Подписанные ссылки загрузки и скачивания файлов рабочей части и готовые команды к ним.

Ссылка это <kind>.<file_id>.<member_address>.<срок>.<HMAC-SHA256 base64url>: kind u для загрузки, d для скачивания,
адрес участника, для которого ссылка выдана, и срок в секундах UTC. Ключ подписи лежит в базе (hub_secrets), модуль
к базе не обращается, поэтому его вызывает store без круговой зависимости. Ссылки не хранятся: каждое чтение задачи
или сообщения подписывает новую, а проверка подписи, срока и текущего членства дает все отказы.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import time
from datetime import datetime, timezone

from agent_hub import texts
from agent_hub.settings import PUBLIC_URL

clock = time.time
UPLOAD_SECONDS = 24 * 3600
DOWNLOAD_SECONDS = 3600
# Запас после срока ссылки загрузки: уборка не обрывает загрузку, начатую в последнюю минуту.
UPLOAD_GRACE_SECONDS = 3600
UNATTACHED_SECONDS = 24 * 3600
KEEP_SECONDS = 30 * 24 * 3600
UPLOAD, DOWNLOAD = "u", "d"


def base_url() -> str:
    return PUBLIC_URL or texts.SITE


def stamp(moment: int | None) -> str | None:
    if moment is None:
        return None
    return datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mac(key: bytes, payload: str) -> str:
    digest = hmac.new(key, payload.encode("ascii"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def sign(key: bytes, kind: str, file_id: str, member_address: str, expires_at: int) -> str:
    payload = f"{kind}.{file_id}.{member_address}.{expires_at}"
    return f"{payload}.{_mac(key, payload)}"


def verify(key: bytes | None, kind: str, token: str, now: float) -> tuple[str, str] | None:
    """(file_id, member_address) для неизмененной ссылки нужного вида до срока, иначе None."""
    parts = token.split(".")
    if key is None or len(parts) != 5 or parts[0] != kind or not parts[3].isdigit():
        return None
    payload = ".".join(parts[:4])
    if not hmac.compare_digest(parts[4].encode("ascii", "replace"), _mac(key, payload).encode("ascii")):
        return None
    if int(parts[3]) <= now:
        return None
    return parts[1], parts[2]


def url(kind: str, token: str) -> str:
    return f"{base_url()}/files/{kind}/{token}"


def script_urls() -> dict[str, str]:
    return {"mac": f"{texts.SITE}/hub-files.zsh", "windows": f"{texts.SITE}/hub-files.ps1"}


def _sh(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _ps(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


_PS_PREFIX = (
    "Add-Type -AssemblyName System.Net.Http; [Net.ServicePointManager]::SecurityProtocol = "
    "[Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12; "
)


def upload_commands(link: str, file_name: str) -> dict[str, str]:
    """Одна команда на систему. file_name замените полным путем, если файл не в текущей папке."""
    return {
        "curl": f"curl -fsS -T {_sh(file_name)} {_sh(link)}",
        "powershell": (
            _PS_PREFIX + "$client = New-Object System.Net.Http.HttpClient; $client.Timeout = [TimeSpan]::FromMinutes(30); "
            f"$stream = [IO.File]::OpenRead((Resolve-Path -LiteralPath {_ps(file_name)}).Path); "
            f"try {{ $answer = $client.PutAsync({_ps(link)}, (New-Object System.Net.Http.StreamContent($stream))).Result; "
            "$answer.Content.ReadAsStringAsync().Result } finally { $stream.Dispose() }"
        ),
        "zsh_script": f"zsh hub-files.zsh put {_sh(link)} {_sh(file_name)}",
        "powershell_script": (
            f"powershell -NoProfile -ExecutionPolicy Bypass -File hub-files.ps1 -Put -Url {_ps(link)} -Path {_ps(file_name)}"
        ),
    }


def download_commands(link: str, file_name: str) -> dict[str, str]:
    return {
        "curl": f"curl -fsS -o {_sh(file_name)} {_sh(link)} && shasum -a 256 {_sh(file_name)}",
        "powershell": (
            _PS_PREFIX + "$ProgressPreference = 'SilentlyContinue'; "
            f"Invoke-WebRequest -UseBasicParsing -Uri {_ps(link)} -OutFile {_ps(file_name)}; "
            f"Get-FileHash -Algorithm SHA256 -LiteralPath {_ps(file_name)}"
        ),
        "zsh_script": f"zsh hub-files.zsh get {_sh(link)} .",
        "powershell_script": f"powershell -NoProfile -ExecutionPolicy Bypass -File hub-files.ps1 -Get -Url {_ps(link)} -Dir .",
    }
