"""Tests for the llm-d.ai publishing additions to scripts/guide.py: the
``support:`` accelerator x model-server matrix (validation, repo cross-checks,
variant rendering, support table), ``set-branch`` and ``check-manifest``.

Run from the repo root:

    python -m pytest scripts/tests/ -v
"""

import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import guide  # noqa: E402


def _guide(**overrides):
    """A minimal valid guide with a support matrix."""
    data = {
        "name": "sup-guide",
        "env": {
            "static": {
                "NAMESPACE": "ns",
                "ACCELERATOR_TYPE": {"default": "gpu", "values": ["gpu", "tpu", "hpu"]},
                "MODEL_SERVER": {"default": "vllm", "values": ["vllm", "sglang"]},
                "MODEL": {"default": "m/one"},
            }
        },
        "support": {
            "engines": {"vllm": "vLLM", "sglang": "SGLang"},
            "accelerators": {
                "gpu": {"label": "NVIDIA GPU", "engines": {"vllm": "validated", "sglang": "community"}},
                "tpu": {"label": "TPU", "model": "m/two", "engines": {"vllm": "community"}},
                "hpu": {
                    "label": "Gaudi",
                    "engines": {"vllm": {"status": "unsupported", "issue": "https://x/1"}},
                },
            },
        },
        "deploy": {
            "modelserver": [
                {"run": "echo common"},
                {"when": {"ACCELERATOR_TYPE": ["gpu"]}, "run": "echo gpu"},
                {"when": {"ACCELERATOR_TYPE": ["tpu"]}, "run": "echo tpu"},
                {"run": "echo after"},
            ]
        },
    }
    data.update(overrides)
    return data


def _errors(findings):
    return [str(f) for f in findings]


# --------------------------------------------------------------------------
# support: schema
# --------------------------------------------------------------------------


def test_valid_support_matrix_passes():
    assert guide.check_yaml(_guide()).ok()


def test_unsupported_needs_issue():
    g = _guide()
    g["support"]["accelerators"]["hpu"]["engines"]["vllm"] = {"status": "unsupported"}
    assert any("tracking `issue:`" in e for e in _errors(guide.check_yaml(g)))


def test_unknown_status_and_engine_rejected():
    g = _guide()
    g["support"]["accelerators"]["gpu"]["engines"] = {"vllm": "maybe", "trtllm": "validated"}
    errs = _errors(guide.check_yaml(g))
    assert any("status must be one of" in e for e in errs)
    assert any("engines.trtllm" in e for e in errs)


def test_accelerator_vocabulary_must_match_values():
    g = _guide()
    del g["support"]["accelerators"]["tpu"]
    g["support"]["accelerators"]["npu"] = {"label": "NPU", "engines": {"vllm": "community"}}
    errs = _errors(guide.check_yaml(g))
    assert any("missing entry for ACCELERATOR_TYPE value 'tpu'" in e for e in errs)
    assert any("support.accelerators.npu: not in" in e for e in errs)


def test_default_pair_must_be_supported():
    g = _guide()
    g["env"]["static"]["MODEL_SERVER"]["default"] = "sglang"
    g["env"]["static"]["ACCELERATOR_TYPE"]["default"] = "tpu"
    assert any("default pairing tpu/sglang" in e for e in _errors(guide.check_yaml(g)))


def test_when_targeting_unsupported_accelerator_rejected():
    g = _guide()
    g["deploy"]["modelserver"].append({"when": {"ACCELERATOR_TYPE": ["hpu"]}, "run": "echo hpu"})
    assert any("no supported engine: hpu" in e for e in _errors(guide.check_yaml(g)))


def test_when_targeting_unsupported_pair_rejected():
    g = _guide()
    g["deploy"]["modelserver"].append(
        {"when": {"ACCELERATOR_TYPE": ["tpu"], "MODEL_SERVER": ["sglang"]}, "run": "echo x"}
    )
    assert any("unsupported pairing(s) tpu/sglang" in e for e in _errors(guide.check_yaml(g)))


# --------------------------------------------------------------------------
# support: repo cross-checks
# --------------------------------------------------------------------------


