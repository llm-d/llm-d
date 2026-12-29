"""Run the basic traffic generator's final metrics check against a local metrics endpoint."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
from threading import Thread

SCRIPT = Path(__file__).resolve().parents[2] / "guides/recipes/observability/generate-traffic-basic.sh"

METRICS = b"""# TYPE llm_d_epp_request_total counter
llm_d_epp_request_total{model_name="test-model"} 4
# TYPE llm_d_epp_request_error_total counter
llm_d_epp_request_error_total{error_code="BadRequest",model_name="test-model"} 1
controller_runtime_reconcile_total{controller="inferenceobjective",result="error"} 0
"""


def test_final_check_reads_router_counters() -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            body = METRICS if self.path == "/metrics" else b"{}"
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    env = {
        **os.environ,
        "ENDPOINT": f"{base}/v1",
        "METRICS_ENDPOINT": f"{base}/metrics",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    }
    try:
        # A duration of 0 minutes skips the traffic loop and runs only the final check.
        result = subprocess.run(
            ["bash", str(SCRIPT), "0"], env=env, capture_output=True, text=True, timeout=30,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert result.returncode == 0, result.stderr
    assert (
        "Looking for error metrics:\n"
        'llm_d_epp_request_error_total{error_code="BadRequest",model_name="test-model"} 1\n'
        "\n"
        "Request metrics:\n"
        'llm_d_epp_request_total{model_name="test-model"} 4\n'
    ) in result.stdout
