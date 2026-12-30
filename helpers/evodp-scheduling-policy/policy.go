// Copyright The llm-d Authors.
// SPDX-License-Identifier: Apache-2.0

package evodp

import (
	"math"
	"sort"
	"sync"
	"time"
)

const scoreTieEpsilon = 1e-9

// Option configures a Scheduler instance.
type Option func(*Scheduler)

// WithClock overrides the time source used for staleness, reservation expiry,
// request aging, and timestamps. Useful for deterministic tests and simulation.
func WithClock(clock func() time.Time) Option {
	return func(s *Scheduler) {
		if clock != nil {
			s.clock = clock
		}
	}
}

// Scheduler implements the EvoDP capacity- and prefix-aware decode scheduling
// policy, plus a plain token-count balancing fallback when Config.Enabled is
// false. All exported methods are safe for concurrent use.
type Scheduler struct {
	mu    sync.Mutex
	cfg   Config
	clock func() time.Time

	endpoints    map[EndpointID]*endpointState
	reservations map[string]*reservation
	reservedByEP map[EndpointID]int64
	queue        []*queuedRequest
	queuedIDs    map[string]struct{}
	nextSeq      uint64
}

// NewScheduler creates a new Scheduler with the given configuration and options.
func NewScheduler(cfg Config, opts ...Option) *Scheduler {
	s := &Scheduler{
		cfg:          cfg.normalized(),
		clock:        time.Now,
		endpoints:    make(map[EndpointID]*endpointState),
		reservations: make(map[string]*reservation),
		reservedByEP: make(map[EndpointID]int64),
		queuedIDs:    make(map[string]struct{}),
	}
	for _, opt := range opts {
		if opt != nil {
			opt(s)
		}
	}
	return s
}

// Config returns the normalized configuration of the scheduler.
func (s *Scheduler) Config() Config {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.cfg
}