def _repo(tmp_path, overlays, workflows=()):
    (tmp_path / ".git").mkdir()
    gdir = tmp_path / "guides" / "sup-guide"
    for o in overlays:
        (gdir / "modelserver" / o).mkdir(parents=True)
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    for name, accel in workflows:
        (wf / name).write_text(
            f"with:\n  accelerator_type: ${{{{ inputs.accelerator_type || '{accel}' }}}}\n"
        )
    return gdir


def test_repo_checks_pass_when_consistent(tmp_path):
    gdir = _repo(
        tmp_path,
        ["gpu/vllm", "gpu/sglang", "tpu/vllm"],
        [("nightly-e2e-sup-guide-gke-acc-gpu-vllm-x.yaml", "gpu")],
    )
    assert guide.check_support_repo(_guide(), gdir).ok()


def test_repo_checks_nonstandard_workflow_name(tmp_path):
    # Names outside nightly-e2e-<guide>-<prov>-acc-<acc>-<engine>-x.yaml count
    # through their accelerator_type / backend_type input defaults.
    gdir = _repo(tmp_path, ["gpu/vllm", "gpu/sglang", "tpu/vllm"])
    wf = tmp_path / ".github" / "workflows"

    def write(name, accel, engine):
        (wf / name).write_text(
            f"with:\n  accelerator_type: ${{{{ inputs.accelerator_type || '{accel}' }}}}\n"
            f"  backend_type: ${{{{ inputs.backend_type || '{engine}' }}}}\n"
        )

    write("nightly-e2e-sup-guide-gke-cpu-gpu-vllm-native.yaml", "gpu", "vllm")
    write("nightly-e2e-other-guide-gke-cpu-tpu-vllm-native.yaml", "tpu", "vllm")
    assert guide.check_support_repo(_guide(), gdir).ok()

    write("nightly-e2e-sup-guide-gke-cpu-tpu-vllm-native.yaml", "tpu", "vllm")
    errs = _errors(guide.check_support_repo(_guide(), gdir))
    assert any("runs tpu/vllm nightly" in e for e in errs)


def test_tiered_prefix_cache_matrix_matches_repo():
    g = guide.Guide.load(REPO_ROOT / "guides" / "tiered-prefix-cache")
    assert g.check().ok(), _errors(g.check())


def test_repo_checks_missing_overlay_and_stray_overlay(tmp_path):
    gdir = _repo(
        tmp_path,
        ["gpu/vllm", "tpu/vllm", "tpu/sglang"],
        [("nightly-e2e-sup-guide-gke-acc-gpu-vllm-x.yaml", "gpu")],
    )
    errs = _errors(guide.check_support_repo(_guide(), gdir))
    assert any("no overlay at modelserver/gpu/sglang/" in e for e in errs)
    assert any("overlay modelserver/tpu/sglang/ exists" in e for e in errs)


def test_repo_checks_nightly_must_match_validated(tmp_path):
    gdir = _repo(
        tmp_path,
        ["gpu/vllm", "gpu/sglang", "tpu/vllm"],
        [
            ("nightly-e2e-sup-guide-gke-acc-tpu-vllm-x.yaml", "tpu"),
            ("nightly-e2e-sup-guide-gke-acc-gpu-trtllm-x.yaml", "gpu"),
        ],
    )
    errs = _errors(guide.check_support_repo(_guide(), gdir))
    assert any("runs tpu/vllm nightly but support marks it community" in e for e in errs)
    assert any("gpu.engines.vllm: marked validated but no nightly" in e for e in errs)
    assert any("targets engine 'trtllm' which is not in" in e for e in errs)


def test_repo_checks_hyphenated_provider(tmp_path):
    gdir = _repo(
        tmp_path,
        ["gpu/vllm", "gpu/sglang", "tpu/vllm"],
        [("nightly-e2e-sup-guide-amd-ci-acc-gpu-vllm-x.yaml", "gpu")],
    )
    assert guide.check_support_repo(_guide(), gdir).ok()


def test_optimized_baseline_matrix_matches_repo():
    g = guide.Guide.load(REPO_ROOT / "guides" / "optimized-baseline")
    assert g.check().ok(), _errors(g.check())


