"""Tests for scripts/guide.py — the emit subcommand and the flow-control
nightly contract. README staleness across converted guides is covered by
`guide.py render guides/*/ --check` (the other step of the same CI job), not
duplicated here.

Run from the repo root:

    python -m pytest scripts/tests/ -v
"""

import re
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
GUIDES_DIR = REPO_ROOT / "guides"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import guide  # noqa: E402


def _minimal(**overrides):
    """A minimal valid guide dict for emit_script unit tests."""
    data = {
        "name": "test-guide",
        "env": {
            "static": {
                "REPO_ROOT": "$(realpath $(git rev-parse --show-toplevel))",
                "NAMESPACE": "test-ns",
                "FLAVOR": {"default": "base", "values": ["base", "gke"]},
                "SECRET_TOKEN": {"default": "PLACEHOLDER", "sensitive": True},
            },
            "source": ["${REPO_ROOT}/guides/env.sh"],
        },
        "deploy": [{"run": "echo deploy"}],
    }
    data.update(overrides)
    return data


# --------------------------------------------------------------------------
# env emission
# --------------------------------------------------------------------------


def test_env_default_emitted_verbatim():
    out = guide.emit_script(_minimal(), ["env"])
    # Command substitution in a default must survive unquoted so it runs at
    # execution time.
    assert "export REPO_ROOT=$(realpath $(git rev-parse --show-toplevel))" in out
    assert "export NAMESPACE=test-ns" in out
    assert "source ${REPO_ROOT}/guides/env.sh" in out


def test_env_override_is_shell_quoted():
    out = guide.emit_script(
        _minimal(), ["env"], {"NAMESPACE": "--set a.b=c with spaces"}
    )
    assert "export NAMESPACE='--set a.b=c with spaces'" in out


def test_sensitive_without_override_emits_no_placeholder():
    out = guide.emit_script(_minimal(), ["env"])
    assert "PLACEHOLDER" not in out
    assert "export SECRET_TOKEN" not in out
    assert "# SECRET_TOKEN is sensitive" in out


def test_sensitive_with_override_is_exported_quoted():
    out = guide.emit_script(_minimal(), ["env"], {"SECRET_TOKEN": "s3cr3t token"})
    assert "export SECRET_TOKEN='s3cr3t token'" in out
    assert "PLACEHOLDER" not in out


def test_unknown_var_override_is_an_error():
    with pytest.raises(guide.GuideError, match="NOT_DECLARED"):
        guide.emit_script(_minimal(), ["env"], {"NOT_DECLARED": "x"})


def test_override_outside_declared_values_is_an_error():
    # A typo'd override would otherwise when:-filter every gated step away
    # and emit an empty script with exit 0.
    with pytest.raises(guide.GuideError, match="gek"):
        guide.emit_script(_minimal(), ["env"], {"FLAVOR": "gek"})
    ok = guide.emit_script(_minimal(), ["env"], {"FLAVOR": "gke"})
    assert "export FLAVOR=gke" in ok


def test_yaml_null_and_bool_env_values_fail_validation():
    # YAML `VAR:` / `VAR: true` would emit `export VAR=None` / `export VAR=True`.
    data = _minimal()
    data["env"]["static"]["NULLED"] = None
    data["env"]["static"]["BOOLED"] = True
    data["env"]["static"]["BADDEFAULT"] = {"default": None}
    findings = guide.Guide.from_text(yaml_text=yaml.safe_dump(data)).check()
    msgs = "\n".join(str(f) for f in findings)
    assert "env.static.NULLED" in msgs
    assert "env.static.BOOLED" in msgs
    assert "env.static.BADDEFAULT" in msgs


