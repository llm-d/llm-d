"""Check the multi-cluster verifier against local HTTP event streams."""

from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
from pathlib import Path
import sys
from threading import Thread
from unittest.mock import Mock

import pytest


VERIFY_PATH = Path(__file__).resolve().parents[2] / "guides/multi-cluster-routing/verify.py"
SPEC = importlib.util.spec_from_file_location("multicluster_verify", VERIFY_PATH)
assert SPEC and SPEC.loader
verify = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verify)

TOKEN = b'data: {"choices":[{"delta":{"content":"error"}}]}\n\n'
DONE = b"data: [DONE]\n\n"
FAILED = b'data: {"error":{"message":"KV load failed","type":"InternalServerError","code":500}}\n\n'


@pytest.fixture
def hub(monkeypatch):
    streams = deque()
    monkeypatch.setenv("no_proxy", "127.0.0.1")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            self.reply("application/json", b'{"data":[{"id":"test-model"}]}')

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.reply("text/event-stream", streams.popleft())

        def reply(self, content_type, body):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", streams
        finally:
            server.shutdown()
            thread.join()


def test_stream_reports_backend_error_with_http_status(hub):
    base, streams = hub
    streams.extend([TOKEN + DONE, TOKEN + FAILED + DONE])
    url = f"{base}/v1/chat/completions"

    status, error, first = verify.http_stream(url, {"stream": True}, timeout=5)
    assert (status, error) == (200, "")
    assert first is not None

    status, error, _ = verify.http_stream(url, {"stream": True}, timeout=5)
    assert (status, error) == (200, "KV load failed")


@pytest.mark.parametrize(
    ("phase", "expected_error"),
    [("batch", "HTTP 200: KV load failed"), ("session", "turn 1: HTTP 200 KV load failed")],
)
def test_verification_fails_when_backend_streams_an_error(hub, phase, expected_error, monkeypatch, capsys):
    base, streams = hub
    served = {("a", "pod-a", 0): 1, ("b", "pod-b", 0): 1}
    after_session = {**served, ("a", "pod-a", 0): 2}
    monkeypatch.setattr(verify, "ready_pods", lambda _kube, namespace, _selector: {f"pod-{namespace}": 0})
    monkeypatch.setattr(verify, "snapshot", Mock(side_effect=[{}, served, served, after_session]))
    args = [
        "verify.py", "--base-url", base, "--scorer", "latency",
        "--cluster", "a=a", "--cluster", "b=b", "--requests", "2", "--concurrency", "1",
    ]
    if phase == "batch":
        streams.extend([TOKEN + FAILED + DONE, FAILED + DONE])
    else:
        streams.extend([TOKEN + DONE, TOKEN + DONE, FAILED + DONE])
        args.extend(["--sessions", "1", "--turns", "1"])
    monkeypatch.setattr(sys, "argv", args)

    with pytest.raises(SystemExit) as exc:
        verify.main()

    assert exc.value.code == 1
    output = capsys.readouterr().out
    assert expected_error in output
    if phase == "batch":
        assert "0/2 succeeded" in output
        assert "time to first token" not in output
