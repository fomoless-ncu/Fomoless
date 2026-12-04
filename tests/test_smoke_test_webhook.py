"""scripts/smoke_test_webhook.py 的測試：本機起一個假的 webhook，不連外部網路。"""

import sys
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import smoke_test_webhook as smoke  # noqa: E402


@pytest.fixture
def fake_webhook():
    """本機的假 webhook：依設定的狀態碼回應，並記下收到的簽章標頭。"""
    state = {"status": 400, "signatures": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            state["signatures"].append(self.headers.get("X-Line-Signature"))
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(state["status"])
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/webhook", state
    server.shutdown()


@pytest.mark.parametrize("status", [400, 502, 200])
def test_probe_returns_real_http_status(fake_webhook, status):
    url, state = fake_webhook
    state["status"] = status

    assert smoke.probe(url) == status
    assert state["signatures"] == ["smoke-test-invalid-signature"]


def test_passes_when_webhook_rejects_signature(monkeypatch):
    monkeypatch.setattr(smoke, "probe", lambda url: 400)

    assert smoke.main(["smoke", "https://example.test/webhook"]) == 0


def test_retries_then_passes_after_cold_start(monkeypatch):
    results = iter([urllib.error.URLError("not ready"), 502, 400])

    def probe(url):
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(smoke, "probe", probe)
    monkeypatch.setattr(smoke.time, "sleep", lambda seconds: None)

    assert smoke.main(["smoke", "https://example.test/webhook"]) == 0


def test_fails_when_webhook_keeps_returning_server_error(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(smoke, "probe", lambda url: calls.append(url) or 502)
    monkeypatch.setattr(smoke.time, "sleep", lambda seconds: None)

    assert smoke.main(["smoke", "https://example.test/webhook"]) == 1
    assert len(calls) == smoke.ATTEMPTS
    assert "CloudWatch" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [["smoke"], ["smoke", "None"], ["smoke", "http://insecure.test"]])
def test_rejects_missing_or_invalid_url(argv):
    """aws 指令查不到網址時會輸出 None，要直接失敗而不是打錯的網址。"""
    assert smoke.main(argv) == 2