def test_precise_prefix_cache_routing_matrix_matches_repo():
    g = guide.Guide.load(REPO_ROOT / "guides" / "precise-prefix-cache-routing")
    assert g.check().ok(), _errors(g.check())


def test_pd_disaggregation_matrix_matches_repo():
    g = guide.Guide.load(REPO_ROOT / "guides" / "pd-disaggregation")
    assert g.check().ok(), _errors(g.check())


# --------------------------------------------------------------------------
# support: providers (INFRA_PROVIDER per accelerator)
# --------------------------------------------------------------------------


def _provider_guide(gpu_providers, tpu_providers=None):
    g = _guide()
    g["env"]["static"]["INFRA_PROVIDER"] = {
        "default": "base", "values": ["base", "gke", "gke/a4x", "cks-mooncake"],
    }
    g["support"]["accelerators"]["gpu"]["providers"] = gpu_providers
    if tpu_providers is not None:
        g["support"]["accelerators"]["tpu"]["providers"] = tpu_providers
    return g


def test_providers_valid_strings_and_maps():
    g = _provider_guide(
        ["base", {"name": "gke/a4x", "label": "GKE A4X (GB200)"},
         {"name": "cks-mooncake", "label": "CKS + Mooncake", "engines": ["vllm"]}],
        ["gke"],
    )
    assert guide.check_yaml(g).ok(), _errors(guide.check_yaml(g))
    assert guide.support_providers(g, "gpu") == [
        {"name": "base", "label": "base", "engines": ["vllm", "sglang"]},
        {"name": "gke/a4x", "label": "GKE A4X (GB200)", "engines": ["vllm", "sglang"]},
        {"name": "cks-mooncake", "label": "CKS + Mooncake", "engines": ["vllm"]},
    ]
    # engines default to those supported on the accelerator (tpu: vllm only).
    assert guide.support_providers(g, "tpu")[0]["engines"] == ["vllm"]
    assert guide.support_providers(g, "hpu") == []


def test_providers_engines_must_be_supported_on_accelerator():
    g = _provider_guide(["base"], [{"name": "gke", "engines": ["sglang"]}])
    errs = _errors(guide.check_yaml(g))
    assert any("tpu.providers[0].engines: 'sglang' is not an engine supported on tpu" in e for e in errs)
    g = _provider_guide([{"name": "base", "engines": ["trtllm"]}])
    assert any("'trtllm' is not an engine supported on gpu" in e for e in _errors(guide.check_yaml(g)))
    g = _provider_guide([{"name": "base", "engines": []}])
    assert any("must be a non-empty list" in e for e in _errors(guide.check_yaml(g)))


def test_providers_schema_errors():
    g = _provider_guide(["base", {"name": "base", "label": "dup"}, "aws", {"label": "x"}, 3,
                         {"name": "gke", "flavor": "x"}])
    errs = _errors(guide.check_yaml(g))
    assert any("providers[1]: duplicate provider 'base'" in e for e in errs)
    assert any("providers[2]: 'aws' is not in env.static.INFRA_PROVIDER.values" in e for e in errs)
    assert any("providers[3].name: must be a non-empty string" in e for e in errs)
    assert any("providers[4]: must be a provider name" in e for e in errs)
    assert any("providers[5]: unknown key 'flavor'" in e for e in errs)
    g = _provider_guide([])
    assert any("gpu.providers: must be a non-empty list" in e for e in _errors(guide.check_yaml(g)))
    g = _provider_guide(["base"])
    del g["env"]["static"]["INFRA_PROVIDER"]
    assert any("requires env.static.INFRA_PROVIDER" in e for e in _errors(guide.check_yaml(g)))


def _kustomizations(gdir, paths):
    for p in paths:
        d = gdir / p
        d.mkdir(parents=True, exist_ok=True)
        (d / "kustomization.yaml").write_text("kind: Kustomization\n")


