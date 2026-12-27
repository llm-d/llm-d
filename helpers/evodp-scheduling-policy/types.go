// Copyright The llm-d Authors.
// SPDX-License-Identifier: Apache-2.0

package evodp

import (
	"errors"
	"time"
)

// EndpointID uniquely identifies a decode endpoint.
type EndpointID string

// Common sentinel errors returned by Scheduler operations.
var (
	ErrEmptyRequestID     = errors.New("evodp: request ID must be non-empty")
	ErrNegativeTokens     = errors.New("evodp: token counts must be non-negative")
	ErrDuplicateRequestID = errors.New("evodp: request ID already queued or reserved")
)

// EndpointReport is an asynchronous capacity and load snapshot reported by a
// decode endpoint.
type EndpointReport struct {
	EndpointID     EndpointID
	TotalKVTokens  int64
	UsedKVTokens   int64
	QueueDepth     int
	InFlightTokens int64
	ReportedAt     time.Time

	// AccountedRequestIDs optionally lists admitted request IDs whose KV
	// footprint is already reflected in UsedKVTokens. Matching active
	// reservations are released atomically when the report is ingested.
	AccountedRequestIDs []string
}

// Request describes a decode request awaiting scheduling.
type Request struct {
	ID                string
	PrefixKey         string
	PrefixTokens      int64
	EstimatedKVTokens int64

	// EnqueuedAt records when the request entered the scheduler queue.
	// If zero, Scheduler populates it from its clock on Enqueue or Admit.
	EnqueuedAt time.Time
}

// Decision records a completed scheduling placement for a request.
type Decision struct {
	RequestID          string
	EndpointID         EndpointID
	UsedFallback       bool
	Spilled            bool
	Score              float64
	CachedPrefixTokens int64
	AdmittedAt         time.Time
}

type endpointState struct {
	report   EndpointReport
	prefixes map[string]int64
}

type reservation struct {
	requestID  string
	endpointID EndpointID
	tokens     int64
	createdAt  time.Time
	expiresAt  time.Time
}

type queuedRequest struct {
	req Request
	seq uint64
}