@pytest.mark.parametrize(
    "spec, finding_path",
    [
        (["one", "two"], "env.static.BAD"),
        ({"default": ["one", "two"]}, "env.static.BAD.default"),
    ],
)
def test_list_env_values_fail_validation_and_cli_emit(tmp_path, capsys, spec, finding_path):
    data = _minimal()
    data["env"]["static"]["BAD"] = spec
    bad_yaml = yaml.safe_dump(data)
    findings = guide.Guide.from_text(yaml_text=bad_yaml).check_yaml()
    assert any(finding_path in str(f) and "must be a string" in str(f) for f in findings)

    path = tmp_path / "guide.yaml"
    path.write_text(bad_yaml)
    assert guide.main(["emit", str(path), "env"]) == 1
    assert "export BAD=" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "section, steps, path",
    [
        ("deploy", [{"run": "echo gke", "when": {"FLAVOR": ["gek"]}}], "deploy[0]"),
        ("deploy", {"gateway": [{"run": "echo gke", "when": {"FLAVOR": ["gek"]}}]}, "deploy.gateway[0]"),
        ("cleanup", [{"run": "echo gke", "when": {"FLAVOR": ["gek"]}}], "cleanup[0]"),
    ],
)
def test_when_value_outside_declared_values_fails_validation(section, steps, path):
    # A typo'd when: value would otherwise pass check and drop the step from
    # every emitted script, since --var already rejects that value.
    data = _minimal(**{section: steps})
    msgs = [str(f) for f in guide.check_yaml(data)]
    assert any(f"{path}:" in m and "'gek'" in m and "not in declared values" in m for m in msgs)

    fixed = yaml.safe_load(yaml.safe_dump(data).replace("gek", "gke"))
    assert not [str(f) for f in guide.check_yaml(fixed)]


def test_when_value_check_skips_malformed_steps_and_free_variables():
    # A step that is not a map gets its schema error, not a crash, and a
    # variable without a values: list accepts any when: value.
    data = _minimal(deploy=["echo not a map", {"run": "echo ns", "when": {"NAMESPACE": ["anything"]}}])
    msgs = [str(f) for f in guide.check_yaml(data)]
    assert len(msgs) == 1 and "deploy[0]" in msgs[0] and "must be a map" in msgs[0]


def test_non_bool_sensitive_flag_fails_validation():
    # `sensitive: "true"` passed validation as non-sensitive but was treated
    # as sensitive by render and emit — the export silently vanished.
    data = _minimal()
    data["env"]["static"]["TOKEN"] = {"default": "x", "sensitive": "true"}
    findings = guide.Guide.from_text(yaml_text=yaml.safe_dump(data)).check()
    assert any("TOKEN" in str(f) and "boolean" in str(f) for f in findings)


def test_invalid_env_var_name_fails_validation():
    data = _minimal()
    data["env"]["static"]["BAD-NAME"] = "value"
    findings = guide.Guide.from_text(yaml_text=yaml.safe_dump(data)).check()
    assert any("BAD-NAME" in str(f) and "identifier" in str(f) for f in findings)

    data["env"]["static"].pop("BAD-NAME")
    data["env"]["static"]["lowercase_is_valid"] = "value"
    findings = guide.Guide.from_text(yaml_text=yaml.safe_dump(data)).check()
    assert findings.ok()


def test_provenance_records_var_names_not_values():
    out = guide.emit_script(_minimal(), ["env"], {"SECRET_TOKEN": "hunter2"})
    header = out.split("# === ")[0]
    assert "SECRET_TOKEN" in header
    assert "hunter2" not in header


# --------------------------------------------------------------------------
# step filtering
# --------------------------------------------------------------------------


def test_skip_in_filters_by_context():
    data = _minimal(
        deploy=[
            {"run": "echo always"},
            {"run": "echo not-in-ci", "skip_in": ["ci"]},
        ]
    )
    everywhere = guide.emit_script(data, ["deploy"])
    assert "echo always" in everywhere and "echo not-in-ci" in everywhere
    ci = guide.emit_script(data, ["deploy"], contexts={"ci"})
    assert "echo always" in ci and "echo not-in-ci" not in ci


def test_when_filter_uses_default_and_override():
    data = _minimal(
        deploy=[
            {"run": "echo base-only", "when": {"FLAVOR": ["base"]}},
            {"run": "echo gke-only", "when": {"FLAVOR": ["gke"]}},
        ]
    )
    by_default = guide.emit_script(data, ["deploy"])
    assert "echo base-only" in by_default and "echo gke-only" not in by_default
    overridden = guide.emit_script(data, ["deploy"], {"FLAVOR": "gke"})
    assert "echo gke-only" in overridden and "echo base-only" not in overridden


_BOOL_GUIDE = """
name: test-guide
env:
  static:
    MONITORING: {default: "false", values: %s}
deploy:
  - run: echo always
  - when: {MONITORING: [true]}
    run: echo monitoring
"""


def test_unquoted_yaml_boolean_values_accept_string_default():
    # `values: [false, true]` parses as Python bools; the default is a string.
    data = yaml.safe_load(_BOOL_GUIDE % "[false, true]")
    findings = guide.check_yaml(data)
    assert findings.ok(), findings.errors
    out = guide.emit_script(data, ["deploy"], {"MONITORING": "true"})
    assert "echo monitoring" in out


