"""Regression tests for the p2p-kv-cache-sharing EPP container env."""

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
VALUES_FILES = sorted((REPO_ROOT / "guides/p2p-kv-cache-sharing/router").glob("*values*.yaml"))


def test_values_files_are_found() -> None:
    assert VALUES_FILES, "no values files under guides/p2p-kv-cache-sharing/router/"


@pytest.mark.parametrize("path", VALUES_FILES, ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_epp_container_does_not_require_hf_token_secret(path: Path) -> None:
    """The EPP never reads HF_TOKEN, so it must not depend on the llm-d-hf-token secret."""
    router = (yaml.safe_load(path.read_text()) or {}).get("router") or {}
    env = (router.get("epp") or {}).get("env") or []
    names = [e.get("name") for e in env]
    secrets = [((e.get("valueFrom") or {}).get("secretKeyRef") or {}).get("name") for e in env]

    hint = "EPP does not read HF_TOKEN; the model server and render/standalone pods read it"
    assert "HF_TOKEN" not in names, hint
    assert "llm-d-hf-token" not in secrets, hint
