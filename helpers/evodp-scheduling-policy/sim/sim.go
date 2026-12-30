// Copyright The llm-d Authors.
// SPDX-License-Identifier: Apache-2.0

// Package sim provides a deterministic discrete-event trace-replay simulator
// comparing three decode scheduling policies on an identical synthetic
// skewed-prefix workload:
//  1. Token-count balancing (evodp.Scheduler with Enabled=false)
//  2. Pure cache-aware routing (always maximum cached prefix overlap, no capacity gate)
//  3. EvoDP (evodp.Scheduler with Enabled=true)
package sim

import (
	"container/heap"
	"container/list"
	"fmt"
	"math"
	"math/rand/v2"
	"sort"
	"strings"
	"time"

	evodp "github.com/llm-d/llm-d/helpers/evodp-scheduling-policy"
)

// PolicyName identifies a scheduling policy evaluated by the simulator.
type PolicyName string

const (
	PolicyTokenCount PolicyName = "token-count"
	PolicyCacheAware PolicyName = "cache-aware"
	PolicyEvoDP      PolicyName = "evodp"
)

// WorkloadConfig controls synthetic trace generation, cluster capacity,
// telemetry cadence, and TTFT-proxy SLO accounting.
type WorkloadConfig struct {
	Seed uint64

	NumRequests  int
	NumEndpoints int

	// EndpointKVCapacity is the finite active KV token capacity per decode endpoint.
	EndpointKVCapacity int64

	// PrefixCacheCapacity is the bounded LRU prefix cache capacity (in tokens)
	// retained per decode endpoint.
	PrefixCacheCapacity int64

	// ServiceRateTokensPerSec is the per-request decode token generation rate
	// used to compute decode service time (DecodeTokens / ServiceRateTokensPerSec).
	ServiceRateTokensPerSec float64

	// ArrivalRatePerSec is the Poisson arrival rate of requests into the cluster.
	ArrivalRatePerSec float64

	// NumPrefixes and ZipfExponent define the skewed Zipf-like prefix key distribution.
	NumPrefixes  int
	ZipfExponent float64

	PrefixLengthMin int64
	PrefixLengthMax int64

	DecodeTokensMin int64
	DecodeTokensMax int64

	// TelemetryInterval is how frequently endpoints emit asynchronous capacity
	// and prefix-cache snapshots to the scheduler.
	TelemetryInterval time.Duration

	// KVTransferRateTokensPerSec converts uncached prefix tokens into a
	// transfer/recompute latency proxy:
	//   transferProxy = missingPrefixTokens / KVTransferRateTokensPerSec.
	KVTransferRateTokensPerSec float64

	// TTFTProxySLOBudget is the fixed latency budget for TTFT-proxy attainment:
	// a request meets SLO iff (totalQueueingDelay + transferProxy) <= TTFTProxySLOBudget.
	TTFTProxySLOBudget time.Duration

	// EvoDPConfig overrides the EvoDP policy settings (Enabled is forced true
	// for the EvoDP run and false for the token-count run).
	EvoDPConfig evodp.Config
}

// DefaultWorkloadConfig returns the default seeded workload tuned to reflect
// realistic Zipf-skewed prefix contention on finite-KV decode endpoints.
func DefaultWorkloadConfig() WorkloadConfig {
	evCfg := evodp.DefaultConfig()
	evCfg.Enabled = true
	evCfg.ReportTTL = 2 * time.Second
	evCfg.ReservationTTL = 10 * time.Second
	evCfg.MaxPreferredEndpoints = 2
	evCfg.SpillAgeThreshold = 40 * time.Millisecond
	evCfg.HeadProtectionAgeThreshold = 40 * time.Millisecond

	return WorkloadConfig{
		Seed:                       42,
		NumRequests:                2000,
		NumEndpoints:               8,
		EndpointKVCapacity:         32768,
		PrefixCacheCapacity:        32768,
		ServiceRateTokensPerSec:    2000.0,
		ArrivalRatePerSec:          55.0,
		NumPrefixes:                48,
		ZipfExponent:               1.25,
		PrefixLengthMin:            2048,
		PrefixLengthMax:            6144,
		DecodeTokensMin:            512,
		DecodeTokensMax:            1536,
		TelemetryInterval:          25 * time.Millisecond,
		KVTransferRateTokensPerSec: 25000.0,
		TTFTProxySLOBudget:         200 * time.Millisecond,
		EvoDPConfig:                evCfg,
	}
}

