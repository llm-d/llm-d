// Copyright The llm-d Authors.
// SPDX-License-Identifier: Apache-2.0

package evodp

import (
	"fmt"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type fakeClock struct {
	mu  sync.Mutex
	now time.Time
}

func newFakeClock(start time.Time) *fakeClock {
	return &fakeClock{now: start}
}

func (c *fakeClock) Now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.now
}

func (c *fakeClock) Advance(d time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.now = c.now.Add(d)
}

func enabledConfig() Config {
	cfg := DefaultConfig()
	cfg.Enabled = true
	return cfg
}

func TestDefaultConfigDisabledOptIn(t *testing.T) {
	cfg := DefaultConfig()
	if cfg.Enabled {
		t.Fatalf("DefaultConfig().Enabled = true, want false (opt-in)")
	}
	if cfg.MaxPreferredEndpoints != 2 {
		t.Fatalf("DefaultConfig().MaxPreferredEndpoints = %d, want 2", cfg.MaxPreferredEndpoints)
	}
}

func TestAdmissionGateFitsAndDoesNotFit(t *testing.T) {
	clk := newFakeClock(time.Unix(1000, 0))
	s := NewScheduler(enabledConfig(), WithClock(clk.Now))

	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-a",
		TotalKVTokens: 1000,
		UsedKVTokens:  400,
		ReportedAt:    clk.Now(),
	})

	// 600 free tokens: 600 fits.
	dec, ok := s.Admit(Request{ID: "r1", EstimatedKVTokens: 600})
	if !ok {
		t.Fatalf("expected r1 (600 tokens) to fit in 600 free tokens")
	}
	if dec.EndpointID != "ep-a" || dec.UsedFallback {
		t.Fatalf("unexpected decision: %+v", dec)
	}
	if got := s.EffectiveFreeTokens("ep-a"); got != 0 {
		t.Fatalf("EffectiveFreeTokens = %d, want 0", got)
	}

	// 0 free tokens: 1 token does not fit.
	if _, ok := s.Admit(Request{ID: "r2", EstimatedKVTokens: 1}); ok {
		t.Fatalf("expected r2 to be rejected when effective free capacity is 0")
	}
}

func TestAdmissionGateConcurrentReservationsPreventOverAdmission(t *testing.T) {
	clk := newFakeClock(time.Unix(1000, 0))
	s := NewScheduler(enabledConfig(), WithClock(clk.Now))

	// Total capacity allows at most 10 requests of 100 tokens each.
	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-a",
		TotalKVTokens: 1000,
		UsedKVTokens:  0,
		ReportedAt:    clk.Now(),
	})

	const workers = 64
	var admitted atomic.Int64
	var wg sync.WaitGroup
	start := make(chan struct{})

	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			<-start
			if _, ok := s.Admit(Request{
				ID:                fmt.Sprintf("req-%d", idx),
				EstimatedKVTokens: 100,
			}); ok {
				admitted.Add(1)
			}
		}(i)
	}

	close(start)
	wg.Wait()

	if got := admitted.Load(); got != 10 {
		t.Fatalf("concurrently admitted = %d, want exactly 10", got)
	}
	if got := s.ReservedTokens("ep-a"); got != 1000 {
		t.Fatalf("ReservedTokens = %d, want 1000", got)
	}
}