// UpdateEndpoint ingests an asynchronous capacity and load report for an
// endpoint. Reports older than the endpoint's most recent report are ignored.
// Any AccountedRequestIDs in the report have their in-flight reservations
// released atomically.
func (s *Scheduler) UpdateEndpoint(report EndpointReport) {
	if report.EndpointID == "" {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()

	now := s.clock()
	if report.ReportedAt.IsZero() {
		report.ReportedAt = now
	}
	if report.TotalKVTokens < 0 {
		report.TotalKVTokens = 0
	}
	if report.UsedKVTokens < 0 {
		report.UsedKVTokens = 0
	}
	if report.QueueDepth < 0 {
		report.QueueDepth = 0
	}
	if report.InFlightTokens < 0 {
		report.InFlightTokens = 0
	}

	ep, exists := s.endpoints[report.EndpointID]
	if !exists {
		ep = &endpointState{
			report:   report,
			prefixes: make(map[string]int64),
		}
		s.endpoints[report.EndpointID] = ep
	} else {
		if report.ReportedAt.Before(ep.report.ReportedAt) {
			return
		}
		ep.report = report
	}

	for _, reqID := range report.AccountedRequestIDs {
		s.releaseLocked(reqID)
	}
}

// RemoveEndpoint removes an endpoint along with its cached prefix metadata and
// outstanding reservations.
func (s *Scheduler) RemoveEndpoint(id EndpointID) {
	s.mu.Lock()
	defer s.mu.Unlock()

	delete(s.endpoints, id)
	delete(s.reservedByEP, id)
	for reqID, res := range s.reservations {
		if res.endpointID == id {
			delete(s.reservations, reqID)
		}
	}
}

// UpdatePrefixCache updates the cached prefix token count for (id, prefixKey).
// A non-positive cachedTokens value removes the prefix entry for that endpoint.
// If the endpoint is not yet registered, the call is a no-op.
func (s *Scheduler) UpdatePrefixCache(id EndpointID, prefixKey string, cachedTokens int64) {
	if id == "" || prefixKey == "" {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()

	ep, ok := s.endpoints[id]
	if !ok {
		return
	}
	if cachedTokens <= 0 {
		delete(ep.prefixes, prefixKey)
		return
	}
	ep.prefixes[prefixKey] = cachedTokens
}

// ReplaceEndpointPrefixes atomically replaces the entire cached prefix map for
// an endpoint.
func (s *Scheduler) ReplaceEndpointPrefixes(id EndpointID, prefixes map[string]int64) {
	if id == "" {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()

	ep, ok := s.endpoints[id]
	if !ok {
		return
	}
	next := make(map[string]int64, len(prefixes))
	for k, v := range prefixes {
		if k != "" && v > 0 {
			next[k] = v
		}
	}
	ep.prefixes = next
}

// Enqueue adds a request to the scheduler's waiting queue ordered by
// (EnqueuedAt, arrival sequence). Call Schedule to evaluate and admit waiting
// requests.
func (s *Scheduler) Enqueue(req Request) error {
	if req.ID == "" {
		return ErrEmptyRequestID
	}
	if req.PrefixTokens < 0 || req.EstimatedKVTokens < 0 {
		return ErrNegativeTokens
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	now := s.clock()
	s.pruneExpiredReservationsLocked(now)

	if _, exists := s.queuedIDs[req.ID]; exists {
		return ErrDuplicateRequestID
	}
	if _, exists := s.reservations[req.ID]; exists {
		return ErrDuplicateRequestID
	}

	if req.EnqueuedAt.IsZero() {
		req.EnqueuedAt = now
	}
	s.nextSeq++
	entry := &queuedRequest{req: req, seq: s.nextSeq}
	s.queue = append(s.queue, entry)
	// Maintain (EnqueuedAt ASC, seq ASC) ordering so queue[0] is always oldest.
	for i := len(s.queue) - 1; i > 0; i-- {
		if entryBefore(s.queue[i], s.queue[i-1]) {
			s.queue[i], s.queue[i-1] = s.queue[i-1], s.queue[i]
		} else {
			break
		}
	}
	s.queuedIDs[req.ID] = struct{}{}
	return nil
}

// Cancel removes a waiting request from the queue. Returns true if found.
func (s *Scheduler) Cancel(requestID string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()

	if _, ok := s.queuedIDs[requestID]; !ok {
		return false
	}
	delete(s.queuedIDs, requestID)
	for i, qr := range s.queue {
		if qr.req.ID == requestID {
			s.queue = append(s.queue[:i], s.queue[i+1:]...)
			return true
		}
	}
	return false
}

// Release releases the in-flight reservation held by requestID, typically invoked
// on request completion. Safe to call multiple times or for unknown IDs.
func (s *Scheduler) Release(requestID string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.releaseLocked(requestID)
}

func (s *Scheduler) releaseLocked(requestID string) {
	res, ok := s.reservations[requestID]
	if !ok {
		return
	}
	delete(s.reservations, requestID)
	s.reservedByEP[res.endpointID] -= res.tokens
	if s.reservedByEP[res.endpointID] <= 0 {
		delete(s.reservedByEP, res.endpointID)
	}
}

// QueueLen returns the number of requests currently waiting in the queue.
func (s *Scheduler) QueueLen() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.queue)
}

// ReservedTokens returns the active (non-expired) reserved KV tokens for epID.
func (s *Scheduler) ReservedTokens(epID EndpointID) int64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.pruneExpiredReservationsLocked(s.clock())
	return s.reservedByEP[epID]
}

// EffectiveFreeTokens returns the conservative free KV capacity of epID after
// applying staleness discounting and subtracting active in-flight reservations.
func (s *Scheduler) EffectiveFreeTokens(epID EndpointID) int64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := s.clock()
	s.pruneExpiredReservationsLocked(now)
	ep, ok := s.endpoints[epID]
	if !ok {
		return 0
	}
	free, _ := s.effectiveFreeLocked(ep, now)
	return free
}

// PreferredEndpoints returns up to Config.MaxPreferredEndpoints endpoint IDs
// holding the largest cached-prefix overlap for prefixKey, ordered by overlap
// descending and EndpointID ascending.
func (s *Scheduler) PreferredEndpoints(prefixKey string) []EndpointID {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.preferredEndpointsLocked(prefixKey)
}

