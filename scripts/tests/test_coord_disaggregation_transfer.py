"""Encoder-output and KV-cache transfer in the Coordinator Disaggregation guide.

The Coordinator writes ec_transfer_params and kv_transfer_params on its phase
calls. An EPP that does not trust its caller removes these fields, each role
then computes the request locally, and the response is still HTTP 200. These
tests keep every EPP configuration of the guide on trustCaller, and keep the
EPP and the Coordinator on images built from the same llm-d-router branch.
"""

from pathlib import Path

import pytest
import yaml

GUIDE_DIR = Path(__file__).resolve().parents[2] / "guides/coord-disaggregation"
EPP_VALUES = sorted((GUIDE_DIR / "router").glob("*.values.yaml"))


def _epp(path: Path) -> dict:
    return yaml.safe_load(path.read_text())["router"]["epp"]


def test_all_epp_values_files_are_found() -> None:
    assert [p.name for p in EPP_VALUES] == [
        "coord-disaggregation-decode.values.yaml",
        "coord-disaggregation-encode.values.yaml",
        "coord-disaggregation-prefill.values.yaml",
        "coord-disaggregation.values.yaml",
    ]


@pytest.mark.parametrize("path", EPP_VALUES, ids=lambda p: p.name)
def test_epp_keeps_the_transfer_fields(path: Path) -> None:
    epp = _epp(path)
    config = yaml.safe_load(epp["pluginsCustomConfig"][epp["pluginsConfigFile"]])
    assert config["requestHandler"] == {"bodyFieldsSanitizationPolicy": "trustCaller"}


@pytest.mark.parametrize("path", EPP_VALUES, ids=lambda p: p.name)
def test_epp_image_tracks_main(path: Path) -> None:
    assert _epp(path)["image"]["tag"] == "main"


def test_coordinator_image_tracks_main() -> None:
    kust = yaml.safe_load((GUIDE_DIR / "coordinator/base/kustomization.yaml").read_text())
    assert [c.rsplit("/", 2)[-2:] for c in kust["components"]] == [["coordinator", "nightly"]]