func TestAdmissionGateStaleReportDiscountAndDeprioritization(t *testing.T) {
	clk := newFakeClock(time.Unix(1000, 0))
	cfg := enabledConfig()
	cfg.ReportTTL = 2 * time.Second
	cfg.StaleCapacityScale = 0.5
	cfg.StalePenalty = 0.25
	s := NewScheduler(cfg, WithClock(clk.Now))

	// ep-a has 1000 free tokens at t=0.
	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-a",
		TotalKVTokens: 1000,
		UsedKVTokens:  0,
		ReportedAt:    clk.Now(),
	})

	// Advance past ReportTTL: ep-a is now stale, so effective free is 500.
	clk.Advance(3 * time.Second)
	if got := s.EffectiveFreeTokens("ep-a"); got != 500 {
		t.Fatalf("stale EffectiveFreeTokens = %d, want 500", got)
	}
	if _, ok := s.Admit(Request{ID: "too-big-stale", EstimatedKVTokens: 600}); ok {
		t.Fatalf("expected 600-token request to be rejected on stale endpoint with 500 scaled free tokens")
	}

	// Register fresh ep-b with slightly higher utilization but fresh report;
	// ep-b should beat stale ep-a because of StalePenalty.
	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-b",
		TotalKVTokens: 1000,
		UsedKVTokens:  100,
		ReportedAt:    clk.Now(),
	})
	dec, ok := s.Admit(Request{ID: "prefer-fresh", EstimatedKVTokens: 400})
	if !ok {
		t.Fatalf("expected prefer-fresh to be admitted")
	}
	if dec.EndpointID != "ep-b" {
		t.Fatalf("chosen endpoint = %s, want fresh ep-b over stale ep-a", dec.EndpointID)
	}

	// StaleCapacityScale = 0 completely gates stale endpoints.
	cfgZero := enabledConfig()
	cfgZero.ReportTTL = time.Second
	cfgZero.StaleCapacityScale = 0
	sZero := NewScheduler(cfgZero, WithClock(clk.Now))
	sZero.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-stale",
		TotalKVTokens: 1000,
		UsedKVTokens:  0,
		ReportedAt:    clk.Now(),
	})
	clk.Advance(2 * time.Second)
	if _, ok := sZero.Admit(Request{ID: "r1", EstimatedKVTokens: 1}); ok {
		t.Fatalf("expected stale endpoint with StaleCapacityScale=0 to reject admission")
	}
}

func TestAdmissionGateReservationReleaseAndExpiry(t *testing.T) {
	clk := newFakeClock(time.Unix(1000, 0))
	cfg := enabledConfig()
	cfg.ReservationTTL = 10 * time.Second
	cfg.ReportTTL = 60 * time.Second
	s := NewScheduler(cfg, WithClock(clk.Now))

	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-a",
		TotalKVTokens: 1000,
		UsedKVTokens:  0,
		ReportedAt:    clk.Now(),
	})

	if _, ok := s.Admit(Request{ID: "r1", EstimatedKVTokens: 600}); !ok {
		t.Fatalf("expected r1 admitted")
	}
	if _, ok := s.Admit(Request{ID: "r2", EstimatedKVTokens: 600}); ok {
		t.Fatalf("expected r2 rejected while r1 holds reservation")
	}

	// Explicit Release frees capacity immediately.
	s.Release("r1")
	if got := s.ReservedTokens("ep-a"); got != 0 {
		t.Fatalf("ReservedTokens after Release = %d, want 0", got)
	}
	if _, ok := s.Admit(Request{ID: "r2", EstimatedKVTokens: 600}); !ok {
		t.Fatalf("expected r2 admitted after r1 release")
	}

	// ReservationTTL expiry frees un-released reservations.
	clk.Advance(10 * time.Second)
	if got := s.ReservedTokens("ep-a"); got != 0 {
		t.Fatalf("ReservedTokens after expiry = %d, want 0", got)
	}
	if _, ok := s.Admit(Request{ID: "r3", EstimatedKVTokens: 600}); !ok {
		t.Fatalf("expected r3 admitted after r2 reservation expired")
	}

	// AccountedRequestIDs in EndpointReport atomically swaps reservation into UsedKVTokens.
	s.UpdateEndpoint(EndpointReport{
		EndpointID:          "ep-a",
		TotalKVTokens:       1000,
		UsedKVTokens:        600,
		ReportedAt:          clk.Now(),
		AccountedRequestIDs: []string{"r3"},
	})
	if got := s.ReservedTokens("ep-a"); got != 0 {
		t.Fatalf("ReservedTokens after accounted report = %d, want 0", got)
	}
	if got := s.EffectiveFreeTokens("ep-a"); got != 400 {
		t.Fatalf("EffectiveFreeTokens after accounted report = %d, want 400", got)
	}
}

func TestOutOfOrderReportIgnored(t *testing.T) {
	clk := newFakeClock(time.Unix(1000, 0))
	s := NewScheduler(enabledConfig(), WithClock(clk.Now))

	t1 := clk.Now()
	t2 := t1.Add(time.Second)

	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-a",
		TotalKVTokens: 1000,
		UsedKVTokens:  800,
		ReportedAt:    t2,
	})
	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-a",
		TotalKVTokens: 1000,
		UsedKVTokens:  100,
		ReportedAt:    t1, // older than t2 -> must be ignored
	})

	if got := s.EffectiveFreeTokens("ep-a"); got != 200 {
		t.Fatalf("EffectiveFreeTokens = %d, want 200 (older report must be ignored)", got)
	}
}

