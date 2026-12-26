# Single-Pod quickstart

Use four H100 GPUs connected by NVLink on one node. The Pod requests 8 CPUs, 128 GiB of RAM
and 100 GiB of ephemeral storage. You can skip the SR-IOV and cross-node RDMA setup.

Before you [set up the guide](../README.md#prerequisites), run this in the same Bash session.

```bash
export LAYOUT=shared
```

Follow the [deployment](../README.md#deploy) and [verification](../README.md#verify) steps.
All ranks share one IP. Ports `8000` through `8003` correspond to `dp0` through `dp3`.

During the stall, all four workers keep their start times. After the worker on `dp3` dies,
look for ports `8000` through `8002` while the survivors serve requests.
IRO starts a new worker in the same Pod. Port `8003` returns when that rank rejoins.
Only the start time for `dp3` changes. The Pod UID and container restart count stay the same.

[Clean up the namespace](../README.md#cleanup) when you're done.
