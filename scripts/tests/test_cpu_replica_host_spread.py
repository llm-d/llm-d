"""Regression coverage for spreading CPU decode replicas across hosts.

Without an exclusive cpuset, each CPU replica binds to the first NUMA node, so two
replicas scheduled onto the same host compete for that node's cores and memory. The
CPU overlays of both guides, vLLM and SGLang alike, must prefer one decode replica
per host.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
OVERLAYS = [
    pytest.param(guide, server, provider, id=f"{guide}-{server}-{provider}")
    for guide in ("optimized-baseline", "precise-prefix-cache-routing")
    for server in ("vllm", "sglang")
    for provider in ("base", "gke")
]


def render(guide: str, server: str, provider: str) -> str:
    kubectl = shutil.which("kubectl")
    if not kubectl:
        pytest.skip("kubectl is required for the kustomize render regression")
    result = subprocess.run(
        [kubectl, "kustomize", str(ROOT / f"guides/{guide}/modelserver/cpu/{server}/{provider}")],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def decode_deployment(rendered: str) -> dict:
    for doc in yaml.safe_load_all(rendered):
        if doc and doc.get("kind") == "Deployment":
            pod = doc["spec"]["template"]
            if pod["metadata"].get("labels", {}).get("llm-d.ai/role") == "decode" and any(
                c.get("name") == "modelserver" for c in pod["spec"]["containers"]
            ):
                return doc
    raise AssertionError("no decode Deployment with a `modelserver` container")


@pytest.mark.parametrize(("guide", "server", "provider"), OVERLAYS)
def test_cpu_decode_replicas_prefer_distinct_hosts(guide: str, server: str, provider: str) -> None:
    pod = decode_deployment(render(guide, server, provider))["spec"]["template"]
    pod_labels = pod["metadata"]["labels"]
    anti = pod["spec"].get("affinity", {}).get("podAntiAffinity", {})
    # A required term enforces the spread the patch comment offers as the stricter option.
    terms = [
        t["podAffinityTerm"]
        for t in anti.get("preferredDuringSchedulingIgnoredDuringExecution", [])
        if t.get("weight", 0) > 0
    ] + anti.get("requiredDuringSchedulingIgnoredDuringExecution", [])
    host_selectors = [
        term.get("labelSelector", {}).get("matchLabels", {})
        for term in terms
        if term.get("topologyKey") == "kubernetes.io/hostname"
    ]
    assert host_selectors, "decode replicas have no anti-affinity on kubernetes.io/hostname"

    # The term only repels sibling replicas if it selects the Deployment's own decode pods.
    assert any(s.get("llm-d.ai/role") == "decode" and s.items() <= pod_labels.items() for s in host_selectors), (
        f"no hostname term selects the decode pods {pod_labels}: {host_selectors}"
    )
