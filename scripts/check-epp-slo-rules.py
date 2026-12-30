#!/usr/bin/env python3
"""Validate the EPP SLO PrometheusRule and run its native promtool tests."""

import argparse
from pathlib import Path
import shutil
import subprocess
import tempfile

import yaml


ROOT = Path(__file__).resolve().parents[1]
RULE = ROOT / "guides/recipes/observability/alerts/epp-slo-alerting-rules.yaml"
TEST = ROOT / "guides/recipes/observability/tests/epp-slo-alerting-rules.test.yaml"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--promtool", default="promtool", help="promtool executable (default: PATH)")
    args = parser.parse_args()
    promtool = shutil.which(args.promtool)
    if promtool is None:
        parser.error(f"promtool executable not found: {args.promtool}")

    resource = yaml.safe_load(RULE.read_text())
    with tempfile.TemporaryDirectory(prefix="llm-d-slo-rules-") as directory:
        work = Path(directory)
        rules = work / "epp-slo-alerting-rules.rules.yaml"
        rules.write_text(yaml.safe_dump(resource["spec"], sort_keys=False))
        tests = work / TEST.name
        shutil.copyfile(TEST, tests)
        for command in (("check", "rules", str(rules)), ("test", "rules", str(tests))):
            result = subprocess.run([promtool, *command], cwd=work, check=False)
            if result.returncode:
                return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
