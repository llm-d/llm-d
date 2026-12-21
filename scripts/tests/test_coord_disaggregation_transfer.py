"""Encoder-output and KV-cache transfer in the Coordinator Disaggregation guide.

The "Create the caller-auth Secret" step of the guide README states the effect of
the caller-auth signature. These tests keep the Coordinator and every EPP
configuration of the guide on one shared key file, keep sanitization on for
other callers, and keep the EPP and the Coordinator on images with the same
llm-d-router tag.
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
    """Return the read-only mount path of the caller-auth Secret key file."""
    (volume,) = [v for v in volumes if v.get("secret", {}).get("secretName") == SECRET_NAME]
    assert volume["secret"]["items"] == [{"key": SECRET_FILE.name, "path": SECRET_FILE.name}]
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
    # The chart mounts the Secret of router.callerAuth. A second mount of it in
    # the EPP values would duplicate the volume name or the mount path.
    values = _load(path)["router"]
    assert "callerAuth" not in values
    assert "volumes" not in values["epp"]
    assert "volumeMounts" not in values["epp"]


def test_shared_file_names_only_the_secret_for_the_chart_to_mount() -> None:
    # The chart mounts router.callerAuth.secretName at the directory of SECRET_FILE.
    values = _load(ROUTER_DIR / "caller-auth.values.yaml")
    assert values == {"router": {"callerAuth": {"secretName": SECRET_NAME}}}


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


def _readme_commands() -> list[str]:
    """Return each fenced bash block of the guide README as one line."""
    readme = (GUIDE_DIR / "README.md").read_text()
    blocks = re.findall(r"```bash\n(.*?)```", readme, flags=re.DOTALL)
    return [" ".join(block.replace("\\\n", " ").split()) for block in blocks]


def _secret_command() -> str:
    (command,) = [c for c in _readme_commands() if f"create secret generic {SECRET_NAME}" in c]
    return command


def test_readme_creates_the_secret_with_the_key_file_name() -> None:
    key = re.search(r"--from-literal=\"?(\w+)=", _secret_command())
    assert key is not None
    assert key.group(1) == SECRET_FILE.name


def test_readme_keeps_an_existing_secret() -> None:
    """A second run must not replace the key that running pods read at startup."""
    command = _secret_command()
    assert re.search(rf"kubectl get secret {SECRET_NAME} .*\|\| *kubectl create secret generic {SECRET_NAME} ", command)
    assert "kubectl apply" not in command


def test_readme_installs_each_epp_with_the_secret_mount() -> None:
    release = "${GUIDE_NAME}"
    installs = [
        install
        for command in _readme_commands()
        for install in command.split("helm install ")[1:]
        if install.startswith(release)
    ]
    assert installs
    assert all("router/caller-auth.values.yaml" in install for install in installs)


def _coordinator_image_tag() -> str:
    """Return the tag of the Coordinator image component that the guide selects."""
    kust = _load(COORDINATOR_DIR / "kustomization.yaml")
    (component,) = [c for c in kust["components"] if "/images/coordinator/" in c]
    (image,) = _load(COORDINATOR_DIR / component / "kustomization.yaml")["images"]
    return image["newTag"]


@pytest.mark.parametrize("path", EPP_VALUES, ids=lambda p: p.name)
def test_epp_and_coordinator_images_have_the_same_tag(path: Path) -> None:
    assert _epp(path)["image"]["tag"] == _coordinator_image_tag()
