# Remote Direct Memory Access (RDMA) and Networking Configuration

## Why Networking Matters

In prefill/decode disaggregation, the Key-Value (KV) Cache must transfer from prefill to decode workers before the first token can be generated. This transfer time lands directly on Time to First Token (TTFT) — and the cost grows with context length and model size.

For Wide Expert Parallelism, all-to-all GPU communication across nodes is on the critical path for every token generated.

Networking is a first-order concern for distributed inference latency.

## The Networking Stack

llm-d uses a layered networking stack for KV Cache transfers and inter-node communication:

![Networking Stack](networking-stack.svg)

### NIXL

[NIXL](https://github.com/ai-dynamo/nixl) (NVIDIA Inference Xfer Library) is the transfer library used by vLLM to move KV Cache between GPUs. It abstracts the underlying transport behind a unified API, so vLLM can initiate transfers without knowledge of the network fabric.

NIXL operates in a **pull-based model**: the decode pod fetches KV Cache blocks directly from the prefill pod's GPU memory using one-sided RDMA reads (direct memory access without involving the remote CPU), without requiring active participation from the prefill pod. This reduces synchronization overhead.

Key capabilities:

- Works across InfiniBand, RDMA over Converged Ethernet (RoCE), Elastic Fabric Adapter (EFA), and TCP
- Supports GPU memory (VRAM), CPU Dynamic RAM (DRAM), and storage backends
- Plugin architecture for adding new transport backends
- Supports Tensor Parallel (TP) heterogeneity (prefill and decode can use different tensor-parallel sizes)

### UCX

[UCX](https://github.com/openucx/ucx) (Unified Communication X) is the default transport backend for NIXL. It is a mature, open-source communication framework with broad adoption across High-Performance Computing (HPC) clusters. UCX abstracts RDMA transports (InfiniBand, RoCE), shared memory, and TCP behind a single API.

UCX is a good default: it is battle-tested, widely supported, and works across most hardware. However, it was designed for HPC workloads and carries complexity that can make it harder to tune for AI inference traffic patterns.

### UCCL

[UCCL](https://github.com/uccl-project/uccl) (Unified Cloud Communication Library) is a newer transport backend integrated into NIXL as of llm-d v0.5. It implements a CPU-managed software transport stack — managing transport logic on the CPU rather than relying solely on network interface card (NIC) hardware offload. This enables fine-grained flow splitting and adaptive congestion control.

UCCL currently supports:

- Native RDMA (InfiniBand/RoCE)
- GPUDirect TCP-X (Google Cloud)
- TCP
- EFA (AWS)

UCCL uses RDMA transport by default. To switch to other transport types set `UCCL_P2P_TRANSPORT=ib|efa|nccl|tcp|tcpx` at runtime.
UCCL automatically discovers network interface cards (NICs) based on PCIe proximity during memory registration, removing the need for manual NIC-to-GPU mapping in most cases. UCCL also supports intra-node transfers using IPC mechanisms.

### libfabric

On AWS, NIXL uses [libfabric](https://ofiwg.github.io/libfabric/) as the transport backend. EFA (Elastic Fabric Adapter) requires OpenFabrics Interfaces (OFI) — UCX does not support EFA natively. The libfabric plugin provides multi-rail RDMA (using multiple network paths simultaneously for higher bandwidth) with topology-aware GPU-to-EFA mapping via hwloc.

### Choosing a Transport Backend

| Environment | Backend | Rationale |
| --- | --- | --- |
| On-premise InfiniBand / RoCE | UCX | Mature, battle-tested on HPC fabrics with dedicated, uncongested paths |
| Cloud with RoCE (GKE, Azure, etc.) | UCCL | Software packet spraying avoids single-path congestion on shared fabric |
| GKE with GPUDirect TCP-X | UCCL | Native support for Google's GPU-initiated TCP transport |
| AWS with EFA | libfabric/UCCL | EFA requires OFI/libfabric; UCX doesn't support EFA |
| TCP-only (XPU, CPU) | UCX/UCCL | Simplest configuration for non-RDMA environments |

The core tradeoff:

- **UCX** offloads transport to NIC hardware — works best when the network fabric has dedicated, uncongested paths, typical in on-premise High-Performance Computing (HPC) clusters with InfiniBand.
- **UCCL** manages transport in software on the CPU — it splits traffic across up to 256 network paths with adaptive congestion control. This matters in cloud environments where network paths are shared and individual paths may be congested.
- **libfabric** is the default option for AWS EFA. UCCL also supports EFA by setting `UCCL_P2P_TRANSPORT=efa` during runtime. UCX does not support EFA.

NIXL selects the backend based on what is available and the memory types involved. You control which backends are loaded at agent creation time.

## Configuration

### vLLM KV Transfer

Enable NIXL-based KV Cache transfer via the `--kv-transfer-config` flag:

```bash
# Prefill pods
vllm serve <model> \
  --kv-transfer-config '{"kv_connector":"NixlConnector",
  "kv_role":"kv_producer",
  "kv_buffer_device":"cuda",
  "kv_connector_extra_config":{"backends":["UCX"]}}'
```

Set `kv_role` to `kv_producer` on prefill pods and `kv_consumer` on decode pods.

For XPU devices where KV transfer happens via CPU memory, add:

```bash
--kv-transfer-config '{"kv_connector":"NixlConnector","kv_role":"kv_producer","kv_buffer_device":"cpu"}'
```

#### Backend Selection

NIXL uses UCX backend by default. The GPU example above selects it explicitly
using `kv_connector_extra_config`.

To configure NIXL with UCCL backend:

```bash
vllm serve <model> \
  --kv-transfer-config '{"kv_connector":"NixlConnector",
  "kv_role":"kv_producer",
  "kv_connector_extra_config":
  {"backends":["UCCL"]}}'
```

### NIXL Side Channel

NIXL uses a side channel for metadata exchange between pods. Configure with:

| Variable | Description | Default |
| --- | --- | --- |
| `VLLM_NIXL_SIDE_CHANNEL_HOST` | Pod IP (use `status.podIP` fieldRef) | Required |
| `VLLM_NIXL_SIDE_CHANNEL_PORT` | Metadata exchange port | `5557` |

### UCX Transport Selection

UCX transport is configured via environment variables:

| Variable | Description | Example |
| --- | --- | --- |
| `UCX_TLS` | Transport layers (TLS) to use | `sm,cuda_ipc,cuda_copy,rc,tcp` |
| `UCX_SOCKADDR_TLS_PRIORITY` | Priority for socket-based transport layers | `tcp` |
| `UCX_PROTO_INFO` | Check transport selection | `y` |
| `UCX_NET_DEVICES` | Network devices to use for transport | e.g. `mlx5_0:1, mlx5_1:1` |

For RDMA-capable clusters, UCX will automatically use RDMA verbs when available. For TCP-only clusters (XPU), set `UCX_TLS=tcp`.

#### Verify the Selected UCX Transport

Enable UCX transport logging temporarily on both prefill and decode pods:

```yaml
- name: UCX_LOG_LEVEL
  value: info
- name: UCX_PROTO_INFO
  value: "y"
```

Send a representative P/D request and inspect the UCX protocol table for the
large GPU-memory operation. Confirm the selected data lane: `cuda_ipc/cuda`
identifies CUDA IPC, while a lane such as `rc_mlx5` identifies RDMA. Backend
initialization, an `intra-node` endpoint, or `cuda_ipc/cuda` appearing among
the available endpoint lanes does not prove that the KV Cache payload used
CUDA IPC.

In a standard Kubernetes deployment, separate prefill and decode pods receive
separate GPU allocations. Same-node placement therefore must not be assumed to
enable CUDA IPC; same-node and cross-node payloads can both select RDMA. CUDA
IPC requires both processes to have access to the participating peer GPUs, and
`hostIPC` alone does not provide that access. See NVIDIA Dynamo's
[Kubernetes disaggregated-communication guidance](https://docs.nvidia.com/dynamo/dev/knowledge-base/kubernetes/kubernetes-operator/disagg-communication)
for the cross-pod GPU-isolation constraints and recommended RDMA configuration.

The NIXL side channel uses the regular network for metadata exchange, so the
presence of TCP in a log is not by itself evidence that KV Cache payloads use
TCP. Disable `UCX_PROTO_INFO` after validation because its protocol tables are
verbose.

### RDMA Resources and Capabilities

RDMA requires device resources and elevated capabilities in the pod spec:

```yaml
resources:
  limits:
    rdma/roce_gdr: "2"
  requests:
    rdma/roce_gdr: "2"
```

```yaml
securityContext:
  capabilities:
    add:
      - IPC_LOCK
      - SYS_RAWIO
      - NET_ADMIN
      - NET_RAW
```

### NIC Selection

Use `NCCL_EXCLUDE_IB_HCA` to exclude specific Host Channel Adapters (HCAs) from NVIDIA Collective Communications Library (NCCL) traffic (e.g., management NICs):

```yaml
- name: NCCL_EXCLUDE_IB_HCA
  value: "mlx5_0,mlx5_2,mlx5_4,mlx5_8"
```

For Wide Expert Parallelism, map GPUs to specific HCAs for optimal topology:

```yaml
- name: DEEP_EP_DEVICE_TO_HCA_MAPPING
  value: "0:mlx5_0:1,1:mlx5_1:1,2:mlx5_2:1,3:mlx5_3:1,4:mlx5_4:1,5:mlx5_5:1,6:mlx5_6:1,7:mlx5_7:1"
```

### Platform-Specific Notes

#### GKE

- Use GKE multi-NIC annotations for RDMA interfaces:

  ```yaml
  annotations:
    networking.gke.io/default-interface: eth0
    networking.gke.io/interfaces: '[{"interfaceName":"eth0","network":"default"}, ...]'
  ```

- Source `set_nccl_env.sh` from `/usr/local/gib/scripts/` at container startup
- Set `NVSHMEM_DISABLE_GDRCOPY=1` (GKE recommendation)
- Use pod affinity on `cloud.google.com/gce-topology-block` for topology-aware placement
- GPU-initiated RDMA requires `privileged: true` in the security context

#### OpenShift / OCP

- Use Multus CNI for secondary RDMA networks:

  ```yaml
  annotations:
    k8s.v1.cni.cncf.io/networks: "multi-nic-compute"
  ```

- Request `rdma/roce_gdr` device resources as shown above

#### AWS (EFA) (deprecated - use upstream AWS images)

- NIXL uses the `libfabric` backend (not UCX) — see [Choosing a Transport Backend](#choosing-a-transport-backend)
- Requires libfabric v1.21.0+ (or latest AWS EFA installer)
- The libfabric plugin auto-discovers GPU-to-EFA topology via hwloc for optimal multi-rail placement
- UCCL backend also supports EFA, however, it requires compiling with the `USE_EFA` option — see [UCCL](#uccl)

#### Hygon HCU

Hygon BW1000 nodes reach the RoCE fabric through Mellanox HCAs. The [P/D disaggregation `hygon` overlay](../../../guides/pd-disaggregation/README.md#2-deploy-the-model-server) moves KV cache with the Mooncake Transfer Engine (SGLang `--disaggregation-transfer-backend mooncake`), which needs:

- An RDMA device plugin exposing `rdma/hca_shared_devices_a` (edit the resource name in the overlay patches if yours differs). It mounts the HCA devices into the pod. Each pod requests one.
- `IPC_LOCK`, `SYS_RESOURCE`, and `SYS_ADMIN` capabilities so Mooncake can pin memory.
- A pod address on every RoCE NIC, attached with Multus. Mooncake picks the RDMA path from the pod IP and fails with `Failed to modify QP to RTR` when the RoCE GID is not on that IP. Requesting the device resource alone is not enough.

Multus installs the CRD `network-attachment-definitions.k8s.cni.cncf.io` and the node agent. The eight rail objects `roce-rail-1` through `roce-rail-8` are cluster configuration: apply them in namespace `default`, with the whereabouts IPAM plugin installed to hand out addresses. The overlay's pod annotation `k8s.v1.cni.cncf.io/networks` attaches them as `rdma1` through `rdma8`.

Each rail is a macvlan on one host RoCE netdev. `master` is resolved on the node where the pod is scheduled, so every node that can run these pods needs that netdev name. The names and subnets below are from the two BW1000 nodes the overlay was validated on; replace them with your own:

| Name | HCA | `master` | Range |
| --- | --- | --- | --- |
| `roce-rail-1` | `mlx5_0` | `ens73f0np0` | `192.168.101.0/24` |
| `roce-rail-2` | `mlx5_1` | `ens73f1np1` | `192.168.102.0/24` |
| `roce-rail-3` | `mlx5_2` | `ens76f0np0` | `192.168.103.0/24` |
| `roce-rail-4` | `mlx5_3` | `ens76f1np1` | `192.168.104.0/24` |
| `roce-rail-5` | `mlx5_4` | `ens82f0np0` | `192.168.105.0/24` |
| `roce-rail-6` | `mlx5_5` | `ens82f1np1` | `192.168.106.0/24` |
| `roce-rail-7` | `mlx5_6` | `ens93f0np0` | `192.168.107.0/24` |
| `roce-rail-8` | `mlx5_7` | `ens93f1np1` | `192.168.108.0/24` |

`roce-rail-1` looks like this. Repeat the same object for `roce-rail-2` through `roce-rail-8`, changing the name, `roce.hca`, `master`, and `range` from the table. Map an HCA to its netdev with `ls /sys/class/infiniband/mlx5_0/device/net`.

```yaml
apiVersion: k8s.cni.cncf.io/v1
kind: NetworkAttachmentDefinition
metadata:
  name: roce-rail-1
  namespace: default
  annotations:
    roce.hca: mlx5_0
spec:
  config: |
    {
      "cniVersion": "0.3.1",
      "name": "roce-rail-1",
      "plugins": [
        {
          "type": "macvlan",
          "master": "ens73f0np0",
          "mode": "bridge",
          "ipam": {
            "type": "whereabouts",
            "range": "192.168.101.0/24",
            "range_start": "192.168.101.10",
            "range_end": "192.168.101.250"
          }
        },
        {
          "type": "tuning",
          "sysctl": {
            "net.ipv4.conf.all.arp_ignore": "1",
            "net.ipv4.conf.all.arp_announce": "2"
          }
        }
      ]
    }
```

Renaming the objects means editing `k8s.v1.cni.cncf.io/networks` in the overlay's prefill and decode patches so the names still match. If the HCAs are not named `mlx5_0` through `mlx5_7`, also change `NCCL_IB_HCA` there; the overlay passes it to `--disaggregation-ib-device`.

Check the CRD, the rails, and the addresses a running pod received:

```bash
kubectl get crd network-attachment-definitions.k8s.cni.cncf.io
kubectl get net-attach-def -n default
kubectl get net-attach-def -n default roce-rail-1 -o yaml
kubectl get pod -n ${NAMESPACE} -l llm-d.ai/guide=pd-disaggregation \
  -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{.metadata.annotations.k8s\.v1\.cni\.cncf\.io/network-status}{"\n\n"}{end}'
```

## Verifying Network Performance

After deploying model servers, verify two things:

### 1. GPU Topology

Confirm GPUs within each pod are optimally connected:

```bash
# NVIDIA
nvidia-smi topo -m          # Look for NV/PIX, not SYS or PHB
nvidia-smi nvlink --status  # Verify NVLink is active

# AMD
rocm-smi --showtopo         # Confirm Infinity Fabric connectivity
```

GPUs showing `SYS` or `PHB` topology are communicating over PCIe across Non-Uniform Memory Access (NUMA) nodes — this adds latency, especially for collective operations.

### 2. Inter-Pod Network

Verify RDMA connectivity and bandwidth between pods:

```bash
# Check RDMA devices are available
ibv_devinfo
```

Run NIXL benchmark between prefill and decode pods. nixlbench requires an etcd server for peer coordination when using network backends.

Start a standalone etcd (e.g., in one of the pods or as a separate pod):

```bash
etcd --listen-client-urls http://0.0.0.0:2379 \
     --advertise-client-urls http://$(hostname -i):2379 \
     --listen-peer-urls http://0.0.0.0:2380 \
     --initial-advertise-peer-urls http://$(hostname -i):2380 \
     --initial-cluster "default=http://$(hostname -i):2380" &
```

From the prefill/decode pods, run:

```bash
nixlbench --etcd_endpoints http://<ETCD_SERVER_IP>:2379 --backend <UCX/UCCL/LIBFABRIC> --op_type=READ --check-consistency --start_batch_size=100 --max_batch_size=100 --max-block-size=85899340
```

The above test runs nixl benchmarks with the specified backend for message sizes of 1GB - 8GB, and reports the throughput, latency, etc.

If throughput is significantly below the expected line rate for your fabric, check NIC affinity, Maximum Transmission Unit (MTU) settings, and whether traffic is falling back to TCP (by setting `UCX_PROTO_INFO=y` for UCX backend).

If vLLM is already running, GPU memory may be insufficient for in-pod benchmarks. Add a pre-start script that runs tests before vLLM launches and blocks until a condition is met (e.g., removal of a sentinel file).
In the future, this diagnostic will be automated as runtime scripts.

## Further Reading

- [NIXL repository](https://github.com/ai-dynamo/nixl)
- [UCCL repository](https://github.com/uccl-project/uccl)
- [P/D Disaggregation Well-Lit Path](../../../guides/pd-disaggregation/README.md) — deployment patterns using NIXL
- [Wide Expert-Parallelism Well-Lit Path](../../../guides/wide-ep/README.md) — multi-node deployment with DeepEP networking
- [Model Servers](../../architecture/model-servers/README.md) — vLLM/SGLang configuration including KV transfer flags
