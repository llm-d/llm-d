# ModelPack CSI Volume

This component mounts an OCI model artifact at `/model` in the `modelserver` container of each `Deployment`. Its cluster prerequisite and limits are in [OCI Model Artifacts with llmman-csi](../../../../../docs/operations/startup/model-loading-and-startup.md#oci-model-artifacts-with-llmman-csi).

Include it from an overlay, replace `REPLACE_MODEL_REFERENCE` with the artifact's reference, and point the server at `/model`. This `kustomization.yaml`, in a directory next to the optimized-baseline [CPU vLLM base](../../../../optimized-baseline/modelserver/cpu/vllm/base/kustomization.yaml), serves Qwen3-0.6B:

```yaml
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - ../base

components:
  - ../../../../../recipes/modelserver/components/modelpack-csi

patches:
  - target:
      kind: Deployment
    patch: |-
      apiVersion: apps/v1
      kind: Deployment
      metadata:
        name: any
      spec:
        template:
          spec:
            volumes:
              - name: modelpack-model
                csi:
                  volumeAttributes:
                    model.csi.modelpack.org/reference: docker.io/ai/qwen3:0.6b-safetensors
  - target:
      kind: Deployment
    patch: |-
      - op: replace
        path: /spec/template/spec/containers/0/args/0
        value: /model
      - op: add
        path: /spec/template/spec/containers/0/args/-
        value: --served-model-name=Qwen/Qwen3-0.6B
```

The second patch assumes that the model is the first argument of the first container, as in the optimized-baseline vLLM overlays.
