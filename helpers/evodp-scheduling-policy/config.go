// Copyright The llm-d Authors.
// SPDX-License-Identifier: Apache-2.0

// Package evodp implements a reference capacity- and prefix-aware decode
// scheduling policy inspired by EvoDP (arXiv:2612.26085) for llm-d#3409.
package evodp

import "time"

// Config configures the EvoDP scheduling policy.
//
// Enabled defaults to false in DefaultConfig so the policy is strictly opt-in.
// When Enabled is false, Scheduler falls back to plain token-count balancing
// across all registered endpoints without capacity gating or prefix affinity.
type Config struct {
	// Enabled activates the EvoDP policy. When false, Scheduler uses plain
	// token-count balancing.
	Enabled bool

	// ReportTTL is the maximum age of an endpoint capacity report before it is
	// treated as stale.
	ReportTTL time.Duration

	// StaleCapacityScale multiplies reported free KV capacity for endpoints
	// whose latest report is older than ReportTTL. Must be in [0, 1].
	// Setting 0 blocks admission to stale endpoints until refreshed.
	StaleCapacityScale float64

	// StalePenalty is subtracted from the candidate score of endpoints with
	// stale reports so fresh endpoints are preferred when both pass admission.
	StalePenalty float64

	// ReservationTTL is the lifetime of an in-flight token reservation if it is
	// neither released via Release nor acknowledged via EndpointReport.
	ReservationTTL time.Duration

	// MaxPreferredEndpoints (K) caps the number of prefix-affine preferred
	// endpoints considered for a non-aged request with a cached prefix.
	MaxPreferredEndpoints int

	// SpillAgeThreshold is how long a queued request waits before it may spill
	// beyond its preferred endpoints to any endpoint passing admission.
	SpillAgeThreshold time.Duration

	// HeadProtectionAgeThreshold is how long the oldest waiting request (queue
	// head) waits before its target endpoint's headroom is protected against
	// younger requests. Defaults to 100ms in DefaultConfig; setting 0 protects
	// the queue head immediately upon enqueue.
	HeadProtectionAgeThreshold time.Duration

	// Scoring weights combine prefix locality (higher is better) against
	// multi-resource load terms (lower is better):
	//   score = LocalityWeight*locality
	//         - KVUtilWeight*kvUtil
	//         - QueueDepthWeight*queueNorm
	//         - InFlightWeight*inFlightNorm
	//         - stalePenalty
	LocalityWeight   float64
	KVUtilWeight     float64
	QueueDepthWeight float64
	InFlightWeight   float64

	// QueueDepthNormScale controls smooth normalization of endpoint queue depth:
	// queueNorm = queueDepth / (queueDepth + QueueDepthNormScale).
	QueueDepthNormScale float64
}

// DefaultConfig returns sensible defaults with Enabled set to false (opt-in).
func DefaultConfig() Config {
	return Config{
		Enabled:                    false,
		ReportTTL:                  5 * time.Second,
		StaleCapacityScale:         0.5,
		StalePenalty:               0.25,
		ReservationTTL:             30 * time.Second,
		MaxPreferredEndpoints:      2,
		SpillAgeThreshold:          100 * time.Millisecond,
		HeadProtectionAgeThreshold: 100 * time.Millisecond,
		LocalityWeight:             0.50,
		KVUtilWeight:               0.25,
		QueueDepthWeight:           0.15,
		InFlightWeight:             0.10,
		QueueDepthNormScale:        4.0,
	}
}

func (c Config) normalized() Config {
	def := DefaultConfig()
	if c.ReportTTL <= 0 {
		c.ReportTTL = def.ReportTTL
	}
	if c.StaleCapacityScale < 0 {
		c.StaleCapacityScale = 0
	} else if c.StaleCapacityScale > 1 {
		c.StaleCapacityScale = 1
	}
	if c.StalePenalty < 0 {
		c.StalePenalty = 0
	}
	if c.ReservationTTL <= 0 {
		c.ReservationTTL = def.ReservationTTL
	}
	if c.MaxPreferredEndpoints <= 0 {
		c.MaxPreferredEndpoints = def.MaxPreferredEndpoints
	}
	if c.SpillAgeThreshold < 0 {
		c.SpillAgeThreshold = 0
	}
	if c.HeadProtectionAgeThreshold < 0 {
		c.HeadProtectionAgeThreshold = 0
	}
	if c.QueueDepthNormScale <= 0 {
		c.QueueDepthNormScale = def.QueueDepthNormScale
	}
	return c
}
