"""Encoder-output and KV-cache transfer in the Coordinator Disaggregation guide.

The Coordinator writes ec_transfer_params and kv_transfer_params on its phase
calls. An EPP keeps these fields only on a call that carries a valid caller-auth
signature. Without one it removes them, each role computes the request locally,
and the response is still HTTP 200. These tests keep the Coordinator and every
EPP configuration of the guide on one shared key file, keep sanitization on for
other callers, and keep the EPP and the Coordinator on images built from the
same llm-d-router branch.
"""

import re
from pathlib import Path, PurePosixPath

import pytest
import yaml

GUIDE_DIR = Path(__file__).resolve().parents[2] / "guides/coord-disaggregation"
ROUTER_DIR = GUIDE_DIR / "router"
COORDINATOR_DIR = GUIDE_DIR / "coordinator/base"
EPP_VALUES = sorted(ROUTER_DIR.glob("coord-disaggregation*.values.yaml"))
COORDINATOR_CONFIGS = ["configmap.yaml", "patch-pd-only.yaml"]

SECRET_NAME = "llm-d-coordinator-caller-auth"
SECRET_FILE = PurePosixPath("/etc/llm-d/caller-auth/secret")


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def _epp(path: Path) -> dict:
    return _load(path)["router"]["epp"]


def _secret_mount_path(volumes: list[dict], mounts: list[dict]) -> str:
    """Return the read-only mount path of the caller-auth Secret."""
    (volume,) = [v for v in volumes if v.get("secret", {}).get("secretName") == SECRET_NAME]
    (mount,) = [m for m in mounts if m["name"] == volume["name"]]
    assert mount["readOnly"] is True
    return mount["mountPath"]


def test_all_epp_values_files_are_found() -> None:
    assert [p.name for p in EPP_VALUES] == [
        "coord-disaggregation-decode.values.yaml",
        "coord-disaggregation-encode.values.yaml",
        "coord-disaggregation-prefill.values.yaml",
        "coord-disaggregation.values.yaml",
    ]


@pytest.mark.parametrize("path", EPP_VALUES, ids=lambda p: p.name)
def test_epp_keeps_the_transfer_fields_of_signed_calls_only(path: Path) -> None:
    epp = _epp(path)
    config = yaml.safe_load(epp["pluginsCustomConfig"][epp["pluginsConfigFile"]])
    handler = config["requestHandler"]
    # An unset policy is strip. trustCaller keeps the fields of every caller.
    assert handler.get("bodyFieldsSanitizationPolicy", "strip") in {"strip", "reject"}
    assert handler["trustedCallerAuth"]["secretFile"] == str(SECRET_FILE)


@pytest.mark.parametrize("path", EPP_VALUES, ids=lambda p: p.name)
def test_epp_values_leave_the_mount_to_the_shared_file(path: Path) -> None:
    # Helm replaces lists across values files, so a list here would drop the mount.
    epp = _epp(path)
    assert "volumes" not in epp
    assert "volumeMounts" not in epp


def test_epp_mounts_the_secret_at_the_key_file_directory() -> None:
    epp = _epp(ROUTER_DIR / "caller-auth.values.yaml")
    assert _secret_mount_path(epp["volumes"], epp["volumeMounts"]) == str(SECRET_FILE.parent)


def test_coordinator_mounts_the_secret_at_the_key_file_directory() -> None:
    docs = yaml.safe_load_all((COORDINATOR_DIR / "deployment.yaml").read_text())
    (deployment,) = [d for d in docs if d["kind"] == "Deployment"]
    pod = deployment["spec"]["template"]["spec"]
    (container,) = pod["containers"]
    assert _secret_mount_path(pod["volumes"], container["volumeMounts"]) == str(SECRET_FILE.parent)


@pytest.mark.parametrize("name", COORDINATOR_CONFIGS)
def test_coordinator_signs_with_the_key_file(name: str) -> None:
    config = yaml.safe_load(_load(COORDINATOR_DIR / name)["data"]["coordinator.yaml"])
    assert config["gateway"]["auth_secret_file"] == str(SECRET_FILE)


def test_readme_creates_the_secret_with_the_key_file_name() -> None:
    readme = (GUIDE_DIR / "README.md").read_text()
    create = re.search(rf"kubectl create secret generic {SECRET_NAME} \\\n\s+--from-literal=\"(\w+)=", readme)
    assert create is not None
    assert create.group(1) == SECRET_FILE.name


def test_readme_installs_each_epp_with_the_secret_mount() -> None:
    readme = (GUIDE_DIR / "README.md").read_text()
    installs = re.findall(r"helm install .*?--version", readme, flags=re.DOTALL)
    assert len(installs) == 2
    assert all("router/caller-auth.values.yaml" in install for install in installs)


@pytest.mark.parametrize("path", EPP_VALUES, ids=lambda p: p.name)
def test_epp_image_tracks_main(path: Path) -> None:
    assert _epp(path)["image"]["tag"] == "main"


def test_coordinator_image_tracks_main() -> None:
    kust = _load(COORDINATOR_DIR / "kustomization.yaml")
    assert [c.rsplit("/", 2)[-2:] for c in kust["components"]] == [["coordinator", "nightly"]]
