# Mooncake Master Store

The [Tiered Prefix Cache guide](../../guides/tiered-prefix-cache/#mooncakestore)
uses Mooncake Master to track the location of cached KV blocks. Choose the
overlay for your model server.

| Model server | Base overlay | With monitoring | Master placement |
| --- | --- | --- | --- |
| vLLM | [base/](base/) | [monitoring/](monitoring/) | Shared by model servers across namespaces in the cluster. The overlay creates the `mooncake` namespace. |
| SGLang | [sglang/base/](sglang/base/) | [sglang/monitoring/](sglang/monitoring/) | One master per model server namespace. Pass the namespace with `kubectl -n`. |

Both engines use the [common Deployment, Service, and snapshot PVC](common/).
Each base overlay supplies its own image and ConfigMap. The
[vLLM configuration](base/configmap.yaml) includes the SSD offload settings
used by the Mooncake Client. The [SGLang configuration](sglang/base/configmap.yaml)
uses DRAM storage.

The monitoring overlays add a [ServiceMonitor](common/monitoring/) for the
master's metrics on port 9003. They require the ServiceMonitor CRD.

## SGLang image compatibility

Match the master image tag to the Mooncake client bundled with SGLang.
When changing the [SGLang release image](../../guides/recipes/modelserver/components/images/gpu-sglang/release/kustomization.yaml),
check `MOONCAKE_VERSION` in the Dockerfile for that release. Set `newTag` in
the [SGLang master overlay](sglang/base/kustomization.yaml) to the same version,
including the `.postN` suffix.

| SGLang release | Mooncake client | Master image |
| --- | --- | --- |
| [v0.5.23](https://github.com/sgl-project/sglang/blob/v0.5.23/docker/Dockerfile#L22) | `0.3.13.post1` | `kvcacheai/mooncake:0.3.13.post1` |

## Snapshot storage

The master writes snapshots to `/data/snapshots` on a 10 GiB ReadWriteOnce PVC.
If only some nodes run the storage driver, use a node selector in your overlay
to schedule the master on a node that can mount the volume.

RPCs can succeed even when snapshots fail. If the logs show `Permission denied`,
check that the master's runtime UID can write to the snapshot directory.
To check the snapshot counters, set `NAMESPACE` to the master's namespace and run

```bash
kubectl logs -n "${NAMESPACE}" deploy/mooncake-master-store | grep -o 'Snapshots: [^}]*' | tail -1
```

The `Success` counter should increase while `Fail` stays at zero.
