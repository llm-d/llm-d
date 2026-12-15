#!/usr/bin/env bash
# Copyright 2026 The llm-d Authors.
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail
for tag in "${IRO_TAG:?}" "${VLLM_TAG:?}"; do
  [[ $tag =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$ ]] || exit 1
done
if [[ $IRO_TAG == v0.1.0 || $VLLM_TAG == v0.34.0 ]]; then
  echo "These images lack the integrated recovery path." >&2
  exit 1
fi
work=$(mktemp -d)
trap 'rm -f "$work/resources.yaml" "$work/kustomization.yaml"; rmdir "$work"' EXIT
kubectl kustomize "${1:?Supply the overlay directory}" > "$work/resources.yaml"
cat > "$work/kustomization.yaml" <<EOF
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - resources.yaml
images:
  - name: ghcr.io/llm-d-incubation/llm-d-resiliency-operator
    newTag: "$IRO_TAG"
  - name: docker.io/vllm/vllm-openai
    newTag: "$VLLM_TAG"
EOF
kubectl kustomize "$work"
