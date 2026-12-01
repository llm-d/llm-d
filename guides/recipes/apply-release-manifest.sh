#!/usr/bin/env bash
# -*- indent-tabs-mode: nil; tab-width: 2; sh-indentation: 2; -*-
#
# Apply (or delete) a manifest shipped as a GitHub release asset.
#
# Usage:
#   apply-release-manifest.sh [flags] <owner/repo> <version> <asset>
#
#     --delete            run `kubectl delete --ignore-not-found` instead of apply
#     --kubeconfig PATH   passed through to kubectl (cluster selection)
#     --context NAME      passed through to kubectl (cluster selection)
#     <owner/repo>        e.g. kubernetes-sigs/gateway-api-inference-extension
#     <version>           a release tag (v1.6.2) or "latest"
#     <asset>             release asset filename, e.g. v1-manifests.yaml
#
# Why not `kubectl apply -f https://github.com/<repo>/releases/latest/download/<asset>`?
# GitHub's release-asset redirector intermittently rejects those requests with
# the non-standard status 618 ("jwt:expired"), and kubectl aborts with
# "unable to read URL". See:
#   https://github.com/orgs/community/discussions/169008
#
# This script prefers an authenticated gh CLI, which resolves the release and
# fetches the asset with fresh credentials, and falls back to curl (with
# retries) when gh is not installed or not authenticated, e.g. for local use.
#
# The asset is always downloaded to a temporary file first and only handed to
# kubectl once the download has fully succeeded: piping curl straight into
# `kubectl apply -f -` can concatenate a truncated response with a successful
# retry, applying a corrupt manifest.

set -euo pipefail

usage() {
  grep '^#' "$0" | sed -n '3,14p' | sed 's/^# \{0,1\}//'
  exit 1
}

ACTION="apply"
KUBECTL_TARGET=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --delete)
      ACTION="delete"
      shift
      ;;
    --kubeconfig)
      [[ $# -ge 2 ]] || usage
      KUBECTL_TARGET+=(--kubeconfig "$2")
      shift 2
      ;;
    --context)
      [[ $# -ge 2 ]] || usage
      KUBECTL_TARGET+=(--context "$2")
      shift 2
      ;;
    *)
      break
      ;;
  esac
done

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

MANIFEST=$(mktemp)
trap 'rm -f -- "$MANIFEST"' EXIT

if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  # Resolve "latest" to a concrete tag first: the redirect behind
  # releases/latest/download is where the 618 failures originate.
  if [[ "$VERSION" == "latest" ]]; then
    VERSION=$(gh api "repos/${REPO}/releases/latest" --jq .tag_name)
  fi
  gh release download "$VERSION" --repo "$REPO" --pattern "$ASSET" --output - > "$MANIFEST"
else
  echo "note: gh CLI not available/authenticated; falling back to curl for ${REPO}/${ASSET}" >&2
  # --retry alone only retries 5xx/408 responses; GitHub's non-standard 618
  # needs --retry-all-errors to be retried.
  curl -fsSL --retry 3 --retry-delay 5 --retry-all-errors -o "$MANIFEST" \
    "https://github.com/${REPO}/$(release_path "$VERSION")/${ASSET}"
fi

kubectl "$ACTION" ${KUBECTL_TARGET[@]+"${KUBECTL_TARGET[@]}"} \
  ${KUBECTL_FLAGS[@]+"${KUBECTL_FLAGS[@]}"} -f "$MANIFEST"