def test_unquoted_yaml_boolean_in_when_matches_override():
    # check passes with quoted values, so an unquoted `when:` list must not
    # silently drop the gated step from the emitted script.
    data = yaml.safe_load(_BOOL_GUIDE % '["false", "true"]')
    assert guide.check_yaml(data).ok()
    assert "echo monitoring" not in guide.emit_script(data, ["deploy"])
    out = guide.emit_script(data, ["deploy"], {"MONITORING": "true"})
    assert "echo monitoring" in out


def test_unquoted_yaml_booleans_render_as_yaml_spells_them():
    # The README must offer values that `--var` accepts, not str(True).
    data = yaml.safe_load(_BOOL_GUIDE % "[false, true]")
    assert "options: false, true" in guide.render_path(data, "env.static")
    assert "# only when MONITORING=true:" in guide.render_path(data, "deploy")
    with pytest.raises(guide.GuideError, match=r"\['false', 'true'\]"):
        guide.emit_script(data, ["deploy"], {"MONITORING": "True"})


def test_when_on_sensitive_var_without_override_is_an_error():
    # Branch selection must never key off the README placeholder default.
    data = _minimal(
        deploy=[{"run": "echo gated", "when": {"SECRET_TOKEN": ["real"]}}]
    )
    with pytest.raises(guide.GuideError, match="SECRET_TOKEN"):
        guide.emit_script(data, ["deploy"])
    out = guide.emit_script(data, ["deploy"], {"SECRET_TOKEN": "real"})
    assert "echo gated" in out


def test_fully_filtered_section_is_marked_not_silent():
    data = _minimal(deploy=[{"run": "echo skipped", "skip_in": ["ci"]}])
    out = guide.emit_script(data, ["deploy"], contexts={"ci"})
    assert "echo skipped" not in out
    assert "# (no steps after skip_in/when filtering)" in out


def test_steps_join_with_blank_lines_and_no_when_comment():
    data = _minimal(deploy=[{"run": "echo one"}, {"run": "echo two"}])
    out = guide.emit_script(data, ["deploy"])
    assert "echo one\n\necho two" in out
    assert "# only when" not in out


# --------------------------------------------------------------------------
# sections and script shape
# --------------------------------------------------------------------------


def test_sections_emitted_in_cli_order():
    data = _minimal(
        deploy={"a": [{"run": "echo a"}], "b": [{"run": "echo b"}]},
        cleanup=[{"run": "echo clean"}],
    )
    out = guide.emit_script(data, ["cleanup", "deploy.b", "deploy.a"])
    assert out.index("=== cleanup ===") < out.index("=== deploy.b ===") < out.index(
        "=== deploy.a ==="
    )
    assert out.startswith("#!/usr/bin/env bash")
    assert "set -euo pipefail" in out


def test_unknown_section_is_an_error():
    with pytest.raises(guide.GuideError, match="no-such-section"):
        guide.emit_script(_minimal(), ["no-such-section"])


def test_emitting_parent_section_concatenates_all_subgroups():
    # Documented footgun (guides/templates/README.md): only `when:` encodes
    # exclusivity, so emitting a parent concatenates every named sub-group.
    # Locks the behavior the doc warns about — automation must pass specific
    # sub-paths for mutually exclusive modes.
    data = _minimal(
        deploy={
            "standalone": [{"run": "echo standalone"}],
            "gateway": [{"run": "echo gateway"}],
        }
    )
    out = guide.emit_script(data, ["deploy"])
    assert "echo standalone" in out
    assert "echo gateway" in out


def test_unhashable_yaml_key_is_reported_as_finding():
    data, finding = guide.parse_guide_yaml("{[a, b]: c}\n")
    assert data is None
    assert finding is not None
    assert "unhashable" in finding.message


def test_requirements_block_is_accepted():
    data = _minimal(requirements={"cluster": {"crds": ["a.example.io"]}, "modelServer": {}})
    assert guide.Guide.from_text(yaml_text=yaml.safe_dump(data)).check_yaml().ok()


@pytest.mark.parametrize(
    "requirements, message",
    [
        (["cluster"], "requirements: must be a map"),
        ({"network": {}}, "requirements: unknown key 'network'"),
        ({"cluster": ["crds"]}, "requirements.cluster: must be a map"),
        ({"modelServer": None}, "requirements.modelServer: must be a map"),
    ],
)
def test_malformed_requirements_fail_validation(requirements, message):
    data = _minimal(requirements=requirements)
    findings = guide.Guide.from_text(yaml_text=yaml.safe_dump(data)).check_yaml()
    assert any(message in str(f) for f in findings)


