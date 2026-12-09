"""Redact common credentials and payment identifiers from application logs."""

from __future__ import annotations

import logging
import re
from typing import Any


BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
SECRET_PATTERN = re.compile(
    r"(?i)\b(api[_-]?key|authorization|token)\s*[:=]\s*[^\s,;]+"
)
FILENAME_PATTERN = re.compile(r"(?i)\b(file(?:name)?)\s*[:=]\s*[^\s,;]+")
CARD_PATTERN = re.compile(r"(?<!\d)(?:\d[ -]?){12,19}(?!\d)")


def redact_sensitive_text(value: Any) -> str:
    text = str(value)
    text = BEARER_PATTERN.sub("Bearer [REDACTED]", text)
    text = SECRET_PATTERN.sub(lambda match: f"{match.group(1)}=[REDACTED]", text)
    text = FILENAME_PATTERN.sub(lambda match: f"{match.group(1)}=[REDACTED]", text)

    def mask_card(match: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", match.group(0))
        return f"****-****-****-{digits[-4:]}" if len(digits) >= 12 else "[REDACTED]"

    return CARD_PATTERN.sub(mask_card, text)


class SensitiveDataFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn's access formatter unpacks a five-item tuple. Preserve that
        # structure while redacting its string values.
        if record.name == "uvicorn.access" and isinstance(record.args, tuple):
            record.args = tuple(
                redact_sensitive_text(value) if isinstance(value, str) else value
                for value in record.args
            )
            return True

        record.msg = redact_sensitive_text(record.getMessage())
        record.args = ()
        return True


def install_sensitive_logging_filter() -> None:
    security_filter = SensitiveDataFilter()
    logger_names = ("", "uvicorn", "uvicorn.error", "uvicorn.access", "fastapi")
    for logger_name in logger_names:
        target = logging.getLogger(logger_name)
        for handler in target.handlers:
            if not any(isinstance(item, SensitiveDataFilter) for item in handler.filters):
                handler.addFilter(security_filter)
