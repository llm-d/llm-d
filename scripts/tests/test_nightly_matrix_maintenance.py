"""Tests for the "maintenance" state of the Nightly Testing matrix.

A provider listed in matrix_common.MAINTENANCE renders a static shields badge in
place of the live endpoint, so lane runs cannot overwrite it. The failures worth
catching are silent ones: a label that shields mis-parses, a flagged provider
whose cells still point at the live endpoint, other columns changing, and a
typo in MAINTENANCE that flags nothing.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import matrix_common as mc  # noqa: E402

SPEC = importlib.util.spec_from_file_location("sync_nightly_matrix", SCRIPTS_DIR / "sync-nightly-matrix.py")
assert SPEC and SPEC.loader
nightly = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(nightly)


def _column(table: str, provider: str) -> list[str]:
    """Cells of one provider column, header and separator rows excluded."""
    idx = 1 + mc.PROVIDERS.index(provider)
    return [row[1:-1].split("|")[idx] for row in table.splitlines()[2:]]


def test_maintenance_badge_escapes_shields_separators():
    assert mc.maintenance_badge("VLLM ROCM MORI WIDE-EP") == (
        "https://img.shields.io/badge/VLLM%20ROCM%20MORI%20WIDE--EP-maintenance-blueviolet"
    )
    assert mc.maintenance_badge("a_b/c") == "https://img.shields.io/badge/a__b%2Fc-maintenance-blueviolet"


def test_flagged_provider_renders_only_maintenance_badges(monkeypatch):
    workflows = mc.discover_workflows()
    monkeypatch.setattr(mc, "MAINTENANCE", set())
    live = nightly.generate_table(workflows)
    monkeypatch.setattr(mc, "MAINTENANCE", {"ibm"})
    flagged = nightly.generate_table(workflows)

    ibm_cells = [cell for cell in _column(flagged, "ibm") if cell.strip()]
    assert ibm_cells, "expected at least one IBM lane in the matrix"
    for cell in ibm_cells:
        assert "-maintenance-blueviolet" in cell
        assert mc.SHIELDS_ENDPOINT not in cell
        assert f"{mc.BADGE_BASE}/nightly-e2e-" in cell  # still links to the workflow

    for provider in mc.PROVIDERS:
        if provider != "ibm":
            assert _column(flagged, provider) == _column(live, provider)


def test_maintenance_badge_keeps_the_lane_badge_label(monkeypatch):
    monkeypatch.setattr(mc, "MAINTENANCE", {"ibm"})
    cell = nightly.badge(
        "gpu", "nightly-e2e-optimized-baseline-ibm-acc-gpu-vllm-x.yaml",
        "optimized-baseline-ocp", "vllm", "x", "ibm",
    )
    assert "/badge/VLLM%20GPU-maintenance-blueviolet" in cell


def test_unknown_maintenance_provider_is_rejected(monkeypatch):
    monkeypatch.setattr(mc, "MAINTENANCE", {"IBM"})
    with pytest.raises(ValueError, match="IBM"):
        nightly.generate_table(mc.discover_workflows())