func TestBoundedPrefixAffinityCapK(t *testing.T) {
	clk := newFakeClock(time.Unix(1000, 0))
	cfg := enabledConfig()
	cfg.MaxPreferredEndpoints = 2
	cfg.SpillAgeThreshold = 500 * time.Millisecond
	s := NewScheduler(cfg, WithClock(clk.Now))

	// Register 4 endpoints, all caching prefix "p1" with different overlaps.
	// Top-2 preferred are ep-1 (1000) and ep-2 (800). ep-3 (600) and ep-4 (400)
	// must NOT be in the preferred set.
	overlaps := map[EndpointID]int64{
		"ep-1": 1000,
		"ep-2": 800,
		"ep-3": 600,
		"ep-4": 400,
	}
	for id, ov := range overlaps {
		used := int64(0)
		if id == "ep-1" || id == "ep-2" {
			used = 900 // top-2 preferred are full for a 200-token request
		}
		s.UpdateEndpoint(EndpointReport{
			EndpointID:    id,
			TotalKVTokens: 1000,
			UsedKVTokens:  used,
			ReportedAt:    clk.Now(),
		})
		s.UpdatePrefixCache(id, "p1", ov)
	}

	pref := s.PreferredEndpoints("p1")
	if len(pref) != 2 || pref[0] != "ep-1" || pref[1] != "ep-2" {
		t.Fatalf("PreferredEndpoints = %v, want [ep-1 ep-2]", pref)
	}

	// Young request must NOT consider ep-3 or ep-4 because preferred set is capped at K=2.
	if err := s.Enqueue(Request{
		ID:                "r-young",
		PrefixKey:         "p1",
		PrefixTokens:      1000,
		EstimatedKVTokens: 200,
	}); err != nil {
		t.Fatalf("Enqueue failed: %v", err)
	}
	if decs := s.Schedule(); len(decs) != 0 {
		t.Fatalf("expected young request not to use endpoint outside top-K, got %+v", decs)
	}

	// Once aged past SpillAgeThreshold, it spills and picks ep-3 (higher locality than ep-4).
	clk.Advance(500 * time.Millisecond)
	decs := s.Schedule()
	if len(decs) != 1 {
		t.Fatalf("expected 1 spilled decision, got %d", len(decs))
	}
	if decs[0].EndpointID != "ep-3" || !decs[0].Spilled {
		t.Fatalf("expected spill to ep-3, got %+v", decs[0])
	}
}

func TestScoringLocalityAndLoadOrdering(t *testing.T) {
	clk := newFakeClock(time.Unix(1000, 0))
	s := NewScheduler(enabledConfig(), WithClock(clk.Now))

	// Equal load -> prefer higher locality.
	for _, id := range []EndpointID{"ep-a", "ep-b"} {
		s.UpdateEndpoint(EndpointReport{
			EndpointID:     id,
			TotalKVTokens:  1000,
			UsedKVTokens:   200,
			QueueDepth:     1,
			InFlightTokens: 100,
			ReportedAt:     clk.Now(),
		})
	}
	s.UpdatePrefixCache("ep-a", "pfx", 300)
	s.UpdatePrefixCache("ep-b", "pfx", 900)

	dec, ok := s.Admit(Request{
		ID:                "r-loc",
		PrefixKey:         "pfx",
		PrefixTokens:      1000,
		EstimatedKVTokens: 100,
	})
	if !ok || dec.EndpointID != "ep-b" {
		t.Fatalf("equal load: got (%v, %+v), want ep-b (higher locality)", ok, dec)
	}
	s.Release("r-loc")

	// Equal locality -> prefer lower load (KV utilization, queue depth, in-flight tokens).
	s.UpdatePrefixCache("ep-a", "pfx", 800)
	s.UpdatePrefixCache("ep-b", "pfx", 800)
	s.UpdateEndpoint(EndpointReport{
		EndpointID:     "ep-a",
		TotalKVTokens:  1000,
		UsedKVTokens:   500,
		QueueDepth:     3,
		InFlightTokens: 400,
		ReportedAt:     clk.Now(),
	})
	s.UpdateEndpoint(EndpointReport{
		EndpointID:     "ep-b",
		TotalKVTokens:  1000,
		UsedKVTokens:   100,
		QueueDepth:     0,
		InFlightTokens: 50,
		ReportedAt:     clk.Now(),
	})

	dec, ok = s.Admit(Request{
		ID:                "r-load",
		PrefixKey:         "pfx",
		PrefixTokens:      1000,
		EstimatedKVTokens: 100,
	})
	if !ok || dec.EndpointID != "ep-b" {
		t.Fatalf("equal locality: got (%v, %+v), want ep-b (lower load)", ok, dec)
	}
}

