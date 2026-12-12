#!/usr/bin/env python3
"""Drive a fleet of split-harness Codex bug-fix tasks.

Runs in the cluster (manifests/fleet-driver.yaml) or on any machine with
kubectl and the kubectl-ate plugin. For each task i in 1..N it uses one Agent
Substrate actor `task-NNNN` (the Hands sandbox) and one Codex harness Job
`codex-NNNN` bound to it. At most --concurrency tasks run at once; as each Job
finishes, its actor is suspended (snapshotted, worker released) and the next
task starts, so the worker pool only needs to cover --concurrency.

A task passes when the harness's independent verification pass ran
`pytest -q` in the sandbox and that command's own exit code (from Codex's
`command_execution` event, first run only) was 0.

  fleet_driver.py create-actors --tasks 1000   # actor records only, no workers used
  fleet_driver.py run           --tasks 1000 --concurrency 200
  fleet_driver.py verify        --tasks 1000 --concurrency 200   # after every actor is suspended
  fleet_driver.py report        --tasks 1000 [--verify]
  fleet_driver.py cleanup       --tasks 1000

`run` and `verify` also print vLLM metric deltas over the run (requests and
prefix-cache hit rate per replica, mean TTFT and request latency, Host-DRAM KV
traffic) read through the Kubernetes API pod proxy.

Standard library only.
"""
import argparse
import concurrent.futures as cf
import json
import os
import shlex
import string
import subprocess
import sys
import time

BUGS = ["bug-01", "bug-02", "bug-03", "bug-04", "bug-05"]
PROMPT = (
    "The repository in the current directory has a failing pytest suite. "
    "Run the tests, find the bug in the source under src/, fix it without "
    "changing the tests, and re-run the tests until they all pass. "
    "There is no apply_patch tool: to edit a file, run apply_patch through the "
    "shell tool with a heredoc, for example "
    "apply_patch <<'EOF'\\n*** Begin Patch\\n*** Update File: src/x.py\\n@@\\n-old\\n+new\\n*** End Patch\\nEOF"
)
VERIFY_CMD = "pytest -q"
MARKER = "=== split-harness verify ==="
HERE = os.path.dirname(os.path.abspath(__file__))


def sh(args, check=True, stdin=None):
    r = subprocess.run(args, input=stdin, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(args)}: {r.stderr.strip()}")
    return r


def tid(i):
    return f"{i:04d}"


