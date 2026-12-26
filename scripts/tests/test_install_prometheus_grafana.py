"""Command order of install-prometheus-grafana.sh -u."""

import os
import subprocess
from pathlib import Path

OBSERVABILITY = Path(__file__).resolve().parents[2] / "guides/recipes/observability"


def test_uninstall_deletes_operator_resources_before_the_operator(tmp_path):
    mutations = tmp_path / "mutations"
    subprocess.run(
        ["bash", OBSERVABILITY / "install-prometheus-grafana.sh", "-u", "-n", "mon"],
        env={
            **os.environ,
            "PATH": f"{OBSERVABILITY / 'tests/bin'}:{os.environ['PATH']}",
            "STUB_LOG": str(tmp_path / "log"),
            "STUB_MUTATIONS": str(mutations),
            "STUB_RELEASE_CHART_VERSION": "1.0.0",
        },
        check=True,
        timeout=30,
    )

    calls = [line.split(" args=")[1] for line in mutations.read_text().splitlines()]
    assert calls == [
        "[delete][prometheuses.monitoring.coreos.com,alertmanagers.monitoring.coreos.com]"
        "[--all][-n][mon][--timeout=3m]",
        "[uninstall][llmd][--namespace][mon]",
        "[delete][namespace][mon][--ignore-not-found]",
    ]
