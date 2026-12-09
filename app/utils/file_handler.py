"""Secure temporary upload handling for supported receipt files."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException, UploadFile

from app.core.config import settings


logger = logging.getLogger(__name__)
GENERIC_MIME_TYPES = {"", "application/octet-stream", "binary/octet-stream"}
MIME_TYPES_BY_EXTENSION = {
    ".jpg": {"image/jpeg", "image/jpg"},
    ".jpeg": {"image/jpeg", "image/jpg"},
    ".png": {"image/png"},
    ".pdf": {"application/pdf"},
}


def _matches_file_signature(extension: str, content: bytes) -> bool:
    if extension in {".jpg", ".jpeg"}:
        return content.startswith(b"\xff\xd8\xff")
    if extension == ".png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if extension == ".pdf":
        return content.startswith(b"%PDF-")
    return False


def validate_uploaded_file(file: UploadFile, content: bytes) -> str:
    """Return a validated extension without exposing the original filename."""
    extension = _safe_extension(file.filename)
    if extension not in settings.ALLOWED_EXTENSIONS or extension not in MIME_TYPES_BY_EXTENSION:
        raise HTTPException(status_code=400, detail="지원하지 않는 파일 형식입니다.")
    if not content:
        raise HTTPException(status_code=400, detail="빈 파일은 업로드할 수 없습니다.")
    if len(content) > settings.MAX_UPLOAD_SIZE:
        max_mb = settings.MAX_UPLOAD_SIZE // (1024 * 1024)
        raise HTTPException(status_code=413, detail=f"파일은 최대 {max_mb}MB까지 업로드할 수 있습니다.")

    declared_mime = (file.content_type or "").split(";", 1)[0].strip().lower()
    if (
        declared_mime not in GENERIC_MIME_TYPES
        and declared_mime not in MIME_TYPES_BY_EXTENSION[extension]
    ):
        raise HTTPException(status_code=400, detail="파일 형식과 Content-Type이 일치하지 않습니다.")
    if not _matches_file_signature(extension, content):
        raise HTTPException(status_code=400, detail="파일 내용이 허용된 이미지 또는 PDF 형식이 아닙니다.")
    return extension


def _safe_extension(filename: str | None) -> str:
    """Extract only an extension after removing both kinds of path separator."""
    leaf_name = re.split(r"[\\/]", filename or "upload")[-1]
    return Path(leaf_name).suffix.lower()


async def save_uploaded_file(file: UploadFile, _user_id: str) -> Path:
    """Stream a validated upload to a UUID path with a hard byte limit."""
    extension = _safe_extension(file.filename)
    if (
        extension not in settings.ALLOWED_EXTENSIONS
        or extension not in MIME_TYPES_BY_EXTENSION
    ):
        raise HTTPException(status_code=400, detail="지원하지 않는 파일 형식입니다.")

    temp_dir = Path(settings.TEMP_DIR)
    temp_dir.mkdir(parents=True, exist_ok=True)
    file_path = temp_dir / f"{uuid4().hex}{extension}"
    first_bytes = bytearray()
    total_size = 0
    try:
        with file_path.open("wb") as buffer:
            while chunk := await file.read(64 * 1024):
                total_size += len(chunk)
                if total_size > settings.MAX_UPLOAD_SIZE:
                    raise HTTPException(
                        status_code=413,
                        detail="업로드 파일이 최대 허용 크기를 초과했습니다.",
                    )
                if len(first_bytes) < 16:
                    first_bytes.extend(chunk[: 16 - len(first_bytes)])
                buffer.write(chunk)

        # Reuse the MIME, empty-file, and signature checks on the small prefix;
        # total size was enforced during streaming above.
        validate_uploaded_file(file, bytes(first_bytes))
        return file_path
    except Exception:
        delete_file_safely(str(file_path))
        raise


def delete_file_safely(file_path: str) -> None:
    try:
        if os.path.exists(file_path):
            os.remove(file_path)
    except Exception as error:
        logger.warning("Temporary upload deletion failed (%s)", type(error).__name__)


def cleanup_temp_files(older_than_hours: int = 24) -> None:
    temp_dir = Path(settings.TEMP_DIR)
    if not temp_dir.exists():
        return
    cutoff_time = __import__("time").time() - (older_than_hours * 3600)
    for file_path in temp_dir.iterdir():
        if file_path.is_file() and file_path.stat().st_mtime < cutoff_time:
            delete_file_safely(str(file_path))