func TestAgedSpillYoungConfinedAgedSpills(t *testing.T) {
	clk := newFakeClock(time.Unix(1000, 0))
	cfg := enabledConfig()
	cfg.SpillAgeThreshold = 200 * time.Millisecond
	s := NewScheduler(cfg, WithClock(clk.Now))

	// ep-pref caches p1 but is full; ep-other is empty and does not cache p1.
	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-pref",
		TotalKVTokens: 1000,
		UsedKVTokens:  950,
		ReportedAt:    clk.Now(),
	})
	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-other",
		TotalKVTokens: 1000,
		UsedKVTokens:  0,
		ReportedAt:    clk.Now(),
	})
	s.UpdatePrefixCache("ep-pref", "p1", 500)

	if err := s.Enqueue(Request{
		ID:                "r1",
		PrefixKey:         "p1",
		PrefixTokens:      500,
		EstimatedKVTokens: 200,
	}); err != nil {
		t.Fatalf("Enqueue: %v", err)
	}

	// At age 0 and age 199ms, r1 stays confined to preferred set.
	if decs := s.Schedule(); len(decs) != 0 {
		t.Fatalf("age=0: expected 0 decisions, got %+v", decs)
	}
	clk.Advance(199 * time.Millisecond)
	if decs := s.Schedule(); len(decs) != 0 {
		t.Fatalf("age=199ms: expected 0 decisions, got %+v", decs)
	}
	if s.QueueLen() != 1 {
		t.Fatalf("QueueLen = %d, want 1", s.QueueLen())
	}

	// At age 200ms, r1 spills to ep-other.
	clk.Advance(1 * time.Millisecond)
	decs := s.Schedule()
	if len(decs) != 1 {
		t.Fatalf("age=200ms: expected 1 decision, got %d", len(decs))
	}
	if decs[0].EndpointID != "ep-other" || !decs[0].Spilled {
		t.Fatalf("expected spill to ep-other, got %+v", decs[0])
	}
	if s.QueueLen() != 0 {
		t.Fatalf("QueueLen after spill = %d, want 0", s.QueueLen())
	}
}

func TestQueueHeadProtectionPreventsStarvation(t *testing.T) {
	clk := newFakeClock(time.Unix(1000, 0))
	cfg := enabledConfig()
	cfg.SpillAgeThreshold = 100 * time.Millisecond
	cfg.HeadProtectionAgeThreshold = 100 * time.Millisecond
	s := NewScheduler(cfg, WithClock(clk.Now))

	// Single endpoint with 500 free tokens.
	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-1",
		TotalKVTokens: 1000,
		UsedKVTokens:  500,
		ReportedAt:    clk.Now(),
	})

	// Large head request needs 700 tokens (does not fit yet).
	if err := s.Enqueue(Request{
		ID:                "head-large",
		EstimatedKVTokens: 700,
	}); err != nil {
		t.Fatalf("Enqueue head: %v", err)
	}

	// Advance past head protection threshold.
	clk.Advance(150 * time.Millisecond)

	// Younger small request arrives needing only 200 tokens (which would fit in 500 free).
	if err := s.Enqueue(Request{
		ID:                "young-small",
		EstimatedKVTokens: 200,
	}); err != nil {
		t.Fatalf("Enqueue young: %v", err)
	}

	// Queue-head protection must block young-small from consuming ep-1's draining capacity.
	if decs := s.Schedule(); len(decs) != 0 {
		t.Fatalf("expected aged head protection to block young-small, got %+v", decs)
	}
	// Direct Admit must also respect queue-head protection.
	if dec, ok := s.Admit(Request{ID: "direct-small", EstimatedKVTokens: 200}); ok {
		t.Fatalf("expected direct Admit to be blocked by protected head, got %+v", dec)
	}

	// Once ep-1 drains to 700 free tokens, head-large is admitted FIRST.
	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-1",
		TotalKVTokens: 1000,
		UsedKVTokens:  300,
		ReportedAt:    clk.Now(),
	})
	decs := s.Schedule()
	if len(decs) != 1 || decs[0].RequestID != "head-large" {
		t.Fatalf("expected head-large admitted first, got %+v", decs)
	}
	if s.QueueLen() != 1 {
		t.Fatalf("expected young-small still queued behind head-large, QueueLen=%d", s.QueueLen())
	}
}

