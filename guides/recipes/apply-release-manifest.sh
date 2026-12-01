#!/usr/bin/env bash
# -*- indent-tabs-mode: nil; tab-width: 2; sh-indentation: 2; -*-
#
# Apply (or delete) a manifest shipped as a GitHub release asset.
#
# Usage:
#   apply-release-manifest.sh [--delete] <owner/repo> <version> <asset>
#
#     --delete     run `kubectl delete --ignore-not-found` instead of apply
#     <owner/repo> e.g. kubernetes-sigs/gateway-api-inference-extension
#     <version>    a release tag (v1.6.2) or "latest"
#     <asset>      release asset filename, e.g. v1-manifests.yaml
#
# Why not `kubectl apply -f https://github.com/<repo>/releases/latest/download/<asset>`?
# GitHub's release-asset redirector intermittently rejects those requests with
# the non-standard status 618 ("jwt:expired"), and kubectl aborts with
# "unable to read URL". See:
#   https://github.com/orgs/community/discussions/169008
#
# This script prefers an authenticated gh CLI, which resolves the release and
# streams the asset with fresh credentials, and falls back to curl (with
# retries) when gh is not installed or not authenticated, e.g. for local use.

set -euo pipefail

usage() {
  grep '^#' "$0" | sed -n '3,12p' | sed 's/^# \{0,1\}//'
  exit 1
}

ACTION="apply"
if [[ "${1:-}" == "--delete" ]]; then
  ACTION="delete"
  shift
fi

[[ $# -eq 3 ]] || usage

REPO=$1
VERSION=$2
ASSET=$3

KUBECTL_FLAGS=()
if [[ "$ACTION" == "delete" ]]; then
  KUBECTL_FLAGS=(--ignore-not-found)
fi

release_path() {
  local version=$1
  if [[ "$version" == "latest" ]]; then
    echo "releases/latest/download"
  else
    echo "releases/download/${version}"
  fi
}

if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  # Resolve "latest" to a concrete tag first: the redirect behind
  # releases/latest/download is where the 618 failures originate.
  if [[ "$VERSION" == "latest" ]]; then
    VERSION=$(gh api "repos/${REPO}/releases/latest" --jq .tag_name)
  fi
  gh release download "$VERSION" --repo "$REPO" --pattern "$ASSET" --output - \
    | kubectl "$ACTION" ${KUBECTL_FLAGS[@]+"${KUBECTL_FLAGS[@]}"} -f -
else
  echo "note: gh CLI not available/authenticated; falling back to curl for ${REPO}/${ASSET}" >&2
  # --retry alone only retries 5xx/408 responses; GitHub's non-standard 618
  # needs --retry-all-errors to be retried.
  curl -fsSL --retry 3 --retry-delay 5 --retry-all-errors \
    "https://github.com/${REPO}/$(release_path "$VERSION")/${ASSET}" \
    | kubectl "$ACTION" ${KUBECTL_FLAGS[@]+"${KUBECTL_FLAGS[@]}"} -f -
fi