// TraceRequest is a single deterministic request in the replay trace.
type TraceRequest struct {
	ID           string
	ArrivalTime  time.Duration
	PrefixKey    string
	PrefixTokens int64
	DecodeTokens int64
	KVFootprint  int64
}

// Result summarizes the metrics measured for one policy over the replayed trace.
type Result struct {
	Policy                PolicyName
	TotalRequests         int
	TotalLogicalKVTraffic int64
	TTFTProxyAttainment   float64 // fraction in [0, 1]
	P99QueueingDelay      time.Duration
	MeanQueueingDelay     time.Duration
	CacheHitTokenRate     float64 // fraction of total prefix tokens served from cache
}

// GenerateTrace deterministically builds a synthetic Zipf-skewed prefix trace
// from cfg using a seeded PRNG.
func GenerateTrace(cfg WorkloadConfig) []TraceRequest {
	rng := rand.New(rand.NewPCG(cfg.Seed, cfg.Seed^0x9e3779b97f4a7c15))

	// Precompute prefix lengths and Zipf-like CDF.
	prefixLens := make([]int64, cfg.NumPrefixes)
	cdf := make([]float64, cfg.NumPrefixes)
	var weightSum float64
	spanPfx := cfg.PrefixLengthMax - cfg.PrefixLengthMin + 1
	if spanPfx < 1 {
		spanPfx = 1
	}
	for i := 0; i < cfg.NumPrefixes; i++ {
		prefixLens[i] = cfg.PrefixLengthMin + rng.Int64N(spanPfx)
		w := 1.0 / math.Pow(float64(i+1), cfg.ZipfExponent)
		weightSum += w
		cdf[i] = weightSum
	}
	for i := range cdf {
		cdf[i] /= weightSum
	}
	cdf[len(cdf)-1] = 1.0

	spanDec := cfg.DecodeTokensMax - cfg.DecodeTokensMin + 1
	if spanDec < 1 {
		spanDec = 1
	}

	trace := make([]TraceRequest, cfg.NumRequests)
	var nowSec float64
	for i := 0; i < cfg.NumRequests; i++ {
		u := rng.Float64()
		if u >= 1.0-1e-12 {
			u = 1.0 - 1e-12
		}
		interArrival := -math.Log(1.0-u) / cfg.ArrivalRatePerSec
		nowSec += interArrival

		z := rng.Float64()
		pIdx := sort.SearchFloat64s(cdf, z)
		if pIdx >= cfg.NumPrefixes {
			pIdx = cfg.NumPrefixes - 1
		}

		pfxLen := prefixLens[pIdx]
		decLen := cfg.DecodeTokensMin + rng.Int64N(spanDec)
		trace[i] = TraceRequest{
			ID:           fmt.Sprintf("req-%05d", i),
			ArrivalTime:  time.Duration(nowSec * float64(time.Second)),
			PrefixKey:    fmt.Sprintf("pfx-%03d", pIdx),
			PrefixTokens: pfxLen,
			DecodeTokens: decLen,
			KVFootprint:  pfxLen + decLen,
		}
	}
	return trace
}

// RunComparison generates one trace from cfg and replays that identical trace
// against all three policies in fixed order: token-count, cache-aware, evodp.
func RunComparison(cfg WorkloadConfig) []Result {
	trace := GenerateTrace(cfg)
	return []Result{
		Replay(cfg, trace, PolicyTokenCount),
		Replay(cfg, trace, PolicyCacheAware),
		Replay(cfg, trace, PolicyEvoDP),
	}
}