def test_cli_refuses_invalid_yaml(tmp_path, capsys):
    bad_yaml = "name: broken\nenv: {static: {}}\n"  # missing required deploy
    bad = tmp_path / "guide.yaml"
    bad.write_text(bad_yaml)
    rc = guide.main(["emit", str(bad), "env"])
    assert rc == 1
    assert "1 error(s)" in capsys.readouterr().err
    # The specific finding, asserted via the library (Findings.report writes to
    # a stream bound at import time, which pytest capture fixtures can't see).
    findings = guide.Guide.from_text(yaml_text=bad_yaml).check()
    assert any("missing required key 'deploy'" in str(f) for f in findings)


@pytest.mark.parametrize(
    "path, expected",
    [
        # Resolves, but to a string that render cannot fill.
        ("name", "don't know how to render node of type str"),
        # Does not resolve at all; same message as before render was added.
        ("nope", "path 'nope' not found in YAML"),
    ],
)
def test_check_md_reports_markers_that_render_rejects(path, expected):
    md = f"# Probe\n\n<!-- guide:{path} start -->\n```bash\necho x\n```\n<!-- guide:{path} end -->\n"
    g = guide.Guide.from_text(yaml_text=yaml.safe_dump(_minimal()), md_text=md)
    findings = list(g.check())
    assert len(findings) == 1, findings
    (f,) = findings
    assert f.source == "md" and f.line == 3
    assert f.message == f"guide:{path} — {expected}"
    # check now agrees with render about this marker.
    with pytest.raises(guide.GuideError):
        guide.render_md(g.data, md)


def test_cli_emits_to_stdout(tmp_path, capsys):
    ok = tmp_path / "guide.yaml"
    ok.write_text(
        "name: ok\n"
        "env:\n  static:\n    NAMESPACE: ns\n"
        "deploy:\n  - run: echo hi\n"
    )
    rc = guide.main(["emit", str(tmp_path), "env", "deploy", "--var", "NAMESPACE=other"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "export NAMESPACE=other" in out
    assert "echo hi" in out


def test_cli_rejects_malformed_var(tmp_path, capsys):
    ok = tmp_path / "guide.yaml"
    ok.write_text("name: ok\nenv:\n  static:\n    A: b\ndeploy:\n  - run: echo hi\n")
    rc = guide.main(["emit", str(tmp_path), "env", "--var", "NOEQUALS"])
    assert rc == 2
    assert "--var must be NAME=VALUE" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["check", "render"])
def test_cli_selection_flags_still_guarded(command, tmp_path, capsys):
    # main() applies the target-selection guard only to namespaces carrying
    # the _needs_selection default set by add_common (emit has no --yaml/--md
    # and must skip it). Both halves of the guard must hold for both commands.
    rc = guide.main([command])
    assert rc == 2
    assert "nothing to do" in capsys.readouterr().err

    rc = guide.main([command, str(tmp_path), "--yaml", str(tmp_path / "guide.yaml")])
    assert rc == 2
    assert "not both" in capsys.readouterr().err


# --------------------------------------------------------------------------
# model guide monitoring cleanup
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("guide_relpath", "monitoring_path", "extra_vars", "expect_when_enabled"),
    [
        (
            "models/nemotron-3-ultra",
            "${REPO_ROOT}/guides/recipes/modelserver/components/monitoring-pd",
            {},
            True,
        ),
        (
            "models/qwen3-5-397b",
            "${REPO_ROOT}/guides/recipes/modelserver/components/monitoring-pd",
            {},
            True,
        ),
        (
            "models/deepseek-v4",
            "${REPO_ROOT}/guides/models/${GUIDE_NAME}/monitoring",
            {},
            True,
        ),
        (
            "models/glm-5-2",
            "${REPO_ROOT}/guides/models/${GUIDE_NAME}/monitoring",
            {"ACCELERATOR_TYPE": "gpu"},
            True,
        ),
        (
            "models/glm-5-2",
            "${REPO_ROOT}/guides/models/${GUIDE_NAME}/monitoring",
            {"ACCELERATOR_TYPE": "tpu"},
            False,
        ),
        (
            "models/kimi-k3-1",
            "${REPO_ROOT}/guides/recipes/modelserver/components/monitoring",
            {},
            True,
        ),
        (
            "wide-ep",
            "${REPO_ROOT}/guides/${GUIDE_NAME}/monitoring",
            {},
            True,
        ),
    ],
)
@pytest.mark.parametrize("monitoring", [None, "false", "true"])
def test_model_monitoring_cleanup_matches_deployment(
    guide_relpath, monitoring_path, extra_vars, expect_when_enabled, monitoring
):
    target_guide = guide.Guide.load(GUIDES_DIR / guide_relpath)
    variables = dict(extra_vars)
    if monitoring is not None:
        variables["MONITORING"] = monitoring
    deploy = target_guide.emit(["deploy.monitoring"], variables=variables)
    cleanup = target_guide.emit(["cleanup"], variables=variables)
    expected = (monitoring == "true") and expect_when_enabled

    assert (monitoring_path in deploy) == expected
    assert (monitoring_path in cleanup) == expected
    assert "helm uninstall ${GUIDE_NAME} -n ${NAMESPACE}" in cleanup
    assert "kubectl delete namespace ${NAMESPACE}" in cleanup