def test_provider_overlays_suffix_match(tmp_path):
    gdir = _repo(tmp_path, [], [("nightly-e2e-sup-guide-gke-acc-gpu-vllm-x.yaml", "gpu")])
    _kustomizations(gdir / "modelserver", [
        "gpu/vllm/base", "gpu/sglang/native/cpu/base",           # nested levels
        "gpu/vllm/gke/a4x", "gpu/sglang/gke/a4x",                # provider with '/'
        "gpu/vllm/cks-mooncake",                                 # vllm only
        "tpu/vllm/gke",
    ])
    g = _provider_guide(
        ["base", "gke/a4x", {"name": "cks-mooncake", "engines": ["vllm"]}], ["gke"]
    )
    assert guide.check_support_repo(g, gdir).ok(), _errors(guide.check_support_repo(g, gdir))


def test_provider_overlays_missing(tmp_path):
    gdir = _repo(tmp_path, [], [("nightly-e2e-sup-guide-gke-acc-gpu-vllm-x.yaml", "gpu")])
    _kustomizations(gdir / "modelserver", [
        "gpu/vllm/base", "gpu/sglang/base", "gpu/vllm/cks-mooncake",
        "gpu/vllm/a4x",                       # not a suffix match for gke/a4x
        "tpu/vllm/base",
    ])
    (gdir / "modelserver" / "tpu" / "vllm" / "gke").mkdir()  # no kustomization.yaml
    g = _provider_guide(["base", "gke/a4x", "cks-mooncake"], ["gke"])
    errs = _errors(guide.check_support_repo(g, gdir))
    assert any("gpu.providers: 'gke/a4x' allows vllm but no kustomization" in e for e in errs)
    assert any("gpu.providers: 'gke/a4x' allows sglang" in e for e in errs)
    # cks-mooncake defaults to every supported engine, so sglang needs one too.
    assert any("'cks-mooncake' allows sglang" in e for e in errs)
    assert any("tpu.providers: 'gke' allows vllm" in e for e in errs)
    assert len(errs) == 4, errs


def test_provider_overlays_under_topology_dirs(tmp_path):
    # multimodal-serving keeps its overlays in <topology>/modelserver/.
    gdir = _repo(tmp_path, [], [("nightly-e2e-sup-guide-gke-acc-gpu-vllm-x.yaml", "gpu")])
    _kustomizations(gdir, [
        "aggregation/modelserver/gpu/vllm/base", "aggregation/modelserver/gpu/sglang/base",
        "e-disaggregation/modelserver/gpu/vllm/e-pd/gke",
    ])
    g = _provider_guide(["base", {"name": "gke", "engines": ["vllm"]}])
    assert guide.check_support_repo(g, gdir).ok(), _errors(guide.check_support_repo(g, gdir))


@pytest.mark.parametrize("name", [
    "optimized-baseline", "precise-prefix-cache-routing", "predicted-latency-routing",
    "tiered-prefix-cache", "p2p-kv-cache-sharing", "multimodal-serving", "omni-serving",
    "wide-ep", "models/nemotron-3-ultra",
])
def test_published_guides_declare_providers(name):
    """Guides with an INFRA_PROVIDER list it per accelerator, and the env
    default is offered wherever the accelerator has a matching overlay."""
    g = guide.Guide.load(REPO_ROOT / "guides" / name)
    assert g.check().ok(), _errors(g.check())
    declared = guide._declared_values(g.data, guide.PROVIDER_VAR)
    listed = {
        a: [p["name"] for p in guide.support_providers(g.data, a)]
        for a in g.data["support"]["accelerators"]
    }
    assert any(listed.values()), listed
    for names in listed.values():
        assert set(names) <= set(declared)
    default = guide._declared_default(g.data, guide.PROVIDER_VAR)
    acc_default = guide._declared_default(g.data, guide.ACCEL_VAR)
    assert default in listed[acc_default], (acc_default, listed[acc_default])


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------