// FormatMarkdownTable formats comparison results as a GitHub-flavored markdown table.
func FormatMarkdownTable(results []Result) string {
	var b strings.Builder
	b.WriteString("| Policy | Total Logical KV Traffic (tokens) | Cache Hit Rate | TTFT-Proxy Attainment | p99 Queueing Delay | Mean Queueing Delay |\n")
	b.WriteString("| --- | ---: | ---: | ---: | ---: | ---: |\n")
	for _, r := range results {
		fmt.Fprintf(&b, "| %s | %s | %.1f%% | %.1f%% | %.1f ms | %.1f ms |\n",
			r.Policy,
			formatIntWithCommas(r.TotalLogicalKVTraffic),
			r.CacheHitTokenRate*100.0,
			r.TTFTProxyAttainment*100.0,
			float64(r.P99QueueingDelay)/float64(time.Millisecond),
			float64(r.MeanQueueingDelay)/float64(time.Millisecond),
		)
	}
	return b.String()
}

func formatIntWithCommas(n int64) string {
	neg := n < 0
	if neg {
		n = -n
	}
	s := fmt.Sprintf("%d", n)
	if len(s) <= 3 {
		if neg {
			return "-" + s
		}
		return s
	}
	var parts []string
	for len(s) > 3 {
		parts = append(parts, s[len(s)-3:])
		s = s[:len(s)-3]
	}
	parts = append(parts, s)
	for i, j := 0, len(parts)-1; i < j; i, j = i+1, j-1 {
		parts[i], parts[j] = parts[j], parts[i]
	}
	out := strings.Join(parts, ",")
	if neg {
		return "-" + out
	}
	return out
}

