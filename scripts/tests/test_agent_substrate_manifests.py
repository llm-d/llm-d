"""Unit tests for guides/agent-substrate/manifests/*.yaml.tmpl."""

from __future__ import annotations

from pathlib import Path
import re
import string

try:
    import yaml  # type: ignore[import-untyped]
except ModuleNotFoundError:
    yaml = None  # type: ignore[assignment]


ROOT = Path(__file__).resolve().parents[2]
MANIFESTS = ROOT / "guides/agent-substrate/manifests"

EXPECTED_DEV_TLS_HOSTS = [
    "github.com",
    "api.github.com",
    "objects.githubusercontent.com",
    "codeload.github.com",
    "proxy.golang.org",
    "sum.golang.org",
    "storage.googleapis.com",
]


def _render(path: Path, env: dict[str, str]) -> str:
    rendered = string.Template(path.read_text(encoding="utf-8")).substitute(env)
    leftover = re.findall(r"\$\{[A-Za-z0-9_]+\}", rendered)
    assert leftover == [], f"unsubstituted placeholders in {path.name}: {leftover}"
    return rendered


def _active_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def test_hermes_egress_policy_is_strictly_router_only() -> None:
    llmd_host = "agent-substrate-epp.llm-d-agent-substrate.svc.cluster.local"
    rendered = _render(MANIFESTS / "hermes-egress-policy.yaml.tmpl", {"LLMD_HOST": llmd_host})

    active = "\n".join(_active_lines(rendered))
    assert "tlsPassthrough" not in active
    assert llmd_host in active

    if yaml is not None:
        doc = yaml.safe_load(rendered)
        assert doc == {
            "rules": [
                {
                    "http": {
                        "hostnames": [llmd_host],
                        "ports": {"numbers": [80]},
                    }
                }
            ]
        }


def test_dev_egress_policy_allows_router_and_documented_https_hosts() -> None:
    llmd_host = "agent-substrate-epp.llm-d-agent-substrate.svc.cluster.local"
    rendered = _render(MANIFESTS / "egress-policy-dev.yaml.tmpl", {"LLMD_HOST": llmd_host})

    active = "\n".join(_active_lines(rendered))
    assert "tlsPassthrough:" in active
    for host in EXPECTED_DEV_TLS_HOSTS:
        assert host in active

    raw_template = (MANIFESTS / "egress-policy-dev.yaml.tmpl").read_text(encoding="utf-8")
    assert "API_SERVER_KEY" in raw_template
    assert "no embedded credentials or secret injection" not in raw_template

    if yaml is not None:
        doc = yaml.safe_load(rendered)
        assert doc == {
            "rules": [
                {
                    "http": {
                        "hostnames": [llmd_host],
                        "ports": {"numbers": [80]},
                    }
                },
                {
                    "tlsPassthrough": {
                        "hostnames": EXPECTED_DEV_TLS_HOSTS,
                        "ports": {"numbers": [443]},
                    }
                },
            ]
        }


def test_workerpool_and_actor_templates_render_cleanly_with_exported_vars() -> None:
    wp_rendered = _render(
        MANIFESTS / "hermes-workerpool.yaml.tmpl",
        {
            "ATESPACE": "agent-hermes",
            "WORKLOAD_LABEL": "hermes",
            "HERMES_WORKER_REPLICAS": "4",
            "SUBSTRATE_WORKER_IMAGE": "ghcr.io/agent-substrate/substrate/ateworker-gvisor:v1.0.0",
            "WORKER_CPU_REQUEST": "2",
            "WORKER_MEM_REQUEST": "4Gi",
            "WORKER_CPU_LIMIT": "2",
            "WORKER_MEM_LIMIT": "4608Mi",
        },
    )
    tpl_rendered = _render(
        MANIFESTS / "hermes-template.yaml.tmpl",
        {
            "ATESPACE": "agent-hermes",
            "ACTOR_TEMPLATE": "hermes-dense",
            "WORKLOAD_LABEL": "hermes",
            "HERMES_IMAGE": "ghcr.io/example/hermes@sha256:abc",
            "HERMES_API_KEY": "0123456789abcdef0123456789abcdef",
            "LLMD_BASE_URL": "http://agent-substrate-epp.llm-d-agent-substrate.svc.cluster.local:80/v1",
            "MODEL_NAME": "Qwen/Qwen3-32B",
            "MAX_TOKENS": "64",
            "CONTEXT_LENGTH": "65536",
            "HERMES_TOOLSETS": "[]",
            "HERMES_CWD": "/data",
            "AGENT_TURN_TRACE": "0",
            "ACTOR_CPU_MILLICORES": "1000",
            "ACTOR_MEM_BYTES": "1073741824",
        },
    )
    assert "must be exported" in (MANIFESTS / "hermes-workerpool.yaml.tmpl").read_text(encoding="utf-8")
    assert "must be exported" in (MANIFESTS / "hermes-template.yaml.tmpl").read_text(encoding="utf-8")

    if yaml is not None:
        wp_docs = list(yaml.safe_load_all(wp_rendered))
        assert len(wp_docs) == 2
        assert wp_docs[1]["metadata"]["name"] == "hermes-workerpool"
        tpl_doc = yaml.safe_load(tpl_rendered)
        assert tpl_doc["metadata"]["name"] == "hermes-dense"