def test_variant_group_rendering():
    out = guide.render_steps(_guide()["deploy"]["modelserver"], _guide())
    assert "<!-- variants:start -->" in out and "<!-- variants:end -->" in out
    assert '<details open data-when="ACCELERATOR_TYPE=gpu">' in out
    assert '<details data-when="ACCELERATOR_TYPE=tpu">' in out
    assert "<summary><b>TPU</b></summary>" in out
    # Only the non-default variant is hidden from the README-scraping runner.
    gpu_part, tpu_part = out.split('data-when="ACCELERATOR_TYPE=tpu"')
    assert guide.CICD_SKIP_START not in gpu_part
    assert guide.CICD_SKIP_START in tpu_part
    # A blank line ends the HTML block so the trailing fence still renders.
    assert "<!-- variants:end -->\n\n```bash\necho after\n```" in out
    assert "# only when" not in out


def test_single_variant_step_renders_bare_fence():
    g = _guide()
    steps = [s for s in g["deploy"]["modelserver"] if "when" in s]
    default = next(s for s in steps if guide._when_matches_defaults(s["when"], g))
    other = next(s for s in steps if not guide._when_matches_defaults(s["when"], g))
    out = guide.render_steps(default, g)
    assert "variants:start" not in out and "<details" not in out
    assert "# only when" not in out and guide.CICD_SKIP_START not in out
    out = guide.render_steps(other, g)
    assert "variants:start" not in out and "<details" not in out
    assert out.startswith(guide.CICD_SKIP_START)


def test_guides_without_support_render_unchanged():
    g = _guide()
    del g["support"]
    out = guide.render_steps(g["deploy"]["modelserver"], g)
    assert "variants:start" not in out
    assert "# only when ACCELERATOR_TYPE=gpu:" in out


def test_support_table():
    out = guide.render_support_table(_guide())
    lines = out.splitlines()
    assert lines[0] == "| Accelerator | `ACCELERATOR_TYPE` | Served model | vLLM | SGLang |"
    assert "| NVIDIA GPU | `gpu` | — | ✅ validated | 🟡 community |" in lines
    assert "| TPU | `tpu` | `m/two` | 🟡 community | — |" in lines
    assert "| Gaudi | `hpu` | — | ❌ [not supported](https://x/1) | — |" in lines


def test_support_table_notes_column():
    g = _guide()
    g["support"]["accelerators"]["tpu"]["notes"] = "GKE TPU, see [below](#tpu)"
    lines = guide.render_support_table(g).splitlines()
    assert lines[0].endswith("| SGLang | Notes |")
    assert "| TPU | `tpu` | `m/two` | 🟡 community | — | GKE TPU, see [below](#tpu) |" in lines
    assert "| NVIDIA GPU | `gpu` | — | ✅ validated | 🟡 community |  |" in lines
    assert guide.check_yaml(g).ok()


def test_support_notes_must_be_one_line_without_pipes():
    g = _guide()
    g["support"]["accelerators"]["tpu"]["notes"] = "a | b"
    assert any(".notes: must be a single line" in e for e in _errors(guide.check_yaml(g)))

def test_support_marker_renders_into_readme():
    md = "# T\n\n<!-- guide:support start -->\n<!-- guide:support end -->\n"
    g = guide.Guide.from_text(yaml.safe_dump(_guide(), sort_keys=False), md)
    assert g.check().ok(), _errors(g.check())
    assert "| NVIDIA GPU |" in g.render()


def test_empty_bash_fence_between_markers_is_filled():
    # The form guides/templates/README.md tells authors to write: an empty
    # fence that the renderer fills.
    md = (
        "# T\n\n<!-- guide:deploy.modelserver start -->\n```bash\n```\n"
        "<!-- guide:deploy.modelserver end -->\n"
    )
    g = guide.Guide.from_text(yaml.safe_dump(_guide(), sort_keys=False), md)
    assert g.check().ok(), _errors(g.check())
    rendered = g.render()
    assert "```bash\n```" not in rendered
    assert "echo common" in rendered


def test_empty_bash_fence_followed_by_skip_wrapped_fence():
    # The optional fence body must be lazy: with an empty fence followed by a
    # second, CI-skip-wrapped fence, a greedy match runs from the first fence
    # into the second and leaves "bash\n..." behind as an invalid body.
    body = (
        "```bash\n```\n"
        "<!-- llm-d-cicd:skip start -->\n```bash\necho skipped\n```\n"
        "<!-- llm-d-cicd:skip end -->\n"
    )
    assert guide._is_valid_body(body)