class Fleet:
    def __init__(self, a):
        self.a = a
        self.ate = ["kubectl", "ate"] + shlex.split(a.ate_args)
        with open(a.job_template) as f:
            self.tmpl = string.Template(f.read())

    # ---- Agent Substrate actors -------------------------------------------
    def create_actor(self, i):
        r = sh(self.ate + ["create", "actor", f"task-{tid(i)}", "-a", self.a.atespace,
                           "--template", self.a.template], check=False)
        if r.returncode != 0 and "already exists" not in (r.stderr + r.stdout).lower():
            raise RuntimeError(r.stderr.strip())

    def suspend_actor(self, i):
        sh(self.ate + ["suspend", "actor", f"task-{tid(i)}", "-a", self.a.atespace], check=False)

    def delete_actor(self, i):
        sh(self.ate + ["delete", "actor", f"task-{tid(i)}", "-a", self.a.atespace], check=False)

    def actor_states(self):
        out = sh(self.ate + ["get", "actors", "-a", self.a.atespace], check=False).stdout
        states = {}
        for line in out.splitlines()[1:]:
            f = line.split()
            if len(f) >= 4:
                states[f[1]] = f[3]
        return states

    # ---- harness Jobs -------------------------------------------------------
    def job_name(self, i, verify):
        return f"codex-{tid(i)}" + ("-verify" if verify else "")

    def apply_job(self, i, verify):
        body = self.tmpl.safe_substitute(
            NAMESPACE=self.a.namespace,
            ATESPACE=self.a.atespace,
            TASK_ID=tid(i) + ("-verify" if verify else ""),
            ACTOR=f"task-{tid(i)}",
            TASK_DIR=f"/workspace/{BUGS[(i - 1) % len(BUGS)]}",
            TASK_PROMPT="" if verify else PROMPT,
            VERIFY_CMD=VERIFY_CMD,
            HARNESS_IMAGE=self.a.harness_image,
        )
        # Retry transient API-server and admission-webhook errors.
        for attempt in range(6):
            r = sh(["kubectl", "apply", "-n", self.a.namespace, "-f", "-"], stdin=body, check=False)
            if r.returncode == 0:
                return
            time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"creating Job for task {tid(i)}: {r.stderr.strip()}")

    def finished_jobs(self):
        out = sh(["kubectl", "get", "jobs", "-n", self.a.namespace, "-l", "app=codex-harness",
                  "-o", "json"]).stdout
        done = {}
        for j in json.loads(out)["items"]:
            st = j.get("status", {})
            if st.get("succeeded") or st.get("failed"):
                done[j["metadata"]["name"]] = st
        return done

    def run_jobs(self, ids, verify):
        """Keep at most --concurrency Jobs running; suspend each actor when its Job ends."""
        queue = list(ids)
        active = {}
        finished = []
        t0 = time.time()
        last_print = 0
        with cf.ThreadPoolExecutor(32) as ex:
            while queue or active:
                while queue and len(active) < self.a.concurrency:
                    burst = []
                    while queue and len(active) + len(burst) < self.a.concurrency and len(burst) < 32:
                        burst.append(queue.pop(0))
                    list(ex.map(lambda i: self.apply_job(i, verify), burst))
                    for i in burst:
                        active[self.job_name(i, verify)] = i
                done = self.finished_jobs()
                for name in [n for n in active if n in done]:
                    i = active.pop(name)
                    finished.append(name)
                    if self.a.suspend_after:
                        ex.submit(self.suspend_actor, i)
                if time.time() - last_print > 30 or not (queue or active):
                    last_print = time.time()
                    print(f"  [{time.time() - t0:6.0f}s] finished {len(finished)}/{len(ids)}, "
                          f"running {len(active)}, queued {len(queue)}", flush=True)
                if time.time() - t0 > self.a.timeout:
                    print(f"timed out with {len(active)} running and {len(queue)} queued")
                    break
                if queue or active:
                    time.sleep(5)
        return time.time() - t0

    # ---- scoring --------------------------------------------------------------
    def score(self, job):
        logs = sh(["kubectl", "logs", "-n", self.a.namespace, f"job/{job}", "-c", "codex"],
                  check=False).stdout
        phase, usage, verified, commands = "task", [], None, 0
        for line in logs.splitlines():
            if line.strip() == MARKER:
                phase = "verify"
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            if e.get("type") == "turn.completed":
                usage.append(e.get("usage") or {})
            item = e.get("item") or {}
            if e.get("type") == "item.completed" and item.get("type") == "command_execution":
                if phase == "task":
                    commands += 1
                elif VERIFY_CMD in (item.get("command") or "") and verified is None:
                    # Score the first run only: the verification session gets
                    # no credit for edits it makes after seeing a failure.
                    verified = item.get("exit_code")
        return {"job": job, "passed": verified == 0, "verify_exit": verified,
                "task_commands": commands, "usage": usage}

    def job_durations(self, jobs):
        out = sh(["kubectl", "get", "jobs", "-n", self.a.namespace, "-l", "app=codex-harness",
                  "-o", "json"]).stdout
        want, durs = set(jobs), []
        from datetime import datetime
        for j in json.loads(out)["items"]:
            st = j.get("status", {})
            if j["metadata"]["name"] in want and st.get("startTime") and st.get("completionTime"):
                f = "%Y-%m-%dT%H:%M:%SZ"
                durs.append((datetime.strptime(st["completionTime"], f)
                             - datetime.strptime(st["startTime"], f)).total_seconds())
        return sorted(durs)

    def report(self, jobs, wall=None):
        with cf.ThreadPoolExecutor(16) as ex:
            results = list(ex.map(self.score, jobs))
        passed = sum(r["passed"] for r in results)
        inp = sum(u.get("input_tokens", 0) for r in results for u in r["usage"])
        cached = sum(u.get("cached_input_tokens", 0) for r in results for u in r["usage"])
        out = sum(u.get("output_tokens", 0) for r in results for u in r["usage"])
        durs = self.job_durations(jobs)
        print(f"tasks passed: {passed}/{len(results)}")
        if wall:
            print(f"wall clock: {wall:.0f}s  throughput: {60 * len(results) / wall:.1f} tasks/min "
                  f"at concurrency {self.a.concurrency}")
        if durs:
            p = lambda q: durs[min(len(durs) - 1, int(q * len(durs)))]
            print(f"task duration (Job start to completion): p50 {p(0.5):.0f}s  p95 {p(0.95):.0f}s")
        print(f"input tokens: {inp}  cached: {cached} ({100 * cached / max(inp, 1):.1f}%)  "
              f"output tokens: {out}")
        failed = [r for r in results if not r["passed"]]
        for r in failed[:20]:
            print(f"  FAILED {r['job']}: verify exit={r['verify_exit']} task commands={r['task_commands']}")
        if len(failed) > 20:
            print(f"  ... and {len(failed) - 20} more")
        return passed == len(results)

    # ---- vLLM metrics -----------------------------------------------------------
    METRICS = {
        "requests": "vllm:request_success_total",
        "prefix_hits": "vllm:prefix_cache_hits_total",
        "prefix_queries": "vllm:prefix_cache_queries_total",
        "ttft_sum": "vllm:time_to_first_token_seconds_sum",
        "ttft_count": "vllm:time_to_first_token_seconds_count",
        "e2e_sum": "vllm:e2e_request_latency_seconds_sum",
        "e2e_count": "vllm:e2e_request_latency_seconds_count",
        "offload_load_bytes": "vllm:kv_offload_load_bytes_total",
        "offload_store_bytes": "vllm:kv_offload_store_bytes_total",
    }

    def vllm_metrics(self):
        pods = sh(["kubectl", "get", "pods", "-n", self.a.namespace, "-l", self.a.modelserver_selector,
                   "-o", "jsonpath={.items[*].metadata.name}"], check=False).stdout.split()
        snap = {}
        for pod in pods:
            raw = sh(["kubectl", "get", "--raw",
                      f"/api/v1/namespaces/{self.a.namespace}/pods/{pod}:8000/proxy/metrics"],
                     check=False).stdout
            vals = dict.fromkeys(self.METRICS, 0.0)
            for line in raw.splitlines():
                if line.startswith("#"):
                    continue
                name = line.split("{")[0].split(" ")[0]
                for k, m in self.METRICS.items():
                    if name == m:
                        try:
                            vals[k] += float(line.rsplit(" ", 1)[1])
                        except (ValueError, IndexError):
                            pass
            snap[pod] = vals
        return snap

    @staticmethod
    def print_metric_delta(before, after):
        tot = dict.fromkeys(Fleet.METRICS, 0.0)
        print("vLLM over the run:")
        for pod, a in sorted(after.items()):
            b = before.get(pod, dict.fromkeys(Fleet.METRICS, 0.0))
            d = {k: a[k] - b[k] for k in a}
            for k in tot:
                tot[k] += d[k]
            print(f"  {pod}: requests {d['requests']:.0f}, prefix-cache hit "
                  f"{100 * d['prefix_hits'] / max(d['prefix_queries'], 1):.1f}%")
        print(f"  total: requests {tot['requests']:.0f}, prefix-cache hit "
              f"{100 * tot['prefix_hits'] / max(tot['prefix_queries'], 1):.1f}%, "
              f"mean TTFT {1000 * tot['ttft_sum'] / max(tot['ttft_count'], 1):.0f} ms, "
              f"mean request latency {tot['e2e_sum'] / max(tot['e2e_count'], 1):.1f} s, "
              f"Host-DRAM KV loaded {tot['offload_load_bytes'] / 1e9:.0f} GB / stored "
              f"{tot['offload_store_bytes'] / 1e9:.0f} GB")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["create-actors", "run", "verify", "report", "cleanup"])
    p.add_argument("--tasks", type=int, default=1000)
    p.add_argument("--first", type=int, default=1, help="first task index (to run a slice)")
    p.add_argument("--concurrency", type=int, default=200)
    p.add_argument("--namespace", default=os.environ.get("NAMESPACE", "llm-d-split-harness"))
    p.add_argument("--atespace", default=os.environ.get("ATESPACE", "split-harness"))
    p.add_argument("--template", default="hands")
    p.add_argument("--harness-image", default=os.environ.get("HARNESS_IMAGE", ""))
    p.add_argument("--job-template", default=os.environ.get(
        "JOB_TEMPLATE", os.path.join(HERE, "..", "manifests", "harness-job.yaml.tmpl")))
    p.add_argument("--ate-args", default=os.environ.get("ATE_ARGS", ""),
                   help="extra kubectl-ate flags, e.g. --endpoint=api.ate-system.svc:443 --token-file=...")
    p.add_argument("--modelserver-selector", default=os.environ.get(
        "MODELSERVER_SELECTOR", "llm-d.ai/guide=agent-substrate-split-harness,llm-d.ai/role=decode"))
    p.add_argument("--timeout", type=int, default=7200)
    p.add_argument("--verify", action="store_true", help="report: score the -verify Jobs")
    p.add_argument("--no-suspend-after", dest="suspend_after", action="store_false",
                   help="keep each actor RUNNING after its Job finishes")
    a = p.parse_args()
    f = Fleet(a)
    ids = list(range(a.first, a.first + a.tasks))

    if a.action in ("run", "verify") and not a.harness_image:
        sys.exit("--harness-image (or HARNESS_IMAGE) is required")

    if a.action == "create-actors":
        with cf.ThreadPoolExecutor(32) as ex:
            list(ex.map(f.create_actor, ids))
        states = f.actor_states()
        n = sum(1 for i in ids if f"task-{tid(i)}" in states)
        print(f"actors: {n}/{len(ids)} (new actors stay ACTOR_STATE_SUSPENDED until first use)")
        return
    if a.action == "cleanup":
        sh(["kubectl", "delete", "jobs", "-n", a.namespace, "-l", "app=codex-harness",
            "--ignore-not-found", "--wait=false"], check=False)
        with cf.ThreadPoolExecutor(32) as ex:
            list(ex.map(f.delete_actor, ids))
        return

    verify = a.action == "verify" or (a.action == "report" and a.verify)
    jobs = [f.job_name(i, verify) for i in ids]
    wall = None
    if a.action in ("run", "verify"):
        if a.action == "run":
            with cf.ThreadPoolExecutor(32) as ex:
                list(ex.map(f.create_actor, ids))
        before = f.vllm_metrics()
        wall = f.run_jobs(ids, verify)
        f.print_metric_delta(before, f.vllm_metrics())
    sys.exit(0 if f.report(jobs, wall) else 1)


if __name__ == "__main__":
    main()
