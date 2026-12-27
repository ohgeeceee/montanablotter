"""Regression tests for CrimeMapping retry handling.

The endpoint returns HTTP 200 with a JSON body but Content-Type: text/html
on MapUpdated, and it sometimes returns an HTML error page with HTTP 200.
Both behaviors were silently mis-handled by the old fetcher.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

FETCHERS = Path(__file__).resolve().parents[1] / "services" / "ingestion" / "fetchers"
sys.path.insert(0, str(FETCHERS))

import crime_mapping as cm  # noqa: E402


class FakeResponse:
    def __init__(self, body, content_type="application/json"):
        self.status_code = 200
        self.headers = {"content-type": content_type}
        if isinstance(body, (dict, list)):
            self.content = json.dumps(body).encode()
        else:
            self.content = body if isinstance(body, bytes) else str(body).encode()
        self.text = self.content.decode()

    def json(self):
        return json.loads(self.text)


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def post(self, url, data, timeout=30):
        response = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        return response


def _install(monkeypatch, responses):
    session = FakeSession(responses)
    monkeypatch.setattr(cm, "_new_session", lambda: session)
    monkeypatch.setattr(cm.time, "sleep", lambda _seconds: None)
    return session


def test_accepts_json_body_with_html_content_type(monkeypatch):
    session = _install(monkeypatch, [FakeResponse({"result": {"nr": 3}}, "text/html")])

    assert cm._post_json("https://example.test/x", {}, attempts=2, base_delay=1) == {
        "result": {"nr": 3}
    }
    assert session.calls == 1


def test_retries_html_error_then_accepts_json(monkeypatch):
    session = _install(
        monkeypatch,
        [
            FakeResponse("<html><body>blocked</body></html>", "text/html"),
            FakeResponse({"Data": []}, "application/json"),
        ],
    )

    assert cm._post_json("https://example.test/x", {}, attempts=3, base_delay=1) == {
        "Data": []
    }
    assert session.calls == 2


def test_raises_after_attempts_when_everything_is_html(monkeypatch):
    session = _install(
        monkeypatch,
        [FakeResponse("<html>blocked</html>", "text/html")],
    )

    with pytest.raises(RuntimeError, match="failed after 2 attempts"):
        cm._post_json("https://example.test/x", {}, attempts=2, base_delay=1)
    assert session.calls == 2