# --------------------------------------------------------------------------
# flow-control nightly contract — what nightly-deploy-gke.sh relies on
# --------------------------------------------------------------------------

NIGHTLY_SCRIPT = GUIDES_DIR / "flow-control" / "scripts" / "nightly-deploy-gke.sh"
NIGHTLY_WORKFLOWS = {
    ("gpu", "gke"): (
        REPO_ROOT
        / ".github/workflows/nightly-e2e-flow-control-gke-acc-gpu-vllm-x.yaml"
    ),
    ("amd", "base"): (
        REPO_ROOT
        / ".github/workflows/nightly-e2e-flow-control-amd-ci-acc-rocm-vllm-x.yaml"
    ),
}

NIGHTLY_VARS = {
    "NAMESPACE": "llm-d-nightly-flow-control-gke-gpu",
    "INFRA_PROVIDER": "gke",
    "ROUTER_VALUES": "/tmp/flow-control.ci.values.yaml",
    "EXTRA_HELM_ARGS": "--set router.monitoring.prometheus.auth.enabled=false",
}


@pytest.fixture(scope="module")
def flow_control():
    return guide.Guide.load(GUIDES_DIR / "flow-control")


def test_nightly_crds_use_env_sh_release_urls(flow_control):
    out = flow_control.emit(
        ["env", "prerequisites.crds"], variables=NIGHTLY_VARS, contexts=["ci"]
    )
    # env.sh computes GAIE_URL/ROUTER_RELEASE_URL so that `latest` resolves to
    # the releases/latest/download path shape; hand-built
    # releases/download/${VERSION} URLs 404 on `latest` (issue #2341).
    assert "gateway-api-inference-extension/${GAIE_URL}/v1-manifests.yaml" in out
    assert "llm-d-router/${ROUTER_RELEASE_URL}/manifests.yaml" in out
    assert "releases/download/${GAIE_VERSION}" not in out


def test_pod_snapshot_uses_env_sh_release_url():
    snapshot = guide.Guide.load(GUIDES_DIR / "pod-snapshot")
    out = snapshot.emit(["env", "prerequisites.gaie"])
    assert "gateway-api-inference-extension/${GAIE_URL}/v1-manifests.yaml" in out
    assert "releases/download/${GAIE_VERSION}" not in out


def test_nightly_deploy_carries_ci_overrides(flow_control):
    out = flow_control.emit(
        ["env", "deploy.standalone"], variables=NIGHTLY_VARS, contexts=["ci"]
    )
    assert "export ROUTER_VALUES=/tmp/flow-control.ci.values.yaml" in out
    assert (
        "export EXTRA_HELM_ARGS='--set router.monitoring.prometheus.auth.enabled=false'"
        in out
    )
    # The helm step consumes both hooks.
    assert "-f ${ROUTER_VALUES}" in out
    assert "${EXTRA_HELM_ARGS}" in out


def test_nightly_ci_context_drops_clone_and_secrets(flow_control):
    out = flow_control.emit(
        ["env", "prerequisites"], variables=NIGHTLY_VARS, contexts=["ci"]
    )
    assert "git clone" not in out
    assert "llm-d-hf-token" not in out
    # Non-skipped prerequisites still present.
    assert "kubectl create namespace" in out


def test_nightly_wrapper_vars_match_this_contract(flow_control):
    # The wrapper's emit() --var set and NIGHTLY_VARS above must not drift
    # apart, or these contract tests keep passing against a stale contract.
    # Every name must also be a declared env.static hook.
    names = set(re.findall(r"--var ([A-Z_]+)=", NIGHTLY_SCRIPT.read_text()))
    assert names == set(NIGHTLY_VARS)
    declared = flow_control.data["env"]["static"]
    for name in names:
        assert name in declared, f"{name} is not declared in guide.yaml env.static"


