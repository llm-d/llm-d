"""KV-cache transfer and caller-auth checks for the P/D Coordinator guide.

The Coordinator writes ``kv_transfer_params`` on its decode phase calls. Under
``strip`` (the EPP default), the EPP preserves that field only on a call that
carries a valid caller-auth signature; otherwise it strips the field, decode
recomputes the prompt locally, and requests still return HTTP 200. These tests
keep the Coordinator and EPP on one shared key file, keep sanitization enabled
for unsigned callers, reject the removed ``server.write_timeout`` key, and keep
the Coordinator image aligned with the EPP's ``main`` branch.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COORD_DIR = REPO_ROOT / "guides/pd-disaggregation/coord"
ROUTER_VALUES = COORD_DIR / "router/pd-disaggregation-coordinator.values.yaml"
COORDINATOR_DIR = COORD_DIR / "coordinator/base"

SECRET_NAME = "llm-d-coordinator-caller-auth"
SECRET_FILE = PurePosixPath("/etc/llm-d/caller-auth/secret")


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _secret_mount_path(volumes: list[dict], mounts: list[dict]) -> str:
    (volume,) = [v for v in volumes if v.get("secret", {}).get("secretName") == SECRET_NAME]
    (mount,) = [m for m in mounts if m["name"] == volume["name"]]
    assert mount["readOnly"] is True
    return mount["mountPath"]


def test_epp_keeps_transfer_fields_for_signed_calls_only() -> None:
    epp = _load(ROUTER_VALUES)["router"]["epp"]
    config = yaml.safe_load(epp["pluginsCustomConfig"][epp["pluginsConfigFile"]])
    handler = config["requestHandler"]
    assert handler.get("bodyFieldsSanitizationPolicy", "strip") in {"strip", "reject"}
    assert handler["trustedCallerAuth"]["secretFile"] == str(SECRET_FILE)
    assert _secret_mount_path(epp["volumes"], epp["volumeMounts"]) == str(SECRET_FILE.parent)


def test_coordinator_signs_phase_calls_and_uses_current_config_keys() -> None:
    docs = list(yaml.safe_load_all((COORDINATOR_DIR / "deployment.yaml").read_text(encoding="utf-8")))
    (deployment,) = [d for d in docs if d and d.get("kind") == "Deployment"]
    pod = deployment["spec"]["template"]["spec"]
    (container,) = pod["containers"]
    assert _secret_mount_path(pod["volumes"], container["volumeMounts"]) == str(SECRET_FILE.parent)

    config = yaml.safe_load(_load(COORDINATOR_DIR / "configmap.yaml")["data"]["coordinator.yaml"])
    assert "write_timeout" not in config["server"]
    assert config["server"]["secure_serving"] is False
    assert config["gateway"]["auth_secret_file"] == str(SECRET_FILE)
    assert config["gateway"]["timeout"] == "300s"


def test_coordinator_image_tracks_main() -> None:
    kust = _load(COORDINATOR_DIR / "kustomization.yaml")
    assert [c.rsplit("/", 2)[-2:] for c in kust["components"]] == [["coordinator", "nightly"]]


def test_guide_creates_and_cleans_up_caller_auth_secret() -> None:
    guide_yaml = (COORD_DIR / "guide.yaml").read_text(encoding="utf-8")
    assert f"kubectl create secret generic {SECRET_NAME}" in guide_yaml
    assert f'--from-literal="{SECRET_FILE.name}=' in guide_yaml
    assert f"kubectl delete secret {SECRET_NAME}" in guide_yaml


def test_guide_uses_release_name_not_guide_name() -> None:
    guide_yaml = (COORD_DIR / "guide.yaml").read_text(encoding="utf-8")
    assert "RELEASE_NAME: pd-disaggregation-coordinator" in guide_yaml
    assert "GUIDE_NAME" not in guide_yaml
    assert (
        'ROUTER_VALUES="${REPO_ROOT}/guides/pd-disaggregation/coord/router/'
        'pd-disaggregation-coordinator.values.yaml"' in guide_yaml
    )


def test_sidecar_and_coord_have_self_contained_disaggregatedsets() -> None:
    for subdir in ("sidecar", "coord"):
        ms_dir = REPO_ROOT / "guides/pd-disaggregation" / subdir / "modelserver"
        ds_files = [
            p
            for p in ms_dir.rglob("*.yaml")
            if any(
                d and d.get("kind") == "DisaggregatedSet"
                for d in yaml.safe_load_all(p.read_text(encoding="utf-8"))
            )
        ]
        assert any("gpu/vllm" in str(p) for p in ds_files), f"missing gpu/vllm DisaggregatedSet under {ms_dir}"
        assert any(
            "tpu/v7-dynamic-slice/vllm" in str(p) for p in ds_files
        ), f"missing tpu/v7-dynamic-slice/vllm DisaggregatedSet under {ms_dir}"
