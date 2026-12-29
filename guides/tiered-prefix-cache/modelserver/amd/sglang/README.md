# ROCm SGLang: HiCache and MoRI UMBP overlays

Two offload tiers for SGLang on AMD GPUs, two replicas of `deepseek-ai/DeepSeek-V4-Flash-0731` at TP=2, from the
[AMD SGLang image component](../../../../recipes/modelserver/components/images/amd-sglang/rocm724-mi35x/kustomization.yaml)
(SGLang v1.0.0, whose unified-cache external linker has the `mori` backend and a DeepSeek-V4 pool group; one image for the three
lanes keeps them comparable):

| Overlay | Offload tier | Host memory per pod |
| --- | --- | --- |
| `native/cpu` | SGLang HiCache host tier (`--enable-hierarchical-cache`, `--hicache-ratio=1.15` of the GPU KV pool per TP rank, write-through, `direct` I/O with the `page_first_direct` layout) | ~400 GB pinned by the engine (pod limit 700Gi: SGLang checks the cgroup headroom, which also holds the checkpoint page cache, before allocating each rank's pool) |
| `umbp/cpu` | [MoRI UMBP](https://rocm.github.io/mori/umbp-configuration) DRAM pool in a `umbp-pool` sidecar, linked through SGLang's unified-cache external linker (`mori` backend) | 400 GB in `/dev/shm`, owned by the sidecar |
| `umbp/nvme` | `umbp/cpu` with a backend policy: a DRAM tier offloaded to an NVMe tier on a node-local volume | 4 GB DRAM + 1 TB NVMe per pod |

## Why DeepSeek-V4-Flash

SGLang's UMBP direct linker accepts MLA/DSA-class KV pools (DeepSeek-V3.2/V4, GLM-5.x) and the hybrid linear-attention strategies, not
plain GQA ones: Qwen3-32B fails at startup with `The direct external linker supports only DSA among single KV pools, got MHATokenToKVPool`.
DeepSeek-V4-Flash (compressed sparse attention with a 128-token sliding window, MoE with FP4 experts, a 156 GB checkpoint) fits a TP=2
engine, and its KV is the same on every TP rank: the linker stores it once per pod (`UMBPDirectLinker ... rank_replicated=True`), so a
400 GB pool holds TP times the tokens of ~400 GB of HiCache host memory spread over TP ranks that each keep their own copy (2x at
TP=2, 4x at TP=4). The HiCache lane serves
the same model so that the two tiers compare on one workload. The engine flags and environment follow the SGLang DeepSeek-V4 cookbook's
MI355X recipe (`--attention-backend=dsv4`, FP8 KV, page size 256); the router still hashes 64-token blocks.

## How the UMBP pool is wired

- **One pool per pod, as a sidecar.** `umbp-pool` runs `umbp_standalone_server unix:///run/umbp/pool.sock` from the same image
  (MoRI ships in it; the launcher reads the binary path that `import mori.umbp` exports as `UMBP_STANDALONE_BIN`). The socket lives on
  an `emptyDir` mounted at `/run/umbp` in both containers; the engine finds it through `UMBP_STANDALONE_ADDRESS` and waits for it before
  starting. The pool runs without a UMBP master (single node, it evicts by itself).
- **Survives engine restarts.** The pool is a separate process, so its contents survive a restart of the engine container (crash,
  liveness failure, `kubectl exec ... kill 1`): after a restart the engine re-registers its buffers and a prefix it served before the
  restart comes back from the pool. With one pool per pod, send the follow-up to the same pod; the router does not keep a restarted
  pod's prefix entries. The reverse does not hold: a restart of `umbp-pool` empties the pool, and the engine, which registers its GPU
  buffers only at startup and has no reconnect path, stays Ready while every pool call fails as a miss. Restart the `modelserver`
  container after a `umbp-pool` restart.
- **No HiCache tier.** `--enable-unified-cache-external-linker --unified-cache-external-linker-backend=mori` connects the radix cache
  directly to the pool and is mutually exclusive with `--enable-hierarchical-cache`. Every computed page is copied to the pool when it
  enters the radix tree, so the pool holds a prefix after one request, not only after HBM eviction. Hits loaded from the pool are counted
  as `sglang:cached_tokens_total{cache_source="host"}`.
- **GPU visibility.** The pool imports the engine's KV buffers through HIP IPC and addresses them by the engine's device ordinal, so it
  must see the same GPUs in the same order. The device plugin cannot share one GPU allocation between two containers, so the sidecar runs
  `privileged: true` (it sees every GPU of the node) and narrows itself with `ROCR_VISIBLE_DEVICES` to the UUIDs the engine writes to
  `/run/umbp/gpus` from `rocminfo` at startup. If your cluster forbids privileged containers, run the pool inside the engine container
  instead (`UMBP_STANDALONE_AUTO_START=1` makes the linker start it as a child process; it then does not outlive the engine).
- **Memory.** The pool keeps its DRAM tier in POSIX shared memory, so the `dshm` volume is sized for it (450Gi for the 400 GB DRAM
  lane) and the sidecar, not the engine, carries the memory request. DeepSeek-V4-Flash takes ~3.4 KB per token in the pool, stored
  once per pod (a 16K-token prompt reads back as ~43 MB of KV pages plus ~11 MB of a second pool group), so 400 GB holds ~115M tokens.
  The nodes this was validated on have no hugepages (`UMBP_DRAM_USE_HUGEPAGES=0`); set it to `1` where 2 MiB pages are
  reserved.
- **No pool metrics.** In this MoRI release only a UMBP master serves Prometheus metrics; the standalone server pushes its counters to a
  master and has none to scrape without one. Watch the pool through the engine (`cache_source="host"` hits, `--enable-cache-report`'s
  `usage.prompt_tokens_details.cached_tokens`) and the pool log.
- **A failed pool load aborts the request.** When the linker cannot load a matched prefix, SGLang aborts the request (an empty
  completion with HTTP 200, `External linker load failed; aborting` in the engine log) and still counts its cached tokens; it does not
  fall back to recomputing.

## Model loading from a shared cache

Every lane passes `--weight-loader-prefetch-checkpoints`: the ranks read the safetensors shards sequentially into the node's page
cache before loading. Without it SGLang page-faults the memory-mapped shards, which on an NFS-backed model cache ran at a few tens of
MB/s per rank. On a first start against an **empty** shared cache, stage the model once (one `huggingface_hub.snapshot_download`
with `HF_HUB_DISABLE_XET=1`) rather than letting several ranks download concurrently. The engine container's memory limit (300Gi)
stays above the 156 GB checkpoint's page cache during the load.

## NVMe tier (`umbp/nvme`)

The standalone server serves one medium unless a backend policy names several (with `UMBP_SSD_ENABLED=1` alone it refuses to start), so
the sidecar writes `/run/umbp/policy.json` at startup and points `UMBP_BACKEND_POLICY` at it:

- a `dram` tier (`UMBP_DRAM_CAPACITY`, 4 GB) with `offload_trigger: watermark`: from 60% use, least recently used objects move to the
  `nvme` tier in the background, down to 40%;
- an `nvme` tier (`UMBP_SSD_CAPACITY`, 1 TB, segment files in `UMBP_SSD_DIR=/mnt/umbp-nvme/segments`, O_DIRECT) with
  `promote_trigger: on_read`: a read copies the object back to DRAM;
- `UMBP_DRAM_HIGH_WM`/`UMBP_DRAM_LOW_WM` at 0.99/0.97: without a master the pool's own LRU eviction drops objects outright, so it must
  start later than the policy's offload. Offload runs behind the writes: it keeps up with one engine's prefill, not with bursts written
  much faster than that.
- `staging_slots` 49152 (a 3 GiB staging arena): every NVMe transfer must fit it. Larger objects are dropped on offload and larger reads
  fail (and abort the request). A read batch is one request's pages of one pool group (~43 MB for a 16K-token DeepSeek-V4-Flash
  prompt, ~2.7 KB per token), so 3 GiB covers the model's 1M-token context.
- `UMBP_SSD_TIMING=1` logs one `[SsdPerf/tier] PUT|GET ... bytes=... GB_s=...` line per NVMe batch: the NVMe tier's traffic, since the
  pool has no metrics. The policy's NVMe tier always writes with `fdatasync` and checksums (`UMBP_SSD_DURABILITY` and
  `UMBP_SSD_VERIFY_CRC` do not apply to it).