// Replay executes a deterministic discrete-event simulation of trace under the
// selected policy.
func Replay(cfg WorkloadConfig, trace []TraceRequest, policy PolicyName) Result {
	if len(trace) == 0 {
		return Result{Policy: policy}
	}

	simBaseTime := time.Unix(0, 0).UTC()
	var simNow time.Duration
	clock := func() time.Time { return simBaseTime.Add(simNow) }

	// Instantiate the scheduler for token-count (Enabled=false) or EvoDP (Enabled=true).
	var sched *evodp.Scheduler
	switch policy {
	case PolicyTokenCount:
		c := cfg.EvoDPConfig
		c.Enabled = false
		sched = evodp.NewScheduler(c, evodp.WithClock(clock))
	case PolicyEvoDP:
		c := cfg.EvoDPConfig
		c.Enabled = true
		sched = evodp.NewScheduler(c, evodp.WithClock(clock))
	}

	// Build endpoints and telemetry snapshot store (used by cache-aware policy so
	// all three policies observe the same asynchronous telemetry cadence).
	endpoints := make(map[evodp.EndpointID]*simEndpoint, cfg.NumEndpoints)
	endpointIDs := make([]evodp.EndpointID, cfg.NumEndpoints)
	telemetryView := make(map[evodp.EndpointID]endpointTelemetry, cfg.NumEndpoints)

	for i := 0; i < cfg.NumEndpoints; i++ {
		id := evodp.EndpointID(fmt.Sprintf("ep-%02d", i))
		endpointIDs[i] = id
		endpoints[id] = &simEndpoint{
			id:         id,
			kvCapacity: cfg.EndpointKVCapacity,
			lru:        newPrefixLRU(cfg.PrefixCacheCapacity),
		}
		telemetryView[id] = endpointTelemetry{
			totalKV:  cfg.EndpointKVCapacity,
			prefixes: make(map[string]int64),
		}
		if sched != nil {
			sched.UpdateEndpoint(evodp.EndpointReport{
				EndpointID:    id,
				TotalKVTokens: cfg.EndpointKVCapacity,
				UsedKVTokens:  0,
				ReportedAt:    clock(),
			})
		}
	}

	// Track per-request metrics.
	type reqRecord struct {
		req           TraceRequest
		dispatchedAt  time.Duration
		startedAt     time.Duration
		missingPrefix int64
		endpointID    evodp.EndpointID
		completed     bool
	}
	records := make(map[string]*reqRecord, len(trace))
	for i := range trace {
		records[trace[i].ID] = &reqRecord{req: trace[i]}
	}

	evHeap := &eventHeap{}
	heap.Init(evHeap)
	var nextEventSeq uint64
	pushEvent := func(at time.Duration, kind eventKind, reqIdx int, reqID string, epID evodp.EndpointID) {
		nextEventSeq++
		heap.Push(evHeap, simEvent{
			at:     at,
			kind:   kind,
			seq:    nextEventSeq,
			reqIdx: reqIdx,
			reqID:  reqID,
			epID:   epID,
		})
	}

	// Seed all arrivals from the immutable trace.
	for i := range trace {
		pushEvent(trace[i].ArrivalTime, eventArrival, i, trace[i].ID, "")
	}

	// Schedule periodic asynchronous telemetry reports.
	telemetryInterval := cfg.TelemetryInterval
	if telemetryInterval <= 0 {
		telemetryInterval = 25 * time.Millisecond
	}
	pushEvent(telemetryInterval, eventTelemetry, -1, "", "")

	// Helper: try starting queued requests on an endpoint whenever KV frees up.
	tryStartEndpointQueue := func(ep *simEndpoint, now time.Duration) {
		for len(ep.localQueue) > 0 {
			head := ep.localQueue[0]
			if ep.usedKV+head.KVFootprint > ep.kvCapacity {
				break
			}
			ep.localQueue = ep.localQueue[1:]
			ep.queuedKV -= head.KVFootprint
			ep.usedKV += head.KVFootprint
			ep.lru.Put(head.PrefixKey, head.PrefixTokens)

			rec := records[head.ID]
			rec.startedAt = now

			serviceDur := time.Duration(float64(head.DecodeTokens) / cfg.ServiceRateTokensPerSec * float64(time.Second))
			if serviceDur < time.Millisecond {
				serviceDur = time.Millisecond
			}
			pushEvent(now+serviceDur, eventCompletion, -1, head.ID, ep.id)
		}
	}

	// Helper: dispatch request to chosen endpoint.
	dispatch := func(req TraceRequest, epID evodp.EndpointID, now time.Duration) {
		ep := endpoints[epID]
		rec := records[req.ID]
		rec.dispatchedAt = now
		rec.endpointID = epID

		// Logical KV traffic = prefix tokens not already cached at chosen endpoint.
		cached := ep.lru.Get(req.PrefixKey)
		if cached > req.PrefixTokens {
			cached = req.PrefixTokens
		}
		rec.missingPrefix = req.PrefixTokens - cached

		ep.newlyAccounted = append(ep.newlyAccounted, req.ID)
		ep.localQueue = append(ep.localQueue, req)
		ep.queuedKV += req.KVFootprint
		tryStartEndpointQueue(ep, now)
	}

	// Track whether a scheduler tick is already scheduled for EvoDP.
	schedTickPending := false
	tickInterval := 5 * time.Millisecond
	ensureSchedTick := func(now time.Duration) {
		if policy != PolicyEvoDP || sched == nil || sched.QueueLen() == 0 || schedTickPending {
			return
		}
		schedTickPending = true
		pushEvent(now+tickInterval, eventSchedulerTick, -1, "", "")
	}

	runEvoDPSchedule := func(now time.Duration) {
		decs := sched.Schedule()
		for _, d := range decs {
			rec := records[d.RequestID]
			dispatch(rec.req, d.EndpointID, now)
		}
		ensureSchedTick(now)
	}

	// Pure cache-aware selector: always picks endpoint with maximum cached prefix
	// overlap from the latest telemetry view; breaks ties by lowest reported token
	// load, then lowest EndpointID. No capacity gate.
	selectCacheAware := func(req TraceRequest) evodp.EndpointID {
		var bestID evodp.EndpointID
		var bestOverlap int64 = -1
		var bestLoad int64
		for _, id := range endpointIDs {
			tv := telemetryView[id]
			ov := tv.prefixes[req.PrefixKey]
			if ov > req.PrefixTokens {
				ov = req.PrefixTokens
			}
			load := tv.usedKV + tv.dispatchedSinceReport
			if bestOverlap < 0 ||
				ov > bestOverlap ||
				(ov == bestOverlap && load < bestLoad) ||
				(ov == bestOverlap && load == bestLoad && id < bestID) {
				bestID = id
				bestOverlap = ov
				bestLoad = load
			}
		}
		tv := telemetryView[bestID]
		tv.dispatchedSinceReport += req.KVFootprint
		telemetryView[bestID] = tv
		return bestID
	}

	completedCount := 0
	for evHeap.Len() > 0 && completedCount < len(trace) {
		ev := heap.Pop(evHeap).(simEvent)
		simNow = ev.at

		switch ev.kind {
		case eventCompletion:
			ep := endpoints[ev.epID]
			rec := records[ev.reqID]
			ep.usedKV -= rec.req.KVFootprint
			if ep.usedKV < 0 {
				ep.usedKV = 0
			}
			rec.completed = true
			completedCount++
			if sched != nil {
				sched.Release(ev.reqID)
			}
			tryStartEndpointQueue(ep, simNow)

		case eventTelemetry:
			for _, id := range endpointIDs {
				ep := endpoints[id]
				snap := ep.lru.Snapshot()
				committedKV := ep.usedKV + ep.queuedKV
				accounted := ep.newlyAccounted
				ep.newlyAccounted = nil

				telemetryView[id] = endpointTelemetry{
					totalKV:               ep.kvCapacity,
					usedKV:                committedKV,
					dispatchedSinceReport: 0,
					prefixes:              snap,
				}
				if sched != nil {
					sched.UpdateEndpoint(evodp.EndpointReport{
						EndpointID:          id,
						TotalKVTokens:       ep.kvCapacity,
						UsedKVTokens:        committedKV,
						QueueDepth:          len(ep.localQueue),
						InFlightTokens:      ep.queuedKV,
						ReportedAt:          clock(),
						AccountedRequestIDs: accounted,
					})
					sched.ReplaceEndpointPrefixes(id, snap)
				}
			}
			if policy == PolicyEvoDP {
				runEvoDPSchedule(simNow)
			}
			if completedCount < len(trace) {
				pushEvent(simNow+telemetryInterval, eventTelemetry, -1, "", "")
			}

		case eventArrival:
			req := trace[ev.reqIdx]
			switch policy {
			case PolicyTokenCount:
				dec, ok := sched.Admit(evodp.Request{
					ID:                req.ID,
					PrefixKey:         req.PrefixKey,
					PrefixTokens:      req.PrefixTokens,
					EstimatedKVTokens: req.KVFootprint,
					EnqueuedAt:        clock(),
				})
				if ok {
					dispatch(req, dec.EndpointID, simNow)
				}

			case PolicyCacheAware:
				epID := selectCacheAware(req)
				dispatch(req, epID, simNow)

			case PolicyEvoDP:
				_ = sched.Enqueue(evodp.Request{
					ID:                req.ID,
					PrefixKey:         req.PrefixKey,
					PrefixTokens:      req.PrefixTokens,
					EstimatedKVTokens: req.KVFootprint,
					EnqueuedAt:        clock(),
				})
				runEvoDPSchedule(simNow)
			}

		case eventSchedulerTick:
			schedTickPending = false
			if policy == PolicyEvoDP {
				runEvoDPSchedule(simNow)
			}
		}
	}

	// Aggregate metrics across all completed requests.
	queueDelays := make([]time.Duration, 0, len(trace))
	var totalMissing int64
	var totalPrefix int64
	var totalQueueDelay time.Duration
	var sloMet int

	for _, tr := range trace {
		rec := records[tr.ID]
		if !rec.completed {
			continue
		}
		qDelay := rec.startedAt - tr.ArrivalTime
		if qDelay < 0 {
			qDelay = 0
		}
		queueDelays = append(queueDelays, qDelay)
		totalQueueDelay += qDelay
		totalMissing += rec.missingPrefix
		totalPrefix += tr.PrefixTokens

		transferProxy := time.Duration(float64(rec.missingPrefix) / cfg.KVTransferRateTokensPerSec * float64(time.Second))
		if qDelay+transferProxy <= cfg.TTFTProxySLOBudget {
			sloMet++
		}
	}

	sort.Slice(queueDelays, func(i, j int) bool { return queueDelays[i] < queueDelays[j] })
	n := len(queueDelays)
	var p99, mean time.Duration
	var attainment, hitRate float64
	if n > 0 {
		idx := int(math.Ceil(0.99*float64(n))) - 1
		if idx < 0 {
			idx = 0
		}
		if idx >= n {
			idx = n - 1
		}
		p99 = queueDelays[idx]
		mean = time.Duration(int64(totalQueueDelay) / int64(n))
		attainment = float64(sloMet) / float64(n)
	}
	if totalPrefix > 0 {
		hitRate = float64(totalPrefix-totalMissing) / float64(totalPrefix)
	}

	return Result{
		Policy:                policy,
		TotalRequests:         n,
		TotalLogicalKVTraffic: totalMissing,
		TTFTProxyAttainment:   attainment,
		P99QueueingDelay:      p99,
		MeanQueueingDelay:     mean,
		CacheHitTokenRate:     hitRate,
	}
}

