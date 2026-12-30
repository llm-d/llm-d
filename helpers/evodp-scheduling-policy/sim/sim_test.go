// Copyright The llm-d Authors.
// SPDX-License-Identifier: Apache-2.0

package sim

import (
	"testing"
)

func TestDefaultWorkloadDirectionality(t *testing.T) {
	cfg := DefaultWorkloadConfig()
	results := RunComparison(cfg)

	if len(results) != 3 {
		t.Fatalf("expected 3 policy results, got %d", len(results))
	}

	byPolicy := make(map[PolicyName]Result, 3)
	for _, r := range results {
		byPolicy[r.Policy] = r
		if r.TotalRequests != cfg.NumRequests {
			t.Fatalf("policy %s completed %d requests, want %d", r.Policy, r.TotalRequests, cfg.NumRequests)
		}
	}

	tc := byPolicy[PolicyTokenCount]
	ca := byPolicy[PolicyCacheAware]
	ev := byPolicy[PolicyEvoDP]

	t.Logf("\n%s", FormatMarkdownTable(results))

	if !(ev.TotalLogicalKVTraffic < tc.TotalLogicalKVTraffic) {
		t.Errorf("expected EvoDP logical KV traffic (%d) < token-count (%d)",
			ev.TotalLogicalKVTraffic, tc.TotalLogicalKVTraffic)
	}
	if !(ev.P99QueueingDelay < ca.P99QueueingDelay) {
		t.Errorf("expected EvoDP p99 queueing delay (%v) < cache-aware (%v)",
			ev.P99QueueingDelay, ca.P99QueueingDelay)
	}
}

func TestSimulationDeterminism(t *testing.T) {
	cfg := DefaultWorkloadConfig()
	cfg.NumRequests = 400

	r1 := RunComparison(cfg)
	r2 := RunComparison(cfg)

	for i := range r1 {
		if r1[i] != r2[i] {
			t.Fatalf("non-deterministic result for %s: run1=%+v run2=%+v", r1[i].Policy, r1[i], r2[i])
		}
	}
}