func TestQueueHeadProtectionWorkConservingOnNonTargetEndpoints(t *testing.T) {
	clk := newFakeClock(time.Unix(1000, 0))
	cfg := enabledConfig()
	cfg.SpillAgeThreshold = 100 * time.Millisecond
	cfg.HeadProtectionAgeThreshold = 100 * time.Millisecond
	s := NewScheduler(cfg, WithClock(clk.Now))

	// ep-1 has 600 free (closest to fitting 700 -> protected target for head).
	// ep-2 has 400 free (not the protected target -> younger requests may use it).
	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-1",
		TotalKVTokens: 1000,
		UsedKVTokens:  400,
		ReportedAt:    clk.Now(),
	})
	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-2",
		TotalKVTokens: 1000,
		UsedKVTokens:  600,
		ReportedAt:    clk.Now(),
	})

	_ = s.Enqueue(Request{ID: "head-large", EstimatedKVTokens: 700})
	clk.Advance(150 * time.Millisecond)
	_ = s.Enqueue(Request{ID: "young-small", EstimatedKVTokens: 300})

	decs := s.Schedule()
	if len(decs) != 1 || decs[0].RequestID != "young-small" || decs[0].EndpointID != "ep-2" {
		t.Fatalf("expected young-small to run on non-target ep-2, got %+v", decs)
	}
	if got := s.ReservedTokens("ep-1"); got != 0 {
		t.Fatalf("protected target ep-1 should have 0 reserved tokens, got %d", got)
	}
}

func TestDirectAdmitCannotBlockAdmissibleQueueHead(t *testing.T) {
	clk := newFakeClock(time.Unix(1000, 0))
	s := NewScheduler(enabledConfig(), WithClock(clk.Now))

	// ep-1 has 600 free tokens; head needs 500 (admissible), younger needs 300.
	// Admitting younger would leave 300 < 500, blocking head.
	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-1",
		TotalKVTokens: 1000,
		UsedKVTokens:  400,
		ReportedAt:    clk.Now(),
	})
	if err := s.Enqueue(Request{ID: "head", EstimatedKVTokens: 500}); err != nil {
		t.Fatalf("Enqueue: %v", err)
	}

	if dec, ok := s.Admit(Request{ID: "younger", EstimatedKVTokens: 300}); ok {
		t.Fatalf("direct Admit stole capacity needed by admissible head: %+v", dec)
	}

	// A 100-token request leaves 500 >= 500, so head remains admissible and it may proceed.
	if dec, ok := s.Admit(Request{ID: "tiny", EstimatedKVTokens: 100}); !ok || dec.EndpointID != "ep-1" {
		t.Fatalf("expected non-blocking 100-token request to be admitted, got (%v, %+v)", ok, dec)
	}

	// Head still fits and is admitted on Schedule().
	decs := s.Schedule()
	if len(decs) != 1 || decs[0].RequestID != "head" {
		t.Fatalf("expected head admitted, got %+v", decs)
	}
}

func TestColdPrefixAndCancelRemoveLifecycle(t *testing.T) {
	clk := newFakeClock(time.Unix(1000, 0))
	s := NewScheduler(enabledConfig(), WithClock(clk.Now))

	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-1",
		TotalKVTokens: 1000,
		UsedKVTokens:  0,
		ReportedAt:    clk.Now(),
	})

	// Cold prefix (no endpoint caches it) is admitted immediately without waiting for spill age.
	if err := s.Enqueue(Request{
		ID:                "cold-1",
		PrefixKey:         "never-seen",
		PrefixTokens:      500,
		EstimatedKVTokens: 600,
	}); err != nil {
		t.Fatalf("Enqueue: %v", err)
	}
	decs := s.Schedule()
	if len(decs) != 1 || decs[0].Spilled || decs[0].EndpointID != "ep-1" {
		t.Fatalf("expected immediate non-spilled cold-prefix admission, got %+v", decs)
	}

	// Second request does not fit; Cancel removes it from the queue.
	if err := s.Enqueue(Request{ID: "waiting-2", EstimatedKVTokens: 600}); err != nil {
		t.Fatalf("Enqueue waiting-2: %v", err)
	}
	if !s.Cancel("waiting-2") || s.QueueLen() != 0 {
		t.Fatalf("expected Cancel to remove waiting-2, QueueLen=%d", s.QueueLen())
	}

	// RemoveEndpoint clears its reservations and state.
	s.RemoveEndpoint("ep-1")
	if got := s.ReservedTokens("ep-1"); got != 0 {
		t.Fatalf("ReservedTokens after RemoveEndpoint = %d, want 0", got)
	}
}