type endpointTelemetry struct {
	totalKV               int64
	usedKV                int64
	dispatchedSinceReport int64
	prefixes              map[string]int64
}

type simEndpoint struct {
	id             evodp.EndpointID
	kvCapacity     int64
	usedKV         int64
	queuedKV       int64
	localQueue     []TraceRequest
	lru            *prefixLRU
	newlyAccounted []string
}

// prefixLRU is a token-capacity-bounded LRU cache for prefix keys on a decode endpoint.
type prefixLRU struct {
	capacity int64
	used     int64
	ll       *list.List
	items    map[string]*list.Element
}

type lruEntry struct {
	key    string
	tokens int64
}

func newPrefixLRU(capacity int64) *prefixLRU {
	return &prefixLRU{
		capacity: capacity,
		ll:       list.New(),
		items:    make(map[string]*list.Element),
	}
}

func (c *prefixLRU) Get(key string) int64 {
	if elem, ok := c.items[key]; ok {
		return elem.Value.(*lruEntry).tokens
	}
	return 0
}

func (c *prefixLRU) Put(key string, tokens int64) {
	if key == "" || tokens <= 0 || tokens > c.capacity {
		return
	}
	if elem, ok := c.items[key]; ok {
		ent := elem.Value.(*lruEntry)
		c.used += tokens - ent.tokens
		ent.tokens = tokens
		c.ll.MoveToFront(elem)
	} else {
		elem := c.ll.PushFront(&lruEntry{key: key, tokens: tokens})
		c.items[key] = elem
		c.used += tokens
	}
	for c.used > c.capacity && c.ll.Len() > 0 {
		back := c.ll.Back()
		ent := back.Value.(*lruEntry)
		c.ll.Remove(back)
		delete(c.items, ent.key)
		c.used -= ent.tokens
	}
}

func (c *prefixLRU) Snapshot() map[string]int64 {
	out := make(map[string]int64, len(c.items))
	for k, elem := range c.items {
		out[k] = elem.Value.(*lruEntry).tokens
	}
	return out
}

type eventKind int

const (
	eventCompletion eventKind = iota
	eventTelemetry
	eventArrival
	eventSchedulerTick
)

type simEvent struct {
	at     time.Duration
	kind   eventKind
	seq    uint64
	reqIdx int
	reqID  string
	epID   evodp.EndpointID
}

type eventHeap []simEvent

func (h eventHeap) Len() int { return len(h) }
func (h eventHeap) Less(i, j int) bool {
	if h[i].at != h[j].at {
		return h[i].at < h[j].at
	}
	if h[i].kind != h[j].kind {
		return h[i].kind < h[j].kind
	}
	return h[i].seq < h[j].seq
}
func (h eventHeap) Swap(i, j int) { h[i], h[j] = h[j], h[i] }
func (h *eventHeap) Push(x any)   { *h = append(*h, x.(simEvent)) }
func (h *eventHeap) Pop() any {
	old := *h
	n := len(old)
	item := old[n-1]
	*h = old[:n-1]
	return item
}