// Admit attempts to admit a single request immediately without enqueueing it.
// When Config.Enabled is false, plain token-count balancing is used.
// When Config.Enabled is true and requests are already waiting in the queue,
// queue-head protection prevents req from consuming capacity that would block
// the waiting head.
func (s *Scheduler) Admit(req Request) (Decision, bool) {
	if req.ID == "" || req.PrefixTokens < 0 || req.EstimatedKVTokens < 0 {
		return Decision{}, false
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	now := s.clock()
	s.pruneExpiredReservationsLocked(now)

	if _, exists := s.reservations[req.ID]; exists {
		return Decision{}, false
	}
	if _, exists := s.queuedIDs[req.ID]; exists {
		return Decision{}, false
	}
	if req.EnqueuedAt.IsZero() {
		req.EnqueuedAt = now
	}

	if !s.cfg.Enabled {
		return s.admitFallbackLocked(req, now)
	}

	var head *Request
	if len(s.queue) > 0 {
		h := s.queue[0].req
		head = &h
	}
	return s.tryAdmitEvodpLocked(req, now, head)
}

// Schedule evaluates queued requests in oldest-first order, admitting every
// request that passes policy rules and returning their decisions in admission
// order. Unadmitted requests remain in the queue.
func (s *Scheduler) Schedule() []Decision {
	s.mu.Lock()
	defer s.mu.Unlock()

	now := s.clock()
	s.pruneExpiredReservationsLocked(now)

	if len(s.queue) == 0 || len(s.endpoints) == 0 {
		return nil
	}

	var decisions []Decision

	if !s.cfg.Enabled {
		remaining := s.queue[:0]
		for _, qr := range s.queue {
			dec, ok := s.admitFallbackLocked(qr.req, now)
			if ok {
				delete(s.queuedIDs, qr.req.ID)
				decisions = append(decisions, dec)
			} else {
				remaining = append(remaining, qr)
			}
		}
		s.queue = remaining
		return decisions
	}

	// Evaluate from oldest to youngest. Whenever queue[0] is admitted, the next
	// element becomes the new head and is evaluated without head-blocking
	// constraints. Once queue[0] cannot be admitted, it remains the protected
	// queue head for all younger requests in this pass.
	i := 0
	for i < len(s.queue) {
		qr := s.queue[i]
		var head *Request
		if i > 0 {
			h := s.queue[0].req
			head = &h
		}
		dec, ok := s.tryAdmitEvodpLocked(qr.req, now, head)
		if ok {
			delete(s.queuedIDs, qr.req.ID)
			s.queue = append(s.queue[:i], s.queue[i+1:]...)
			decisions = append(decisions, dec)
			continue
		}
		i++
	}

	return decisions
}

// admitFallbackLocked implements plain token-count balancing when Config.Enabled
// is false: choose the registered endpoint with the smallest token load
// (UsedKVTokens + InFlightTokens + active reservations), breaking ties by
// EndpointID ascending. No capacity gate or prefix restriction is applied.
func (s *Scheduler) admitFallbackLocked(req Request, now time.Time) (Decision, bool) {
	if len(s.endpoints) == 0 {
		return Decision{}, false
	}

	var bestID EndpointID
	var bestLoad int64
	first := true

	for id, ep := range s.endpoints {
		load := ep.report.UsedKVTokens + ep.report.InFlightTokens + s.reservedByEP[id]
		if first || load < bestLoad || (load == bestLoad && id < bestID) {
			bestID = id
			bestLoad = load
			first = false
		}
	}

	s.addReservationLocked(req, bestID, now)
	return Decision{
		RequestID:          req.ID,
		EndpointID:         bestID,
		UsedFallback:       true,
		CachedPrefixTokens: s.cachedOverlapLocked(bestID, req.PrefixKey, req.PrefixTokens),
		AdmittedAt:         now,
	}, true
}

// tryAdmitEvodpLocked attempts to place req according to capacity-gated
// admission, bounded prefix affinity, aged spill, and queue-head protection.
// When head != nil, req is younger than head and must respect head protection.
func (s *Scheduler) tryAdmitEvodpLocked(req Request, now time.Time, head *Request) (Decision, bool) {
	if len(s.endpoints) == 0 {
		return Decision{}, false
	}

	preferred := s.preferredEndpointsLocked(req.PrefixKey)
	preferredSet := make(map[EndpointID]struct{}, len(preferred))
	for _, id := range preferred {
		preferredSet[id] = struct{}{}
	}

	age := now.Sub(req.EnqueuedAt)
	if age < 0 {
		age = 0
	}
	canSpill := age >= s.cfg.SpillAgeThreshold

	// Build candidate list:
	// - If preferred endpoints exist and the request has not reached the spill
	//   age threshold, confine candidates to the bounded top-K preferred set.
	// - If the request has aged past SpillAgeThreshold, or if no endpoint caches
	//   this prefix (cold prefix), all registered endpoints are eligible.
	var candidates []EndpointID
	if len(preferred) > 0 && !canSpill {
		candidates = preferred
	} else {
		candidates = s.sortedEndpointIDsLocked()
	}

	// Compute queue-head protection constraints when a waiting head exists.
	var protectedTarget EndpointID
	headAdmissible := make(map[EndpointID]bool)
	if head != nil {
		protectedTarget, headAdmissible = s.headProtectionLocked(*head, now)
	}

	var bestID EndpointID
	var bestScore float64
	found := false

	for _, id := range candidates {
		ep := s.endpoints[id]
		if ep == nil || ep.report.TotalKVTokens <= 0 {
			continue
		}

		free, stale := s.effectiveFreeLocked(ep, now)
		if free < req.EstimatedKVTokens {
			continue
		}

		// Queue-head protection check:
		// 1. If the head is currently admissible on id (possible in direct Admit
		//    calls while a queue exists) and admitting req would leave less than
		//    head.EstimatedKVTokens free on id, do not steal id's headroom.
		// 2. If the head is aged past HeadProtectionAgeThreshold and waiting for
		//    capacity to drain on protectedTarget, do not allow a younger request
		//    to consume capacity on protectedTarget if remaining free capacity
		//    would be less than head.EstimatedKVTokens.
		if head != nil {
			remAfter := free - req.EstimatedKVTokens
			if headAdmissible[id] && remAfter < head.EstimatedKVTokens {
				continue
			}
			if protectedTarget != "" && id == protectedTarget && remAfter < head.EstimatedKVTokens {
				continue
			}
		}

		score := s.scoreCandidateLocked(ep, req, stale)
		if !found ||
			score > bestScore+scoreTieEpsilon ||
			(math.Abs(score-bestScore) <= scoreTieEpsilon && id < bestID) {
			bestID = id
			bestScore = score
			found = true
		}
	}

	if !found {
		return Decision{}, false
	}

	_, isPreferred := preferredSet[bestID]
	spilled := len(preferred) > 0 && !isPreferred

	s.addReservationLocked(req, bestID, now)
	return Decision{
		RequestID:          req.ID,
		EndpointID:         bestID,
		UsedFallback:       false,
		Spilled:            spilled,
		Score:              bestScore,
		CachedPrefixTokens: s.cachedOverlapLocked(bestID, req.PrefixKey, req.PrefixTokens),
		AdmittedAt:         now,
	}, true
}

// headProtectionLocked returns:
//   - protectedTarget: the endpoint whose headroom is reserved for an aged head
//     waiting for capacity to drain (empty if head is not aged or no endpoint
//     has sufficient total capacity).
//   - admissible: set of endpoints where head can currently be admitted.
func (s *Scheduler) headProtectionLocked(head Request, now time.Time) (EndpointID, map[EndpointID]bool) {
	admissible := make(map[EndpointID]bool)
	headPreferred := s.preferredEndpointsLocked(head.PrefixKey)
	headAge := now.Sub(head.EnqueuedAt)
	if headAge < 0 {
		headAge = 0
	}
	headCanSpill := headAge >= s.cfg.SpillAgeThreshold

	var headEligible []EndpointID
	if len(headPreferred) > 0 && !headCanSpill {
		headEligible = headPreferred
	} else {
		headEligible = s.sortedEndpointIDsLocked()
	}

	for _, id := range headEligible {
		ep := s.endpoints[id]
		if ep == nil || ep.report.TotalKVTokens < head.EstimatedKVTokens || ep.report.TotalKVTokens <= 0 {
			continue
		}
		free, _ := s.effectiveFreeLocked(ep, now)
		if free >= head.EstimatedKVTokens {
			admissible[id] = true
		}
	}

	if headAge < s.cfg.HeadProtectionAgeThreshold {
		return "", admissible
	}

	// Choose the eligible endpoint closest to fitting head (highest effective
	// free capacity, tie-broken by highest cached overlap for head, then lowest
	// EndpointID). Protecting a single target endpoint prevents starvation of an
	// aged large head while remaining work-conserving on all other endpoints.
	var target EndpointID
	var bestFree int64
	var bestOverlap int64
	found := false

	for _, id := range headEligible {
		ep := s.endpoints[id]
		if ep == nil || ep.report.TotalKVTokens < head.EstimatedKVTokens || ep.report.TotalKVTokens <= 0 {
			continue
		}
		free, _ := s.effectiveFreeLocked(ep, now)
		overlap := s.cachedOverlapLocked(id, head.PrefixKey, head.PrefixTokens)
		if !found ||
			free > bestFree ||
			(free == bestFree && overlap > bestOverlap) ||
			(free == bestFree && overlap == bestOverlap && id < target) {
			target = id
			bestFree = free
			bestOverlap = overlap
			found = true
		}
	}

	return target, admissible
}

func (s *Scheduler) effectiveFreeLocked(ep *endpointState, now time.Time) (int64, bool) {
	reportedFree := ep.report.TotalKVTokens - ep.report.UsedKVTokens
	if reportedFree < 0 {
		reportedFree = 0
	}

	stale := now.Sub(ep.report.ReportedAt) > s.cfg.ReportTTL
	if stale {
		reportedFree = int64(math.Floor(float64(reportedFree) * s.cfg.StaleCapacityScale))
	}

	reserved := s.reservedByEP[ep.report.EndpointID]
	free := reportedFree - reserved
	if free < 0 {
		free = 0
	}
	return free, stale
}

func (s *Scheduler) scoreCandidateLocked(ep *endpointState, req Request, stale bool) float64 {
	id := ep.report.EndpointID
	total := float64(ep.report.TotalKVTokens)
	if total <= 0 {
		return -math.MaxFloat64
	}

	var locality float64
	if req.PrefixTokens > 0 && req.PrefixKey != "" {
		overlap := s.cachedOverlapLocked(id, req.PrefixKey, req.PrefixTokens)
		locality = clamp01(float64(overlap) / float64(req.PrefixTokens))
	}

	reserved := s.reservedByEP[id]
	kvUtil := clamp01(float64(ep.report.UsedKVTokens+reserved) / total)
	queueNorm := float64(ep.report.QueueDepth) / (float64(ep.report.QueueDepth) + s.cfg.QueueDepthNormScale)
	inFlightNorm := clamp01(float64(ep.report.InFlightTokens+reserved) / total)

	score := s.cfg.LocalityWeight*locality -
		s.cfg.KVUtilWeight*kvUtil -
		s.cfg.QueueDepthWeight*queueNorm -
		s.cfg.InFlightWeight*inFlightNorm
	if stale {
		score -= s.cfg.StalePenalty
	}
	return score
}

func (s *Scheduler) preferredEndpointsLocked(prefixKey string) []EndpointID {
	if prefixKey == "" || len(s.endpoints) == 0 {
		return nil
	}

	type epOverlap struct {
		id      EndpointID
		overlap int64
	}
	var matches []epOverlap
	for id, ep := range s.endpoints {
		if ep.report.TotalKVTokens <= 0 {
			continue
		}
		if ov := ep.prefixes[prefixKey]; ov > 0 {
			matches = append(matches, epOverlap{id: id, overlap: ov})
		}
	}
	if len(matches) == 0 {
		return nil
	}

	sort.Slice(matches, func(i, j int) bool {
		if matches[i].overlap != matches[j].overlap {
			return matches[i].overlap > matches[j].overlap
		}
		return matches[i].id < matches[j].id
	})

	limit := s.cfg.MaxPreferredEndpoints
	if limit > len(matches) {
		limit = len(matches)
	}
	out := make([]EndpointID, limit)
	for i := 0; i < limit; i++ {
		out[i] = matches[i].id
	}
	return out
}

func (s *Scheduler) cachedOverlapLocked(id EndpointID, prefixKey string, prefixTokens int64) int64 {
	if prefixKey == "" {
		return 0
	}
	ep, ok := s.endpoints[id]
	if !ok {
		return 0
	}
	ov := ep.prefixes[prefixKey]
	if prefixTokens > 0 && ov > prefixTokens {
		return prefixTokens
	}
	return ov
}

func (s *Scheduler) sortedEndpointIDsLocked() []EndpointID {
	ids := make([]EndpointID, 0, len(s.endpoints))
	for id := range s.endpoints {
		ids = append(ids, id)
	}
	sort.Slice(ids, func(i, j int) bool { return ids[i] < ids[j] })
	return ids
}

func (s *Scheduler) addReservationLocked(req Request, epID EndpointID, now time.Time) {
	if req.EstimatedKVTokens <= 0 {
		return
	}
	res := &reservation{
		requestID:  req.ID,
		endpointID: epID,
		tokens:     req.EstimatedKVTokens,
		createdAt:  now,
		expiresAt:  now.Add(s.cfg.ReservationTTL),
	}
	s.reservations[req.ID] = res
	s.reservedByEP[epID] += req.EstimatedKVTokens
}

func (s *Scheduler) pruneExpiredReservationsLocked(now time.Time) {
	for reqID, res := range s.reservations {
		if !now.Before(res.expiresAt) {
			delete(s.reservations, reqID)
			s.reservedByEP[res.endpointID] -= res.tokens
			if s.reservedByEP[res.endpointID] <= 0 {
				delete(s.reservedByEP, res.endpointID)
			}
		}
	}
}

func entryBefore(a, b *queuedRequest) bool {
	if !a.req.EnqueuedAt.Equal(b.req.EnqueuedAt) {
		return a.req.EnqueuedAt.Before(b.req.EnqueuedAt)
	}
	return a.seq < b.seq
}

func clamp01(v float64) float64 {
	if v < 0 {
		return 0
	}
	if v > 1 {
		return 1
	}
	return v
}