The 4 GB DRAM tier (~1.2M tokens per pod) is small so that the verification's working set reaches NVMe; raise it to keep more of a
working set in DRAM. Each pod gets its own `ReadWriteOnce` volume (a generic ephemeral volume, created and deleted with the pod) on
the default StorageClass; the `amd-ci` leaf sets `local-path`, other clusters set `storageClassName` in `umbp/nvme/base` to a node-local
provisioner. The pool clears its directory at startup: without a UMBP master a new pool process cannot read the segment files of an
earlier one. The tier is not shared between pods or nodes, and on cloud VMs the drive is wiped on stop/start, which is fine for a cache. Size `UMBP_SSD_CAPACITY` for the
host's NVMe endurance.

## Verifying

The guide's verification steps:

- **Attach.** The engine prints `UMBPDirectLinker topology=StandaloneProcess+Distributed ...` once per rank; the pool prints
  `[StandaloneServer] running on unix:///run/umbp/pool.sock`, `[DRAMTier] host memory registered for GPU access: ... MiB (2/2 devices
  gatherable)` and one `registered GPU IPC client_id=... device=<ordinal>` line per KV buffer of each rank (103 per rank for DeepSeek-V4-Flash).
- **Pool hit.** A prompt, `/flush_cache` on every pod (it empties the HBM radix tree and leaves the pools alone), the same prompt again:
  its cached tokens come from the pool and the answer is non-empty.
- **NVMe (`umbp/nvme`).** On one pod: prompt S, forty distinct ~25K-token prompts that push S out of the DRAM tier, `/flush_cache`, S
  again: S comes back cached and the pool log shows `[SsdPerf/tier] GET` lines for it.