@pytest.mark.parametrize(("accelerator", "provider"), NIGHTLY_WORKFLOWS)
def test_nightly_wrapper_selects_workflow_modelserver_overlay(accelerator, provider):
    script = NIGHTLY_SCRIPT.read_text()
    workflow = NIGHTLY_WORKFLOWS[(accelerator, provider)].read_text()

    assert ': "${ACCELERATOR_TYPE:?' in script
    assert ': "${INFRA_PROVIDER:?' in script
    assert "modelserver/${ACCELERATOR_TYPE}/vllm/${INFRA_PROVIDER}/" in script
    assert "model-cache/model-cache-pvc.yaml" not in script
    assert "maxConcurrency: 4" in script
    assert "replicas: 1" in script
    assert f"ACCELERATOR_TYPE={accelerator} INFRA_PROVIDER={provider}" in workflow
    assert "bash guides/flow-control/scripts/nightly-deploy-gke.sh" in workflow


def test_nightly_modelserver_mirror_matches_guide(flow_control):
    # deploy.modelserver is the one step the wrapper hand-mirrors instead of
    # emitting: its CI-only replica sed cannot interpose in the emitted
    # kustomize | sed | apply pipe. Pin the emitted pipeline here so a
    # guide.yaml change to it fails CI and prompts the wrapper update — see
    # guides/flow-control/scripts/nightly-deploy-gke.sh.
    out = flow_control.emit(
        ["deploy.modelserver"], variables=NIGHTLY_VARS, contexts=["ci"]
    )
    assert (
        "kubectl kustomize ${REPO_ROOT}/guides/optimized-baseline"
        "/modelserver/gpu/vllm/${INFRA_PROVIDER}/" in out
    )
    assert '| sed "s/optimized-baseline/${GUIDE_NAME}/g"' in out
    assert "| kubectl apply -n ${NAMESPACE} -f -" in out


# --------------------------------------------------------------------------
# guide monitoring cleanup
# --------------------------------------------------------------------------

MONITORING_CLEANUP_GUIDES = [
    "flow-control",
    "multimodal-serving",
    "omni-serving",
    "optimized-baseline",
    "p2p-kv-cache-sharing",
    "pd-disaggregation/coord",
    "pd-disaggregation/sidecar",
    "precise-prefix-cache-routing",
    "predicted-latency-routing",
    "tiered-prefix-cache",
]
MONITORING_COMPONENT_RE = re.compile(
    r"/guides/recipes/modelserver/components/"
    r"(monitoring|monitoring-pd|\$\{MONITORING_COMPONENT\})(?=[ /\n]|$)"
)


@pytest.mark.parametrize("name", MONITORING_CLEANUP_GUIDES)
@pytest.mark.parametrize("monitoring", [None, "false", "true"])
def test_monitoring_cleanup_matches_deployment(name, monitoring):
    g = guide.Guide.load(GUIDES_DIR / name)
    variables = {} if monitoring is None else {"MONITORING": monitoring}
    deploy = g.emit(["deploy.monitoring"], variables=variables)
    cleanup = g.emit(["cleanup"], variables=variables)

    assert bool(MONITORING_COMPONENT_RE.search(deploy)) == (monitoring == "true")
    assert bool(MONITORING_COMPONENT_RE.search(cleanup)) == (monitoring == "true")
    release = "RELEASE_NAME" if name.startswith("pd-disaggregation/") else "GUIDE_NAME"
    assert f"helm uninstall ${{{release}}} -n ${{NAMESPACE}}" in cleanup


@pytest.mark.parametrize("monitoring", [None, "false", "true"])
def test_tiered_lmcache_monitoring_cleanup_matches_deployment(monitoring):
    g = guide.Guide.load(GUIDES_DIR / "tiered-prefix-cache")
    variables = {
        "ACCELERATOR_TYPE": "xpu",
        "MODEL_SERVER": "vllm",
        "CONNECTOR": "lmcache-connector",
    }
    if monitoring is not None:
        variables["MONITORING"] = monitoring
    deploy = g.emit(["deploy.monitoring"], variables=variables)
    cleanup = g.emit(["cleanup"], variables=variables)

    path = "/modelserver/xpu/vllm/lmcache-connector/monitoring"
    assert (path in deploy) == (monitoring == "true")
    assert (path in cleanup) == (monitoring == "true")
