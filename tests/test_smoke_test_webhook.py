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
    state = {"status": 400, "body": b"Invalid signature", "signatures": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            state["signatures"].append(self.headers.get("X-Line-Signature"))
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(state["status"])
            self.end_headers()
            self.wfile.write(state["body"])

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/webhook", state
    server.shutdown()


@pytest.mark.parametrize("status, body", [(400, b"Invalid signature"), (502, b"Bad Gateway"), (200, b"OK")])
def test_probe_returns_real_http_status_and_body(fake_webhook, status, body):
    url, state = fake_webhook
    state["status"], state["body"] = status, body

    assert smoke.probe(url) == (status, body.decode())
    assert state["signatures"] == ["smoke-test-invalid-signature"]


def test_passes_when_webhook_rejects_signature(monkeypatch):
    monkeypatch.setattr(smoke, "probe", lambda url: (400, "Invalid signature"))

    assert smoke.main(["smoke", "https://example.test/webhook"]) == 0


@pytest.mark.parametrize("body", ["", "Bad Request", '{"message":"Invalid request"}'])
def test_fails_on_400_that_is_not_the_signature_rejection(monkeypatch, body):
    """其他原因的 400（例如 API Gateway 自己擋掉）不代表 webhook 有啟動。"""
    monkeypatch.setattr(smoke, "probe", lambda url: (400, body))
    monkeypatch.setattr(smoke.time, "sleep", lambda seconds: None)

    assert smoke.main(["smoke", "https://example.test/webhook"]) == 1


def test_expected_body_matches_webhook_handler():
    """腳本預期的本文要和 handler 實際回的一致，否則改了其中一邊部署就會誤判失敗。"""
    app_source = (Path(__file__).resolve().parents[1] / "backend" / "webhook" / "app.py").read_text(encoding="utf-8")

    assert f'_response(400, "{smoke.EXPECTED_BODY}")' in app_source


def test_retries_then_passes_after_cold_start(monkeypatch):
    results = iter([urllib.error.URLError("not ready"), (502, "Bad Gateway"), (400, "Invalid signature")])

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
    monkeypatch.setattr(smoke, "probe", lambda url: calls.append(url) or (502, "Bad Gateway"))
    monkeypatch.setattr(smoke.time, "sleep", lambda seconds: None)

    assert smoke.main(["smoke", "https://example.test/webhook"]) == 1
    assert len(calls) == smoke.ATTEMPTS
    assert "CloudWatch" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [["smoke"], ["smoke", "None"], ["smoke", "http://insecure.test"]])
def test_rejects_missing_or_invalid_url(argv):
    """aws 指令查不到網址時會輸出 None，要直接失敗而不是打錯的網址。"""
    assert smoke.main(argv) == 2