func TestDisabledFlagFallbackTokenCountBalancing(t *testing.T) {
	clk := newFakeClock(time.Unix(1000, 0))
	cfg := DefaultConfig() // Enabled is false
	s := NewScheduler(cfg, WithClock(clk.Now))

	// Both endpoints are OVER capacity (UsedKVTokens > TotalKVTokens) and ep-b caches p1.
	// Plain token-count balancing ignores capacity gate and prefix affinity,
	// picking the endpoint with the fewest total tokens.
	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-a",
		TotalKVTokens: 1000,
		UsedKVTokens:  1200,
		ReportedAt:    clk.Now(),
	})
	s.UpdateEndpoint(EndpointReport{
		EndpointID:    "ep-b",
		TotalKVTokens: 1000,
		UsedKVTokens:  1500,
		ReportedAt:    clk.Now(),
	})
	s.UpdatePrefixCache("ep-b", "p1", 500)

	dec1, ok := s.Admit(Request{
		ID:                "r1",
		PrefixKey:         "p1",
		PrefixTokens:      500,
		EstimatedKVTokens: 400,
	})
	if !ok {
		t.Fatalf("fallback mode must admit without capacity gate")
	}
	if !dec1.UsedFallback || dec1.EndpointID != "ep-a" {
		t.Fatalf("expected fallback on ep-a (1200 < 1500), got %+v", dec1)
	}

	// Now ep-a has 1200 + 400 = 1600, ep-b has 1500 -> next request goes to ep-b.
	if err := s.Enqueue(Request{
		ID:                "r2",
		PrefixKey:         "p1",
		PrefixTokens:      500,
		EstimatedKVTokens: 400,
	}); err != nil {
		t.Fatalf("Enqueue: %v", err)
	}
	decs := s.Schedule()
	if len(decs) != 1 || !decs[0].UsedFallback || decs[0].EndpointID != "ep-b" {
		t.Fatalf("expected second fallback on ep-b (1500 < 1600), got %+v", decs)
	}
}

func TestDeterminismAndTieBreaking(t *testing.T) {
	runOnce := func() []Decision {
		clk := newFakeClock(time.Unix(2000, 0))
		s := NewScheduler(enabledConfig(), WithClock(clk.Now))
		for _, id := range []EndpointID{"ep-3", "ep-1", "ep-2", "ep-0"} {
			s.UpdateEndpoint(EndpointReport{
				EndpointID:    id,
				TotalKVTokens: 1000,
				UsedKVTokens:  0,
				ReportedAt:    clk.Now(),
			})
			s.UpdatePrefixCache(id, "shared", 500)
		}
		for i := 0; i < 6; i++ {
			_ = s.Enqueue(Request{
				ID:                fmt.Sprintf("req-%d", i),
				PrefixKey:         "shared",
				PrefixTokens:      500,
				EstimatedKVTokens: 300,
			})
		}
		var all []Decision
		all = append(all, s.Schedule()...)
		clk.Advance(150 * time.Millisecond)
		all = append(all, s.Schedule()...)
		return all
	}

	baseline := runOnce()
	if len(baseline) == 0 {
		t.Fatalf("expected non-empty baseline decisions")
	}
	// First tie-broken placement among equal endpoints must pick ep-0 (lowest ID).
	if baseline[0].EndpointID != "ep-0" {
		t.Fatalf("first tie-broken endpoint = %s, want ep-0", baseline[0].EndpointID)
	}

	for iter := 0; iter < 20; iter++ {
		got := runOnce()
		if len(got) != len(baseline) {
			t.Fatalf("iter %d: len=%d, want %d", iter, len(got), len(baseline))
		}
		for i := range baseline {
			if got[i] != baseline[i] {
				t.Fatalf("iter %d decision[%d] = %+v, want %+v", iter, i, got[i], baseline[i])
			}
		}
	}
}
