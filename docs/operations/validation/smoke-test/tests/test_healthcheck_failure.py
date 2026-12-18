import http.server
import json
import pathlib
import shutil
import subprocess
import threading

import pytest


SCRIPT = pathlib.Path(__file__).parents[1] / "healthcheck.sh"


class UnavailableHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        self.send_response(503)
        self.end_headers()

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler API
        self.send_response(503)
        self.end_headers()

    def log_message(self, *_args):
        pass


class CompletionsFallbackHandler(http.server.BaseHTTPRequestHandler):
    requests = []

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path == "/health":
            self.send_response(200)
            self.end_headers()
        elif self.path == "/v1/models":
            self._send_json(200, {"data": [{"id": "test-model"}]})
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler API
        content_length = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(content_length))
        self.requests.append((self.path, payload))

        if self.path == "/v1/completions":
            self.send_response(404)
            self.end_headers()
        elif self.path == "/v1/chat/completions":
            if "messages" in payload and "prompt" not in payload:
                self._send_json(200, {"choices": [{"message": {"content": "ok"}}]})
            else:
                self._send_json(400, {"error": "messages is required"})
        else:
            self.send_response(404)
            self.end_headers()

    def _send_json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def test_unhealthy_endpoint_sets_failure_exit_code():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), UnavailableHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = subprocess.run(
            [str(SCRIPT), "--endpoint", f"http://127.0.0.1:{server.server_port}", "--timeout", "2"],
            check=False,
            capture_output=True,
            text=True,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Status:    UNHEALTHY" in result.stdout
    assert "failed" in result.stdout
    # 000 is the sentinel for "nothing answered", so reporting it for a 503 read
    # as unreachable in the summary table while the failure list below it showed
    # the true code.
    assert "/v1/models       HTTP 503" in result.stdout
    assert (
        "Failures:\n"
        "  - /v1/models returned HTTP 503\n"
        "  - /v1/chat/completions returned HTTP 503\n"
    ) in result.stdout


def test_json_report_lists_each_diagnostic_separately():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), UnavailableHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = subprocess.run(
            [
                str(SCRIPT),
                "--endpoint",
                f"http://127.0.0.1:{server.server_port}",
                "--timeout",
                "2",
                "--output",
                "json",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result.returncode == 1, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["checks"] == {"passed": 0, "failed": 2, "warned": 1}
    assert report["diagnostics"] == {
        "failures": [
            "  - /v1/models returned HTTP 503",
            "  - /v1/chat/completions returned HTTP 503",
        ],
        "warnings": ["  - /health returned HTTP 503 (not required)"],
    }


def test_auto_fallback_rebuilds_chat_payload():
    CompletionsFallbackHandler.requests = []
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), CompletionsFallbackHandler
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = subprocess.run(
            [
                str(SCRIPT),
                "--endpoint",
                f"http://127.0.0.1:{server.server_port}",
                "--model",
                "test-model",
                "--timeout",
                "2",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "/v1/chat/completions" in result.stdout
    assert CompletionsFallbackHandler.requests == [
        (
            "/v1/completions",
            {"model": "test-model", "prompt": "San Francisco is a", "max_tokens": 8},
        ),
        (
            "/v1/chat/completions",
            {
                "model": "test-model",
                "messages": [{"role": "user", "content": "San Francisco is a"}],
                "max_tokens": 8,
            },
        ),
    ]


def test_unknown_option_exits_nonzero():
    result = subprocess.run(
        [str(SCRIPT), "--bogus-flag"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0, result.stdout + result.stderr
    assert "Unknown option: --bogus-flag" in result.stderr


class ChatOnlyHandler(http.server.BaseHTTPRequestHandler):
    requests = []

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        self.requests.append(self.path)
        if self.path == "/v1/models":
            self._send_json(200, {"data": [{"id": "test-model"}]})
        else:
            self.send_response(200)
            self.end_headers()

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler API
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.requests.append(self.path)
        if self.path == "/v1/chat/completions":
            self._send_json(200, {"choices": [{"message": {"content": "ok"}}]})
        else:
            self.send_response(404)
            self.end_headers()

    _send_json = CompletionsFallbackHandler._send_json

    def log_message(self, *_args):
        pass


def run_against_chat_only_server(*args):
    ChatOnlyHandler.requests = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ChatOnlyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        return subprocess.run(
            [
                str(SCRIPT),
                "--endpoint",
                f"http://127.0.0.1:{server.server_port}",
                "--model",
                "test-model",
                "--timeout",
                "2",
                *args,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--api", "Chat"),
        ("--api", "chta"),
        ("--api", ""),
        ("-o", "jsn"),
        ("-o", "JSON"),
        ("-o", ""),
    ],
    ids=[
        "api-mixed-case",
        "api-typo",
        "api-empty",
        "output-typo",
        "output-mixed-case",
        "output-empty",
    ],
)
def test_invalid_option_value_is_rejected_before_probing(flag, value):
    result = run_against_chat_only_server(flag, value)

    # Validation must run before any probe, otherwise a typo tests the wrong
    # endpoint and blames a healthy deployment.
    assert ChatOnlyHandler.requests == []
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"Unknown {'API mode' if flag == '--api' else 'output format'}: {value}" in result.stderr


@pytest.mark.parametrize(
    ("flag", "rest"),
    [
        ("--api", []),
        ("-o", []),
        ("--endpoint", []),
        ("--model", ["--require-health"]),
        ("-o", ["--api", "chat"]),
    ],
    ids=["api-last", "output-last", "endpoint-last", "model-before-flag", "output-before-flag"],
)
def test_option_without_value_exits_with_usage_error(flag, rest):
    result = run_against_chat_only_server(flag, *rest)

    assert "unbound variable" not in result.stderr
    assert ChatOnlyHandler.requests == []
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"{flag} requires a value" in result.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["--api", "chat"],
        ["--api", "auto"],
        ["-o", "text"],
        pytest.param(
            ["-o", "json"],
            marks=pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq"),
        ),
    ],
    ids=["api-chat", "api-auto", "output-text", "output-json"],
)
def test_valid_option_values_pass_against_chat_only_server(args):
    result = run_against_chat_only_server(*args)

    assert result.returncode == 0, result.stdout + result.stderr
