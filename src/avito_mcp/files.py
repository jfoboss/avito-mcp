"""Filesystem and download boundaries for agent-accessible tools."""

from __future__ import annotations

import re
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from avito_mcp.browser import IMAGE_HOSTS, IMAGE_REFERERS, AvitoError, host_allowed

MAX_IMAGE_BYTES = 20 * 1024 * 1024
SAFE_PREFIX = re.compile(r"^[A-Za-zА-Яа-я0-9_-]{0,80}$")


def inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def allowed_file(value: str, roots: list[Path]) -> Path:
    candidate = Path(value).expanduser()
    if not candidate.is_file():
        raise AvitoError(f"Файл не найден: {candidate}")
    resolved = candidate.resolve()
    if not any(inside(resolved, root.resolve()) for root in roots):
        raise AvitoError("Файл вне разрешённых AVITO_MCP_UPLOAD_ROOTS")
    return resolved


def validate_images(paths: list[str], roots: list[Path]) -> list[Path]:
    if not 1 <= len(paths) <= 10:
        raise AvitoError("Допускается от 1 до 10 изображений")
    files = [allowed_file(value, roots) for value in paths]
    for file in files:
        if file.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
            raise AvitoError(f"Не изображение JPG/PNG/WebP: {file.name}")
        size = file.stat().st_size
        if size > MAX_IMAGE_BYTES:
            raise AvitoError(f"Файл больше 20 МБ: {file.name}")
        with file.open("rb") as stream:
            header = stream.read(16)
        valid = (
            header.startswith(b"\xff\xd8\xff")
            or header.startswith(b"\x89PNG\r\n\x1a\n")
            or (header.startswith(b"RIFF") and header[8:12] == b"WEBP")
        )
        if not valid:
            raise AvitoError(f"Содержимое файла не соответствует JPG/PNG/WebP: {file.name}")
    return files


def download_destination(root: Path, dest_dir: str, prefix: str) -> tuple[Path, str]:
    if not SAFE_PREFIX.fullmatch(prefix):
        raise AvitoError("prefix: только буквы, цифры, '_' и '-', до 80 символов")
    base = root.expanduser().resolve()
    destination = Path(dest_dir).expanduser()
    if not destination.is_absolute():
        destination = base / destination
    resolved = destination.resolve()
    if not inside(resolved, base):
        raise AvitoError("Каталог назначения вне AVITO_MCP_DOWNLOAD_ROOT")
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved, prefix


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def download_image(url: str, target: Path, *, max_bytes: int = MAX_IMAGE_BYTES) -> None:
    if urlparse(url).scheme != "https" or not host_allowed(url, IMAGE_HOSTS):
        raise AvitoError("Разрешены только HTTPS-изображения с CDN маркетплейсов")
    referer = next((r for h, r in IMAGE_REFERERS.items() if host_allowed(url, (h,))), "https://www.wildberries.ru/")
    request = urllib.request.Request(url, headers={"Referer": referer})
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(request, timeout=30) as response:
        content_type = response.headers.get_content_type()
        if not content_type.startswith("image/"):
            raise AvitoError(f"Ожидалось изображение, получен {content_type}")
        data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise AvitoError("Изображение превышает 20 МБ")
        if not data:
            raise AvitoError("Пустой ответ вместо изображения")
        created = False
        try:
            with target.open("xb") as stream:
                created = True
                stream.write(data)
        except FileExistsError as exc:
            raise AvitoError(f"Файл уже существует, перезапись запрещена: {target}") from exc
        except Exception:
            if created:
                target.unlink(missing_ok=True)
            raise
