// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxadmission

import (
	"context"
	"fmt"
	"reflect"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandbox"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxplatform"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxpolicy"
	"sigs.k8s.io/controller-runtime/pkg/webhook/admission"
)

type nativePolicyGrantCheck struct {
	policy *api.AgentPolicy
	kind   api.SandboxType
	pool   string
}

// Snapshot state belongs to one request. Cleanup and unrelated legacy requests
// never consult the platform source; policy compatibility checks load it lazily.
func (h *Handler) withPlatformSnapshot(ctx context.Context, request admission.Request,
	handle func(*Handler, context.Context, admission.Request) admission.Response,
) admission.Response {
	current := *h
	current.platformSnapshot = nil
	current.nativeGrantChecks = nil
	ctx, cancel := context.WithTimeout(ctx, h.requestTimeout)
	defer cancel()
	response := handle(&current, ctx, request)
	if !response.Allowed || current.platformSnapshot == nil {
		return response
	}
	if err := current.verifyPlatformSnapshot(ctx); err != nil {
		return dependencyError(ctx, err)
	}
	return response
}

func (h *Handler) platformRegistry(ctx context.Context) (sandbox.Registry, error) {
	if h.platformSource == nil {
		return sandbox.Registry{Types: h.registrations, Pools: h.pools}, ctx.Err()
	}
	if h.platformSnapshot == nil {
		snapshot, err := h.platformSource.Snapshot(ctx)
		if err != nil {
			return sandbox.Registry{}, err
		}
		if err := sandboxplatform.CheckFreshness(snapshot.ObservedAt, time.Now(), 0); err != nil {
			return sandbox.Registry{}, err
		}
		h.platformSnapshot = &snapshot
	}
	return h.platformSnapshot.Registry(), ctx.Err()
}

func (h *Handler) checkTeamExecutionProfiles(ctx context.Context, spec api.TeamSpec, resources sandbox.Resources, registry sandbox.Registry) error {
	for _, name := range spec.SandboxRefs {
		box := resources.Sandboxes[name]
		if box == nil {
			return fmt.Errorf("referenced Sandbox %q is missing", name)
		}
		selected, errs := sandbox.NormalizeSandbox(box.Spec)
		if len(errs) != 0 {
			return errs.ToAggregate()
		}
		lookup := registry.Lookup(selected.Type, selected.Pool)
		if !lookup.Found || lookup.TypeMismatch {
			return fmt.Errorf("referenced Sandbox %q runtime or pool is not registered", name)
		}
		if err := sandbox.CheckExecutionProfile(lookup.Registration.Capabilities, h.config.NativeExecution); err != nil {
			return err
		}
		if err := h.checkNativePolicyBinding(ctx, selected.Type, selected.Pool, resources.AgentPolicies[spec.AgentPolicyRef],
			lookup.Registration.Capabilities); err != nil {
			return err
		}
	}
	return nil
}

func (h *Handler) checkNativePolicyBinding(ctx context.Context, kind api.SandboxType, pool string, policy *api.AgentPolicy, capabilities sandbox.Capabilities) error {
	if capabilities.Profile != sandbox.ProfileNativeSingleStart {
		return nil
	}
	if policy == nil {
		return fmt.Errorf("native policy validation requires the selected AgentPolicy")
	}
	// Admission preserves its established scope: native topology and grant
	// validation is required only for these controls. Compatibility reporting
	// deliberately evaluates the broader persisted policy surface.
	if len(policy.Spec.Network.BlockedCIDRs) == 0 && len(policy.Spec.Network.BlockedPorts) == 0 &&
		len(policy.Spec.Network.AllowedInternalCIDRs) == 0 && policy.Spec.KubernetesAccess == nil {
		return nil
	}
	if h.platformSnapshot == nil {
		return fmt.Errorf("%w: native policy controls require a current platform topology and approvals", sandboxpolicy.ErrUnavailable)
	}
	platform, ok := h.platformSnapshot.PlatformFor(kind, pool)
	if !ok {
		return fmt.Errorf("%w: the selected native network platform is missing", sandboxpolicy.ErrUnavailable)
	}
	if err := sandboxpolicy.ValidateNativeTeamPolicyBinding(ctx, policy, capabilities, platform, h.reader, h.config.NativeExecution); err != nil {
		return err
	}
	if policy.Spec.KubernetesAccess != nil {
		h.nativeGrantChecks = append(h.nativeGrantChecks, nativePolicyGrantCheck{policy: policy.DeepCopy(), kind: kind, pool: pool})
	}
	return ctx.Err()
}

func (h *Handler) verifyPlatformSnapshot(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	previous := *h.platformSnapshot
	if err := sandboxplatform.CheckFreshness(previous.ObservedAt, time.Now(), 0); err != nil {
		return err
	}
	current, err := h.platformSource.Snapshot(ctx)
	if err != nil {
		return err
	}
	if err := sandboxplatform.CheckFreshness(current.ObservedAt, time.Now(), 0); err != nil {
		return err
	}
	previous.ObservedAt, current.ObservedAt = time.Time{}, time.Time{}
	if !reflect.DeepEqual(previous, current) {
		return fmt.Errorf("%w: Sandbox admission platform changed during validation", sandboxplatform.ErrSourceChanged)
	}
	for _, check := range h.nativeGrantChecks {
		platform, ok := current.PlatformFor(check.kind, check.pool)
		if !ok {
			return fmt.Errorf("%w: the selected native network platform is missing", sandboxpolicy.ErrUnavailable)
		}
		if err := sandboxpolicy.VerifyPolicyGrants(ctx, h.reader, check.policy, platform.Grants); err != nil {
			return err
		}
	}
	return ctx.Err()
}
