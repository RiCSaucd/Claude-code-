import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from dokmira import ExtractionError, extract_with_safeguard


def fake_chat(*outputs):
    calls = []

    def chat(**kwargs):
        calls.append([dict(m) for m in kwargs["messages"]])
        return SimpleNamespace(message=SimpleNamespace(content=outputs[len(calls) - 1]))

    chat.calls = calls
    return chat


GOOD = '{"subtotal": "100.00", "amount": "108.25", "due_date": "2026-12-31"}'


def read_log(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_first_attempt_success(tmp_path):
    log = tmp_path / "t.jsonl"
    result = extract_with_safeguard("inv", chat_fn=fake_chat(GOOD), telemetry_path=log)
    assert result.amount == Decimal("108.25")
    assert result.due_date == date(2026, 12, 31)
    [rec] = read_log(log)
    assert rec["passed"] and rec["attempt"] == 0
    assert "raw" not in rec


def test_retry_feeds_errors_back(tmp_path):
    bad = '{"subtotal": "100", "amount": "x", "due_date": "31/12/2026"}'
    chat = fake_chat(bad, GOOD)
    result = extract_with_safeguard("inv", chat_fn=chat, telemetry_path=tmp_path / "t.jsonl")
    assert result.subtotal == Decimal("100.00")
    feedback = chat.calls[1][-1]["content"]
    assert "amount" in feedback and "due_date" in feedback
    assert "input_value" not in feedback
    assert chat.calls[1][-2] == {"role": "assistant", "content": bad}


def test_exhausts_retries(tmp_path):
    log = tmp_path / "t.jsonl"
    chat = fake_chat("nope", "{}", "")
    with pytest.raises(ExtractionError) as exc:
        extract_with_safeguard("inv", max_retries=2, chat_fn=chat, telemetry_path=log)
    assert exc.value.attempts == 3
    assert len(read_log(log)) == 3


def test_rejects_negative_and_extra_fields(tmp_path):
    chat = fake_chat(
        '{"subtotal": "-1", "amount": "1", "due_date": "2026-01-01", "x": 1}',
    )
    with pytest.raises(ExtractionError):
        extract_with_safeguard("inv", max_retries=0, chat_fn=chat, telemetry_path=None)


def test_log_raw_opt_in(tmp_path):
    log = tmp_path / "t.jsonl"
    extract_with_safeguard("inv", chat_fn=fake_chat(GOOD), telemetry_path=log, log_raw=True)
    assert read_log(log)[0]["raw"] == GOOD


def test_telemetry_failure_does_not_break(tmp_path):
    result = extract_with_safeguard(
        "inv", chat_fn=fake_chat(GOOD), telemetry_path=tmp_path / "missing" / "t.jsonl"
    )
    assert result.amount == Decimal("108.25")
