// Copyright The llm-d Authors.
// SPDX-License-Identifier: Apache-2.0

// Command evodp-sim replays a deterministic synthetic skewed-prefix trace across
// token-count balancing, pure cache-aware routing, and the EvoDP policy,
// printing a markdown comparison table.
package main

import (
	"flag"
	"fmt"
	"time"

	"github.com/llm-d/llm-d/helpers/evodp-scheduling-policy/sim"
)

func main() {
	cfg := sim.DefaultWorkloadConfig()

	flag.Uint64Var(&cfg.Seed, "seed", cfg.Seed, "PRNG seed for trace generation")
	flag.IntVar(&cfg.NumRequests, "requests", cfg.NumRequests, "number of requests in the trace")
	flag.IntVar(&cfg.NumEndpoints, "endpoints", cfg.NumEndpoints, "number of decode endpoints")
	flag.Float64Var(&cfg.ArrivalRatePerSec, "arrival-rate", cfg.ArrivalRatePerSec, "request arrival rate (req/s)")
	flag.Float64Var(&cfg.ZipfExponent, "zipf", cfg.ZipfExponent, "Zipf skew exponent for prefix distribution")
	flag.DurationVar(&cfg.EvoDPConfig.SpillAgeThreshold, "spill-age", cfg.EvoDPConfig.SpillAgeThreshold, "EvoDP aged spill threshold")
	flag.IntVar(&cfg.EvoDPConfig.MaxPreferredEndpoints, "max-preferred", cfg.EvoDPConfig.MaxPreferredEndpoints, "EvoDP max preferred endpoints (K)")
	flag.Parse()

	cfg.EvoDPConfig.HeadProtectionAgeThreshold = cfg.EvoDPConfig.SpillAgeThreshold

	fmt.Printf("Workload: seed=%d requests=%d endpoints=%d kv_cap=%d prefix_cache=%d arrival_rate=%.1f/s zipf=%.2f prefixes=%d slo=%s telemetry=%s spill_age=%s K=%d\n\n",
		cfg.Seed,
		cfg.NumRequests,
		cfg.NumEndpoints,
		cfg.EndpointKVCapacity,
		cfg.PrefixCacheCapacity,
		cfg.ArrivalRatePerSec,
		cfg.ZipfExponent,
		cfg.NumPrefixes,
		cfg.TTFTProxySLOBudget.Round(time.Millisecond),
		cfg.TelemetryInterval.Round(time.Millisecond),
		cfg.EvoDPConfig.SpillAgeThreshold.Round(time.Millisecond),
		cfg.EvoDPConfig.MaxPreferredEndpoints,
	)

	results := sim.RunComparison(cfg)
	fmt.Print(sim.FormatMarkdownTable(results))
}
