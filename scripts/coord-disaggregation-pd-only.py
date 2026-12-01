#!/usr/bin/env python3
"""Generate the PD-only copies of the Coordinator Disaggregation guide's configuration.

Two pieces of the guide's configuration cannot be overridden in place for the PD-only
variant, so the variant ships full copies of them, generated from the originals:

- router/coord-disaggregation-pd-only.values.yaml: the rollout screener's
  requiredRoles sits inside the router's pluginsCustomConfig string, which Helm cannot
  edit inside. The copy is the original plugin config, comments included, with
  requiredRoles set to the PD-only roles.
- coordinator/components/pd-only/patch-pd-only.yaml: the Coordinator reads one
  coordinator.yaml from its ConfigMap, and a patch on that key replaces it whole. The
  copy is the original coordinator.yaml, comments included, without ec_connector and
  without the replace-media-urls, render and encode steps.

Edit the originals, then run this script; --check fails if a committed copy differs
from what it would generate (scripts/tests/test_coord_disaggregation_pd_only.py runs it).

    python3 scripts/coord-disaggregation-pd-only.py [--check]
"""

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GUIDE_DIR = REPO_ROOT / "guides/coord-disaggregation"
ROUTER_VALUES = GUIDE_DIR / "router/coord-disaggregation.values.yaml"
PD_ONLY_VALUES = GUIDE_DIR / "router/coord-disaggregation-pd-only.values.yaml"
BASE_CONFIGMAP = GUIDE_DIR / "coordinator/base/configmap.yaml"
PD_ONLY_PATCH = GUIDE_DIR / "coordinator/components/pd-only/patch-pd-only.yaml"

PD_ONLY_ROLES = "[prefill, decode]"
PD_ONLY_STEPS = ("conditional-decode", "prefill", "decode")

GENERATED = "## Generated from {src} by scripts/coord-disaggregation-pd-only.py:\n## edit that file and rerun the script."

VALUES_HEADER = """\
## PD-only variant of the single-EPP router: layer after coord-disaggregation.values.yaml.
{generated}
##
## With no encode role the rollout screener must not require one: it offers only a
## revision with a Ready pod of every required role, so with encode listed and no
## encode pods it drops every endpoint and the EPP answers 503 on each request.
## requiredRoles sits inside the pluginsCustomConfig string below, which Helm cannot
## edit in place, so this file repeats the whole plugin config with
## requiredRoles: {roles} as its only change (comments included).
## The encode profile and filter stay: with no encode-labeled pods and no encode step
## in the PD-only Coordinator pipeline, they are never called.
## See the PD-only note in ../README.md's Installation Instructions.

"""

PATCH_HEADER = """\
# PD-only pipeline: drops replace-media-urls, render, and encode -- see the
# PD-only note in ../../../README.md's Installation Instructions for why (no encode
# role means no multimedia handling; the render step normalizes multimodal
# input for the encode/prefill phases, so it goes too). ec_connector is dropped
# too -- encoder-cache transfer only matters with an encode role in the pipeline.
{generated}
#
# A strategic-merge patch on the Coordinator's ConfigMap that replaces the whole
# coordinator.yaml, so every other field, comments included, is the text of
# ../../base/configmap.yaml (relative paths in those comments are relative to base).
# The pd-only and pd-only-gke overlays apply it through this component.
# ${{GATEWAY_ADDRESS}} is left as is, for the README command's `| envsubst` after
# the build, as in base.
"""


def _block(lines: list[str], start: int) -> list[str]:
    """Lines of the YAML block scalar whose key is on lines[start], up to the first
    non-blank line indented no deeper than that key."""
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = start + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        end += 1
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


def pd_only_values() -> str:
    lines = ROUTER_VALUES.read_text().splitlines()
    [start] = [i for i, line in enumerate(lines) if line.strip() == "coordinator-plugins.yaml: |"]
    block = _block(lines, start)
    roles = [i for i, line in enumerate(block) if re.match(r"\s*requiredRoles:\s*\[", line)]
    if len(roles) != 1:
        raise SystemExit(f"{ROUTER_VALUES}: expected one requiredRoles line, found {len(roles)}")
    line = block[roles[0]]
    block[roles[0]] = line[: line.index("requiredRoles:")] + f"requiredRoles: {PD_ONLY_ROLES}"
    header = VALUES_HEADER.format(generated=GENERATED.format(src="coord-disaggregation.values.yaml"),
                                  roles=PD_ONLY_ROLES)
    return header + "\n".join(["router:", "  epp:", "    pluginsCustomConfig:", *block]) + "\n"


def pd_only_patch() -> str:
    lines = BASE_CONFIGMAP.read_text().splitlines()
    [start] = [i for i, line in enumerate(lines) if line.strip() == "coordinator.yaml: |"]
    block = _block(lines, start)
    out, i = [], 0
    while i < len(block):
        line = block[i]
        if re.match(r"\s*ec_connector:", line):
            i += 1
            continue
        step = re.match(r"(\s*)- type: (\S+)", line)
        if step and step.group(2) not in PD_ONLY_STEPS:
            # Drop the whole list item: its lines up to the next item or a shallower line.
            indent = len(step.group(1))
            i += 1
            while i < len(block) and (not block[i].strip() or len(block[i]) - len(block[i].lstrip()) > indent):
                i += 1
            continue
        out.append(line)
        i += 1
    steps = [m.group(1) for m in (re.match(r"\s*- type: (\S+)", x) for x in out) if m]
    if tuple(steps) != PD_ONLY_STEPS:
        raise SystemExit(f"{BASE_CONFIGMAP}: PD-only steps came out as {steps}, expected {list(PD_ONLY_STEPS)}")
    header = PATCH_HEADER.format(generated=GENERATED.format(src="../../base/configmap.yaml").replace("## ", "# "))
    head = lines[:start]  # apiVersion / kind / metadata / data
    return header + "\n".join([*head, *out]) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="fail if a committed copy is not up to date")
    a = ap.parse_args()
    stale = []
    for path, text in ((PD_ONLY_VALUES, pd_only_values()), (PD_ONLY_PATCH, pd_only_patch())):
        if a.check:
            if path.read_text() != text:
                stale.append(path.relative_to(REPO_ROOT))
        else:
            path.write_text(text)
    if stale:
        print("out of date (run scripts/coord-disaggregation-pd-only.py): " + ", ".join(map(str, stale)), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
