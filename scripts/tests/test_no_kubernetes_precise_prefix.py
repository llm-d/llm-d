"""Regression coverage for the no-Kubernetes precise prefix cache config.

guides/no-kubernetes-deployment/router/epp/config-precise.yaml runs the
precise-prefix-cache-routing plugin set with file discovery. Replicas that
share a host need their own ZMQ port in the endpoints file: without one, every
replica's subscriber dials the same socket, the blocks published there are
credited to all of them, and the other replicas' events are never read.
"""

from __future__ import annotations

import ipaddress
import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
GUIDE = ROOT / "guides/no-kubernetes-deployment/router/epp"
VALUES = ROOT / "guides/precise-prefix-cache-routing/router/precise-prefix-cache-routing.values.yaml"
README = ROOT / "guides/no-kubernetes-deployment/README.md"
# Plugins file discovery and the metrics data layer add on top of the guide's set.
NO_KUBERNETES_PLUGINS = {"file-discovery", "metrics-data-source", "core-metrics-extractor"}


def load_precise_config() -> dict:
    return yaml.safe_load((GUIDE / "config-precise.yaml").read_text())


def load_guide_config() -> dict:
    epp = yaml.safe_load(VALUES.read_text())["router"]["epp"]
    return yaml.safe_load(epp["pluginsCustomConfig"][epp["pluginsConfigFile"]])


def plugin_parameters(config: dict, plugin_type: str) -> dict:
    matches = [p for p in config["plugins"] if p["type"] == plugin_type]
    assert len(matches) == 1, f"expected one {plugin_type} plugin, found {len(matches)}"
    return matches[0].get("parameters", {})


def load_endpoints() -> list[dict]:
    return yaml.safe_load((GUIDE / "endpoints-precise.yaml").read_text())["endpoints"]


def precise_readme_section() -> str:
    text = README.read_text()
    start = text.index("## Precise prefix cache routing")
    return text[start : text.index("\n## ", start)]


def notification_extractors(config: dict) -> set[str]:
    names = {p.get("name", p["type"]): p["type"] for p in config["plugins"]}
    return {
        names[e["pluginRef"]]
        for s in config["dataLayer"]["sources"]
        if names[s["pluginRef"]] == "endpoint-notification-source"
        for e in s["extractors"]
    }


def test_endpoints_come_from_file_discovery():
    config = load_precise_config()
    names = {p.get("name", p["type"]): p["type"] for p in config["plugins"]}

    assert names[config["dataLayer"]["discovery"]["endpoints"]["pluginRef"]] == "file-discovery"


def test_file_discovery_reads_the_endpoints_file_the_readme_stages():
    discovery = plugin_parameters(load_precise_config(), "file-discovery")

    assert discovery == {"path": "/etc/epp/endpoints.yaml", "watchFile": True}
    assert "/etc/epp/endpoints.yaml" in precise_readme_section()


def test_precise_producer_follows_endpoints_like_the_precise_prefix_guide():
    assert notification_extractors(load_precise_config()) == notification_extractors(load_guide_config())


def test_token_producer_renders_on_the_file_discovered_endpoints():
    precise = dict(plugin_parameters(load_precise_config(), "token-producer"))
    guide = dict(plugin_parameters(load_guide_config(), "token-producer"))
    vllm = dict(precise.pop("vllm"))
    guide_vllm = dict(guide.pop("vllm"))

    assert "url" not in vllm
    assert vllm.pop("endpointDiscovery") == {"attemptTimeout": "2s"}
    del guide_vllm["url"]
    assert vllm == guide_vllm
    assert precise == guide


def test_precise_config_adds_only_discovery_and_metrics_plugins():
    precise = {p["type"] for p in load_precise_config()["plugins"]}
    guide = {p["type"] for p in load_guide_config()["plugins"]}

    assert precise - guide == NO_KUBERNETES_PLUGINS


@pytest.mark.parametrize(
    "plugin_type",
    sorted({p["type"] for p in load_guide_config()["plugins"]} - {"token-producer"}),
)
def test_plugin_parameters_match_the_precise_prefix_guide(plugin_type: str):
    assert plugin_parameters(load_precise_config(), plugin_type) == plugin_parameters(
        load_guide_config(), plugin_type
    )


def test_scheduling_profiles_match_the_precise_prefix_guide():
    assert load_precise_config()["schedulingProfiles"] == load_guide_config()["schedulingProfiles"]


def test_every_endpoint_serves_the_token_producer_model():
    model = plugin_parameters(load_precise_config(), "token-producer")["modelName"]

    assert all(e["labels"]["model"] == model for e in load_endpoints())


def test_every_endpoint_has_its_own_http_and_zmq_port():
    endpoints = load_endpoints()

    assert len(endpoints) >= 2
    # file discovery reads port as a string, zmqPort as an integer in 1-65535,
    # and address as an IPv4 literal
    assert all(isinstance(e["port"], str) and e["port"].isdigit() for e in endpoints)
    assert all(type(e.get("zmqPort")) is int and 1 <= e["zmqPort"] <= 65535 for e in endpoints)
    assert all(ipaddress.ip_address(e["address"]).version == 4 for e in endpoints)
    http = [(e["address"], e["port"]) for e in endpoints]
    zmq = [(e["address"], e["zmqPort"]) for e in endpoints]
    assert len(set(http)) == len(http)
    assert len(set(zmq)) == len(zmq)
    # file discovery rejects two entries with the same name in a namespace
    names = [(e.get("namespace", "default"), e["name"]) for e in endpoints]
    assert all(e["name"] for e in endpoints) and len(set(names)) == len(names)


def test_readme_worker_args_match_the_precise_config():
    section = precise_readme_section()
    producer = plugin_parameters(load_precise_config(), "precise-prefix-cache-producer")
    model = plugin_parameters(load_precise_config(), "token-producer")["modelName"]

    socket = producer["kvEventsConfig"]["podDiscoveryConfig"]["socketPort"]
    events = [json.loads(c) for c in re.findall(r"--kv-events-config '([^']+)'", section)]

    assert re.findall(r"--block-size=(\d+)", section) == [str(producer["tokenProcessorConfig"]["blockSizeTokens"])]
    assert section.count("    --enable-scale-out \\\n") == 1
    assert events == [
        {
            "enable_kv_cache_events": True,
            "publisher": "zmq",
            "endpoint": f"tcp://*:{socket}",
            "topic": f"kv@{model}",
        }
    ]


def test_readme_publishes_each_endpoint_http_and_zmq_port():
    published = re.findall(r"-p 127\.0\.0\.1:(\d+):8000 -p 127\.0\.0\.1:(\d+):5556", precise_readme_section())

    assert sorted(published) == sorted((e["port"], str(e["zmqPort"])) for e in load_endpoints())


def test_readme_checks_target_the_published_endpoint_ports():
    loops = re.findall(r"for target in (.+); do", precise_readme_section())
    same_host = " ".join(f"{e['address']}:{e['port']}" for e in load_endpoints())

    assert loops == [same_host, same_host]
