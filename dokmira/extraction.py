"""Invoice field extraction with schema validation and self-correcting retries."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Optional

from pydantic import BaseModel, ValidationError, field_validator, model_validator

logger = logging.getLogger(__name__)

DEFAULT_TELEMETRY_PATH = Path("dokmira_telemetry.jsonl")
MAX_LOGGED_RAW_CHARS = 2000

SYSTEM_PROMPT = (
    "Extract subtotal, amount, and due_date (YYYY-MM-DD) from the invoice as JSON. "
    "Return only the JSON object."
)


class InvoiceFields(BaseModel):
    subtotal: Optional[Decimal] = None
    amount: Decimal
    due_date: Optional[date] = None  # Enforces YYYY-MM-DD

    @field_validator("due_date", mode="before")
    @classmethod
    def empty_str_to_none(cls, v):
        return None if v == "" else v

    @model_validator(mode="after")
    def check_totals(self):
        if self.amount < 0:
            raise ValueError("amount cannot be negative")
        if self.subtotal is not None and self.subtotal > self.amount:
            raise ValueError(f"subtotal ({self.subtotal}) exceeds amount ({self.amount})")
        return self


class ExtractionError(RuntimeError):
    def __init__(self, attempts: int, last_error: str):
        super().__init__(f"Extraction failed after {attempts} attempts: {last_error}")
        self.attempts = attempts
        self.last_error = last_error


def _format_errors(exc: ValidationError) -> str:
    # Omit pydantic's input_value echo: it repeats the raw output back to the model.
    return "\n".join(
        f"- {'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}"
        for err in exc.errors()
    )


def _default_chat(**kwargs: Any) -> Any:
    from ollama import chat  # imported lazily so tests and callers can inject their own

    return chat(**kwargs)


def extract_with_safeguard(
    doc_text: str,
    model: str = "qwen2.5",
    max_retries: int = 2,
    *,
    chat_fn: Callable[..., Any] | None = None,
    telemetry_path: Path | str | None = DEFAULT_TELEMETRY_PATH,
    log_raw: bool = False,
) -> InvoiceFields:
    if max_retries < 0:
        raise ValueError("max_retries must be >= 0")

    chat_fn = chat_fn or _default_chat
    messages: list[dict[str, str]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": doc_text},
    ]
    schema = InvoiceFields.model_json_schema()
    last_error = ""

    for attempt in range(max_retries + 1):
        resp = chat_fn(
            model=model,
            messages=messages,
            format=schema,
            options={"temperature": 0},
        )
        raw = resp.message.content or ""
        try:
            parsed = InvoiceFields.model_validate_json(raw)
        except ValidationError as e:
            last_error = _format_errors(e)
            log_telemetry(model, attempt, False, last_error, raw, telemetry_path, log_raw)
            messages.append({"role": "assistant", "content": raw})
            messages.append({
                "role": "user",
                "content": f"Fix these validation errors and return valid JSON only:\n{last_error}",
            })
            continue

        log_telemetry(model, attempt, True, None, raw, telemetry_path, log_raw)
        return parsed

    raise ExtractionError(max_retries + 1, last_error)


def log_telemetry(
    model: str,
    attempt: int,
    passed: bool,
    error: str | None,
    raw: str,
    path: Path | str | None = DEFAULT_TELEMETRY_PATH,
    log_raw: bool = False,
) -> None:
    if path is None:
        return
    record: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "model": model,
        "attempt": attempt,
        "passed": passed,
        "error": error,
        "raw_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        "raw_len": len(raw),
    }
    if log_raw:
        record["raw"] = raw[:MAX_LOGGED_RAW_CHARS]
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        # Telemetry must never break extraction.
        logger.warning("Could not write telemetry to %s", path, exc_info=True)
