// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import stderrors "errors"

// The fields of the Portal API request whose values an Agent create or update
// writes to Secrets of the Agent before it writes the Agent.
const (
	FieldGatewayToken     = "gatewayToken"
	FieldTailscaleAuthKey = "tailscaleAuthKey"
)

// AppliedError is the error of a step that failed after writes of the request
// took effect, so that the answer is an error although something changed: the
// read that follows a confirmed coordinated update, the namespace binding of an
// Agent that was created, the update of an Agent that follows the writes of its
// Secrets, or the check that follows a saved registry credential. The answer
// keeps the error. The audit line of the request records what took effect.
type AppliedError struct {
	Err error
	// Fields names the request fields whose writes took effect, when only
	// part of the change did. It is empty when the write of the function that
	// returned the error took effect.
	Fields []string
}

func (e *AppliedError) Error() string { return e.Err.Error() }

func (e *AppliedError) Unwrap() error { return e.Err }

// Applied reports what err says took effect before the step that failed: the
// fields whose writes took effect, or none when the write of the function that
// returned err took effect. ok is false for an error that says nothing took
// effect, or leaves it unknown, as an uncertain coordinated write does.
func Applied(err error) (fields []string, ok bool) {
	var applied *AppliedError
	if !stderrors.As(err, &applied) {
		return nil, false
	}
	return applied.Fields, true
}

// appliedIn returns err, as an AppliedError that names the fields when some
// of the request's writes took effect before it.
func appliedIn(err error, fields []string) error {
	if len(fields) == 0 {
		return err
	}
	return &AppliedError{Err: err, Fields: fields}
}
