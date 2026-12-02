// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

// Package configurationcoordination exposes the supported client integration
// for changing configuration resources protected by Sandbox coordination.
package configurationcoordination

import (
	"context"
	"errors"
	"fmt"

	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxcoordination"
	w "github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxworkload"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// IsConflict reports a competing or mismatched coordination operation.
func IsConflict(err error) bool {
	return errors.Is(err, sandboxcoordination.ErrConflict)
}

// IsUnavailable reports an unavailable authority or an uncertain mutation
// outcome whose reservation must be retained for recovery.
func IsUnavailable(err error) bool {
	return errors.Is(err, sandboxcoordination.ErrUnavailable)
}

// Authority pins the coordination ConfigMap used by admission and all
// participating configuration writers.
type Authority struct {
	Namespace string
	Name      string
	UID       types.UID
}

// Client submits configuration updates and deletions through the existing
// durable reservation protocol. It does not create or discover an authority.
type Client struct {
	writer client.Client
	reader client.Reader
	store  sandboxcoordination.Store
}

// New constructs a coordinated configuration writer. reader must be an
// authoritative, uncached API reader; a controller-runtime direct client can
// be supplied as both writer and reader.
func New(writer client.Client, reader client.Reader, authority Authority) (*Client, error) {
	if writer == nil || reader == nil || len(validation.IsDNS1123Label(authority.Namespace)) != 0 ||
		len(validation.IsDNS1123Subdomain(authority.Name)) != 0 || !boundedIdentity(string(authority.UID), 128) {
		return nil, fmt.Errorf("configuration coordination requires a writer, authoritative reader, namespace, name, and exact authority UID")
	}
	return &Client{
		writer: writer,
		reader: reader,
		store: sandboxcoordination.Store{
			Client: writer, APIReader: reader, Namespace: authority.Namespace,
			Identity: w.ObjectIdentity{Name: authority.Name, UID: authority.UID},
		},
	}, nil
}

// Result tells what an update or a deletion did.
type Result struct {
	// Applied reports that the coordination confirmed that the write took
	// effect: it observed the outcome. An update or a deletion that returns
	// without an error always has it. With an error, it reports a write whose
	// outcome the coordination validated before it failed to release the
	// reservation: the reservation still requires recovery.
	Applied bool
	// Submitted reports that this call submitted the write, and that the API
	// server accepted it. That write took effect, also when the call then
	// fails to observe its outcome, for example the completion of a
	// deletion, or to release the reservation: with an error, Submitted
	// still reports it, and the reservation requires recovery. It is false
	// when the call found the same operation recorded by another caller,
	// which had already submitted it: the call only confirmed its outcome and
	// released the reservation, or failed to release it.
	Submitted bool
}

// TookEffect reports that the write took effect: the coordination confirmed
// it, or the API server accepted the write of this call.
func (r Result) TookEffect() bool {
	return r.Applied || r.Submitted
}

// Update reserves and submits one exact resource-version-conditional Update,
// then releases the reservation only after a definitive applied or superseded
// outcome. A superseded operation returns a conflict rather than claiming the
// desired content committed; an uncertain outcome retains its reservation.
func (c *Client) Update(ctx context.Context, before, after client.Object) error {
	_, err := c.UpdateWithResult(ctx, before, after)
	return err
}

// UpdateWithResult is Update, and also tells whether the write took effect,
// and whether this call submitted it or confirmed the write of another caller
// that had recorded the same update first.
func (c *Client) UpdateWithResult(ctx context.Context, before, after client.Object) (Result, error) {
	adapter, err := sandboxcoordination.NewKubernetesChangeAdapter(c.writer, c.reader, before, after)
	if err != nil {
		return Result{}, err
	}
	ticket, err := c.store.AcquireConfigurationChange(ctx, before, after)
	if err != nil {
		return Result{}, err
	}
	observed := &observedChangeAdapter{ChangeAdapter: adapter}
	if err := c.reconcileChange(ctx, ticket, observed); err != nil {
		return observed.failed(err), err
	}
	if observed.outcome != nil && observed.outcome.Superseded {
		return Result{}, fmt.Errorf("%w: configuration update was superseded before it committed", sandboxcoordination.ErrConflict)
	}
	return Result{Applied: true, Submitted: observed.submitted}, nil
}

// RecoverUpdate permits an exact Reserved retry to proceed through Update. A
// status-only resource-version change may safely release Reserved or Changing
// work only when an authoritative read proves the exact recorded before content
// on the same UID. Desired content at a superseding version proves the Changing
// update committed. No other outcome is released, submitted, or rebased.
func (c *Client) RecoverUpdate(ctx context.Context, before, after client.Object) error {
	_, err := c.RecoverUpdateWithResult(ctx, before, after)
	return err
}

// RecoverUpdateWithResult is RecoverUpdate, and also tells whether the
// recovery confirmed this call's update: an update of the same before into
// the same after, which another caller recorded and submitted, and which took
// effect. The caller then has nothing to write, and Result.Submitted is false.
// A recovery that confirmed it and then failed to release the reservation
// reports it with its error.
func (c *Client) RecoverUpdateWithResult(ctx context.Context, before, after client.Object) (Result, error) {
	ticket, found, err := c.store.ReadConfigurationUpdate(ctx, before)
	if err != nil || !found {
		return Result{}, err
	}
	if ticket.Change.Phase == sandboxcoordination.Reserved {
		// Only the original request may resume an unsubmitted operation. This
		// lookup neither acquires nor advances a reservation; the caller must
		// still validate its version preconditions before invoking Update.
		if ticket.Change.Before.UID == before.GetUID() && ticket.Change.Before.ResourceVersion == before.GetResourceVersion() &&
			ticket.Change.Before.Name == before.GetName() && ticket.Change.Before.Namespace == before.GetNamespace() {
			_, err := c.store.ReadConfigurationChange(ctx, before, after)
			return Result{}, err
		}
		// A status writer can advance only the resourceVersion after Reserve and
		// before BeginChange. Observe the exact before content first, then use
		// the journal's CAS transition to exclude a concurrent original submit.
		adapter, err := sandboxcoordination.NewKubernetesUpdateRecoveryAdapter(c.reader, ticket, before)
		if err != nil {
			return Result{}, err
		}
		outcome, err := adapter.ObserveChange(ctx, ticket)
		if err != nil || !outcome.Superseded {
			if err != nil {
				return Result{}, err
			}
			return Result{}, fmt.Errorf("%w: reserved configuration update did not remain at its exact before content", sandboxcoordination.ErrConflict)
		}
		ticket, err = c.store.BeginChange(ctx, ticket)
		if err != nil {
			return Result{}, err
		}
		adapter, err = sandboxcoordination.NewKubernetesUpdateRecoveryAdapter(c.reader, ticket, before)
		if err != nil {
			return Result{}, err
		}
		return Result{}, c.reconcileChange(ctx, ticket, adapter)
	}
	// The recorded update is this call's update when another caller recorded
	// the same before and after. The comparison reads nothing more, so a
	// recovery never releases this call's update without reporting it. A
	// recovery only observes it: nothing is written again.
	matching := sandboxcoordination.ConfigurationUpdateMatches(before, after, ticket.Change)
	adapter, err := sandboxcoordination.NewKubernetesUpdateRecoveryAdapter(c.reader, ticket, before)
	if err != nil {
		return Result{}, err
	}
	observed := &observedChangeAdapter{ChangeAdapter: adapter}
	err = c.reconcileChange(ctx, ticket, observed)
	switch {
	case !matching:
		return Result{}, err
	case err != nil:
		return Result{Applied: observed.failed(err).Applied}, err
	}
	return Result{Applied: observed.outcome != nil && observed.outcome.Applied}, nil
}

// Delete reserves and submits one exact UID/resourceVersion-conditional
// background Delete. An uncertain outcome deliberately retains the reservation.
// A deletion that a newer resourceVersion superseded before it committed
// returns a conflict rather than claiming that the object was deleted.
func (c *Client) Delete(ctx context.Context, before client.Object) error {
	_, err := c.DeleteWithResult(ctx, before)
	return err
}

// DeleteWithResult is Delete, and also tells whether the deletion took
// effect, and whether this call submitted it or confirmed the deletion of
// another caller that had recorded it first: when it recovers that deletion
// before it reserves its own, or when it finds the deletion recorded and
// submitted.
func (c *Client) DeleteWithResult(ctx context.Context, before client.Object) (Result, error) {
	completed, err := c.store.RecoverConfigurationDeletion(ctx, before)
	if err != nil {
		// The recovery can confirm the deletion of another caller and then
		// fail to release its reservation.
		if outcome, ok := unreleasedOutcome(err); ok && outcome.Applied && outcome.Before.UID == before.GetUID() {
			return Result{Applied: true}, err
		}
		return Result{}, err
	}
	if completed {
		return Result{Applied: true}, nil
	}
	adapter, err := sandboxcoordination.NewKubernetesDeleteAdapter(c.writer, c.reader, before)
	if err != nil {
		return Result{}, err
	}
	ticket, err := c.store.AcquireConfigurationDeletion(ctx, before)
	if err != nil {
		return Result{}, err
	}
	observed := &observedChangeAdapter{ChangeAdapter: adapter}
	if err := c.reconcileChange(ctx, ticket, observed); err != nil {
		return observed.failed(err), err
	}
	// A newer resourceVersion can supersede the Delete of another caller
	// whose reservation this call found. The reservation is then released,
	// and the object is still live.
	if observed.outcome != nil && observed.outcome.Superseded {
		return Result{}, fmt.Errorf("%w: configuration deletion was superseded before it committed", sandboxcoordination.ErrConflict)
	}
	return Result{Applied: true, Submitted: observed.submitted}, nil
}

func (coordinator *Client) reconcileChange(ctx context.Context, ticket sandboxcoordination.ChangeTicket, adapter sandboxcoordination.ChangeAdapter) error {
	ticket, err := coordinator.store.ReconcileChange(ctx, ticket, adapter)
	if err != nil && ticket.Change.Phase == sandboxcoordination.Changing {
		return fmt.Errorf("%w: recorded configuration operation requires recovery: %w", sandboxcoordination.ErrUnavailable, err)
	}
	return err
}

type observedChangeAdapter struct {
	sandboxcoordination.ChangeAdapter
	outcome *sandboxcoordination.ChangeOutcome
	// submitted: this call's write was accepted. ReconcileChange submits
	// only a reserved operation whose submission intent this call recorded,
	// never one that another caller already began.
	submitted bool
}

func (a *observedChangeAdapter) Submit(ctx context.Context, ticket sandboxcoordination.ChangeTicket, guard func(context.Context) error) error {
	err := a.ChangeAdapter.Submit(ctx, ticket, guard)
	a.submitted = err == nil
	return err
}

func (a *observedChangeAdapter) ObserveChange(ctx context.Context, ticket sandboxcoordination.ChangeTicket) (*sandboxcoordination.ChangeOutcome, error) {
	outcome, err := a.ChangeAdapter.ObserveChange(ctx, ticket)
	if err == nil {
		a.outcome = outcome
	}
	return outcome, err
}

// failed is the Result of a reconciliation that failed with err. The write of
// this call that the API server accepted took effect, also when observing its
// outcome or releasing the reservation failed afterwards. A write whose
// outcome the coordination validated as applied before it failed to release
// the reservation took effect, submitted by this call or not. Any other
// failure confirmed nothing.
func (a *observedChangeAdapter) failed(err error) Result {
	outcome, ok := unreleasedOutcome(err)
	return Result{Applied: ok && outcome.Applied, Submitted: a.submitted}
}

// unreleasedOutcome returns the outcome that the coordination validated before
// it failed to release the reservation, when err reports such a failure.
func unreleasedOutcome(err error) (sandboxcoordination.ChangeOutcome, bool) {
	var unreleased *sandboxcoordination.UnreleasedChangeError
	if errors.As(err, &unreleased) {
		return unreleased.Outcome, true
	}
	return sandboxcoordination.ChangeOutcome{}, false
}

func boundedIdentity(value string, limit int) bool {
	if len(value) == 0 || len(value) > limit {
		return false
	}
	for _, c := range value {
		if c < '!' || c > '~' {
			return false
		}
	}
	return true
}