# --------------------------------------------------------------------------
# set-branch
# --------------------------------------------------------------------------


def test_set_branch_text():
    text = (
        "env:\n  static:\n    BRANCH: main\n    BENCHMARK_REF: main\n"
        "prerequisites:\n  clone:\n    - run: |\n        export BRANCH=main\n"
    )
    out = guide.set_branch_text(text, "release-0.8")
    assert "    BRANCH: release-0.8\n" in out
    assert "export BRANCH=release-0.8" in out
    assert "BENCHMARK_REF: main" in out


def test_set_branch_rejects_bad_ref():
    with pytest.raises(guide.GuideError):
        guide.set_branch_text("BRANCH: main", "main; rm -rf /")


def test_set_branch_cli_rerenders(tmp_path):
    gdir = tmp_path / "g"
    gdir.mkdir()
    (gdir / "guide.yaml").write_text(
        "name: g\nenv:\n  static:\n    BRANCH: main\ndeploy:\n  - run: echo ${BRANCH}\n"
    )
    (gdir / "README.md").write_text("<!-- guide:env.static start -->\n<!-- guide:env.static end -->\n")
    assert guide.main(["set-branch", "release-1.0", str(gdir)]) == 0
    assert "export BRANCH=release-1.0" in (gdir / "README.md").read_text()


def _clone_runs(node):
    """Every ``run:`` under ``prerequisites.clone`` that checks a branch out."""
    if node is None:
        return []
    return [s["run"] for s in guide._flatten_steps(node) if "git checkout" in str(s.get("run", ""))]


@pytest.mark.parametrize(
    "path",
    sorted(p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "guides").rglob("guide.yaml")),
)
def test_set_branch_pins_every_clone_checkout(path):
    # A clone that reads BRANCH before the env.static exports run (the README
    # clones first, then sets the env) must define it inline, or a release cut
    # still checks out the fallback branch.
    pinned = yaml.safe_load(guide.set_branch_text((REPO_ROOT / path).read_text(), "release-9.9"))
    for run in _clone_runs((pinned.get("prerequisites") or {}).get("clone")):
        assert "${BRANCH:-" not in run, run
        if "${BRANCH}" in run:
            assert "export BRANCH=release-9.9" in run, run


def test_set_branch_preserves_trailing_comments():
    text = (
        "env:\n"
        "  static:\n"
        "    BRANCH: main  # pinned on release cut\n"
        "    OTHER: foo\n"
        "prerequisites:\n"
        "  clone:\n"
        "    - run: |\n"
        "        export BRANCH=main  # checkout branch\n"
    )
    out = guide.set_branch_text(text, "release-0.8")
    assert "    BRANCH: release-0.8  # pinned on release cut\n" in out
    assert "export BRANCH=release-0.8  # checkout branch" in out
    assert "OTHER: foo" in out


def test_set_branch_cli_recursive(tmp_path):
    g1 = tmp_path / "g1"
    g1.mkdir()
    (g1 / "guide.yaml").write_text(
        "name: g1\nenv:\n  static:\n    BRANCH: main\ndeploy:\n  - run: echo ${BRANCH}\n"
    )
    (g1 / "README.md").write_text("<!-- guide:env.static start -->\n<!-- guide:env.static end -->\n")

    nested = tmp_path / "sub" / "g2"
    nested.mkdir(parents=True)
    (nested / "guide.yaml").write_text(
        "name: g2\nenv:\n  static:\n    BRANCH: main # comment\ndeploy:\n  - run: echo ${BRANCH}\n"
    )
    (nested / "README.md").write_text("<!-- guide:env.static start -->\n<!-- guide:env.static end -->\n")

    assert guide.main(["set-branch", "--recursive", "release-1.0", str(tmp_path)]) == 0
    assert "export BRANCH=release-1.0" in (g1 / "README.md").read_text()
    assert "export BRANCH=release-1.0" in (nested / "README.md").read_text()
    assert "BRANCH: release-1.0 # comment" in (nested / "guide.yaml").read_text()


