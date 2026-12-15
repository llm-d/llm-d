"""EPP configs of the Coordinator Disaggregation guide.

The Coordinator writes kv_transfer_params and ec_transfer_params into the prefill
and decode calls it sends through the Gateway. An EPP drops caller copies of those
fields unless its requestHandler trusts the caller, and the request still returns
200, so these tests check the policy of every EPP that serves those calls.
"""

from pathlib import Path

import pytest
import yaml

ROUTER_DIR = Path(__file__).resolve().parents[2] / "guides/coord-disaggregation/router"
# The encode EPP is left out: encode calls carry neither field.
TRANSFER_EPP_VALUES = [
    "coord-disaggregation.values.yaml",
    "coord-disaggregation-prefill.values.yaml",
    "coord-disaggregation-decode.values.yaml",
]


def _epp_config(values_file: str) -> dict:
    epp = yaml.safe_load((ROUTER_DIR / values_file).read_text())["router"]["epp"]
    return yaml.safe_load(epp["pluginsCustomConfig"][epp["pluginsConfigFile"]])


@pytest.mark.parametrize("values_file", TRANSFER_EPP_VALUES)
def test_epp_keeps_coordinator_transfer_fields(values_file: str) -> None:
    request_handler = _epp_config(values_file).get("requestHandler", {})
    assert request_handler.get("bodyFieldsSanitizationPolicy") == "trustCaller"