# --------------------------------------------------------------------------
# check-manifest
# --------------------------------------------------------------------------


def _manifest_repo(tmp_path):
    (tmp_path / ".git").mkdir()
    g = tmp_path / "guides" / "a"
    (g / "bench").mkdir(parents=True)
    (g / "guide.yaml").write_text("name: a\n")
    (g / "README.md").write_text("# A\n")
    (g / "bench" / "README.md").write_text("# B\n")
    return tmp_path


def _manifest(**entry):
    e = {"dir": "guides/a", "slug": "a", "title": "A", "position": 1,
         "pages": [{"from": "bench/README.md", "to": "bench", "title": "B"}]}
    e.update(entry)
    return {"version": 1, "sections": {"foundations": {"target": "well-lit-paths/foundations", "guides": [e]}}}


def test_manifest_ok(tmp_path):
    assert guide.check_manifest(_manifest(), _manifest_repo(tmp_path)).ok()


def test_manifest_errors(tmp_path):
    root = _manifest_repo(tmp_path)
    m = _manifest(dir="guides/missing", slug="Bad Slug", title="")
    m["sections"]["foundations"]["guides"][0]["pages"][0]["from"] = "nope.md"
    errs = _errors(guide.check_manifest(m, root))
    assert any("guides/missing/guide.yaml does not exist" in e for e in errs)
    assert any(".slug:" in e for e in errs)
    assert any(".title: required" in e for e in errs)
    assert any("nope.md does not exist" in e for e in errs)


def test_manifest_duplicate_slug(tmp_path):
    root = _manifest_repo(tmp_path)
    m = _manifest()
    entry = dict(m["sections"]["foundations"]["guides"][0], dir="guides/a")
    m["sections"]["foundations"]["guides"].append(entry)
    errs = _errors(guide.check_manifest(m, root))
    assert any("duplicate slug 'a'" in e for e in errs)
    assert any("already published" in e for e in errs)


def test_repo_manifest_is_valid():
    path = REPO_ROOT / guide.DEFAULT_MANIFEST
    data = yaml.safe_load(path.read_text())
    assert guide.check_manifest(data, REPO_ROOT).ok()


def test_p2p_kv_cache_sharing_matrix_matches_repo():
    g = guide.Guide.load(REPO_ROOT / "guides" / "p2p-kv-cache-sharing")
    assert g.check().ok(), _errors(g.check())


def test_predicted_latency_routing_matrix_matches_repo():
    g = guide.Guide.load(REPO_ROOT / "guides" / "predicted-latency-routing")
    assert g.check().ok(), _errors(g.check())


def test_multimodal_serving_matrix_matches_repo():
    g = guide.Guide.load(REPO_ROOT / "guides" / "multimodal-serving")
    assert g.check().ok(), _errors(g.check())
    # The guide has no top-level modelserver/, so check() cannot see the
    # overlays: assert every TOPOLOGY / accelerator / provider the README
    # documents resolves to an overlay (the paths deploy.topology exports).
    root = REPO_ROOT / "guides" / "multimodal-serving"
    agg = root / "aggregation" / "modelserver"
    edisagg = root / "e-disaggregation" / "modelserver"
    overlays = [agg / "gpu" / "vllm" / p for p in ("base", "gke")]
    overlays += [agg / "xpu" / "vllm" / "base", agg / "tpu" / "v7" / "vllm" / "gke"]
    overlays += [
        edisagg / "gpu" / "vllm" / t / p
        for t in ("e-pd", "e-p-d")
        for p in ("base", "gke", "coreweave")
    ]
    missing = [str(o) for o in overlays if not (o / "kustomization.yaml").is_file()]
    assert not missing, missing


def test_omni_serving_matrix_matches_repo():
    g = guide.Guide.load(REPO_ROOT / "guides" / "omni-serving")
    assert g.check().ok(), _errors(g.check())
    # Every TASK resolves to an overlay per engine that serves it and per
    # INFRA_PROVIDER (modelserver/<accelerator>/<engine>/<TASK>/<provider>/), and to the
    # router/<TASK>.values.yaml its deploy.router_values step exports.
    root = REPO_ROOT / "guides" / "omni-serving"
    tasks = {
        "gpu": {
            "vllmomni": ("omni", "text-to-image", "image-to-image", "text-to-speech"),
            "sglang": ("text-to-image", "image-to-image"),
        },
        "xpu": {
            "vllmomni": ("text-to-video",),
            "sglang": ("text-to-image", "image-to-image"),
        },
    }
    providers = {"gpu": ("base", "gke"), "xpu": ("base",)}
    overlays = [
        root / "modelserver" / accelerator / engine / task / provider
        for accelerator, engines in tasks.items()
        for engine, engine_tasks in engines.items()
        for task in engine_tasks
        for provider in providers[accelerator]
    ]
    missing = [str(o) for o in overlays if not (o / "kustomization.yaml").is_file()]
    task_values = ("omni", "text-to-image", "image-to-image", "text-to-speech", "text-to-video")
    missing += [
        str(root / "router" / f"{task}.values.yaml")
        for task in task_values
        if not (root / "router" / f"{task}.values.yaml").is_file()
    ]
    assert not missing, missing
    assert g.data["env"]["static"]["TASK"]["values"] == list(task_values)


def test_wide_ep_matrix_matches_repo():
    g = guide.Guide.load(REPO_ROOT / "guides" / "wide-ep")
    assert g.check().ok(), _errors(g.check())
    # Every INFRA_PROVIDER the support table documents per accelerator resolves
    # to an overlay, and every accelerator has the router/<ACCELERATOR>.values.yaml
    # that deploy.router_values layers on router/wide-ep.values.yaml.
    root = REPO_ROOT / "guides" / "wide-ep"
    providers = {"gpu": ("base", "gke", "coreweave"), "amd": ("base", "amd-ci"), "xpu": ("base",)}
    overlays = [root / "modelserver" / a / "vllm" / p for a, ps in providers.items() for p in ps]
    missing = [str(o) for o in overlays if not (o / "kustomization.yaml").is_file()]
    missing += [str(root / "router" / f"{a}.values.yaml") for a in providers if not (root / "router" / f"{a}.values.yaml").is_file()]
    assert not missing, missing


def test_env_comment_renders_inline():
    lines = guide._env_static_lines(
        {
            "MODEL": {"default": "m", "comment": "set me"},
            "ENGINE": {"default": "a", "values": ["a", "b"], "comment": "pick one"},
        }
    )
    assert lines[0][2] == "export MODEL=m # set me"
    assert lines[1][2] == "export ENGINE=a # options: a, b; pick one"


# --------------------------------------------------------------------------
# check-manifest: Operations sub-category sections
# --------------------------------------------------------------------------


def _ops_manifest(**entry):
    m = _manifest(**entry)
    m["sections"] = {"operations-scaling": {"target": "operations/scaling",
                                            "guides": m["sections"]["foundations"]["guides"]}}
    return m


def test_manifest_operations_subsection_readme_only(tmp_path):
    root = _manifest_repo(tmp_path)
    (root / "guides" / "a" / "guide.yaml").unlink()
    assert guide.check_manifest(_ops_manifest(), root).ok()
    # Foundations guides still need guide.yaml.
    errs = _errors(guide.check_manifest(_manifest(), root))
    assert any("guides/a/guide.yaml does not exist" in e for e in errs)


def test_manifest_section_names(tmp_path):
    root = _manifest_repo(tmp_path)
    m = _ops_manifest()
    m["sections"]["ops-misc"] = m["sections"].pop("operations-scaling")
    assert any("unknown section" in e for e in _errors(guide.check_manifest(m, root)))


def test_manifest_slug_unique_across_sections(tmp_path):
    root = _manifest_repo(tmp_path)
    (root / "guides" / "b").mkdir()
    (root / "guides" / "b" / "README.md").write_text("# B\n")
    m = _ops_manifest()
    m["sections"]["operations-traffic"] = {
        "target": "operations/traffic",
        "guides": [{"dir": "guides/b", "slug": "a", "title": "B", "position": 1}],
    }
    errs = _errors(guide.check_manifest(m, root))
    assert any("unique across sections" in e for e in errs)
