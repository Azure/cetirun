// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxadmission

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"slices"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandbox"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxcoordination"
	admissionv1 "k8s.io/api/admission/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/webhook/admission"
)

func (h *Handler) validateCoordinated(ctx context.Context, request admission.Request) admission.Response {
	response := h.validate(ctx, request)
	if !response.Allowed || h.coordination == nil || request.SubResource != "" {
		return response
	}
	if request.Resource.Resource == "agents" && (request.Operation == admissionv1.Create || request.Operation == admissionv1.Update) {
		object, previous, err := decodeRequest(request, h.config.ValidationMode)
		if err != nil {
			return admission.Errored(http.StatusBadRequest, err)
		}
		agent := object.(*api.Agent)
		var old *api.Agent
		if previous != nil {
			old = previous.(*api.Agent)
		}
		if agent.Spec.SandboxRef != "" && len(agent.Spec.SkillOverrides.Add) > 0 &&
			(old == nil || !slices.Equal(agent.Spec.SkillOverrides.Add, old.Spec.SkillOverrides.Add) ||
				agent.Spec.SandboxRef != old.Spec.SandboxRef) {
			if err := h.coordination.AuthorizeSandboxDependency(ctx, agent.Spec.SandboxRef); err != nil {
				if errors.Is(err, sandboxcoordination.ErrConflict) {
					return coordinationConflictResponse(fmt.Sprintf("CoordinationConflict: Sandbox %q has a configuration change in progress; retry against the committed Sandbox state", agent.Spec.SandboxRef))
				}
				return dependencyError(ctx, err)
			}
		}
		return response
	}
	if request.Resource.Resource == "teams" && request.Operation == admissionv1.Create {
		object, _, err := decodeRequest(request, ValidationStrict)
		if err != nil {
			return admission.Errored(http.StatusBadRequest, err)
		}
		team := object.(*api.Team)
		if sandbox.TeamPolicyConfigured(team) {
			for _, box := range team.Spec.SandboxRefs {
				if err := h.coordination.AuthorizeSandboxDependency(ctx, box); err != nil {
					if errors.Is(err, sandboxcoordination.ErrConflict) {
						return coordinationConflictResponse(fmt.Sprintf("CoordinationConflict: Sandbox %q has a configuration change in progress; retry against the committed Sandbox state", box))
					}
					return dependencyError(ctx, err)
				}
			}
		}
		return response
	}
	if request.Operation != admissionv1.Update && request.Operation != admissionv1.Delete {
		return response
	}
	switch request.Resource.Resource {
	case "teams", "sandboxes", "agentpolicies":
	default:
		return response
	}
	object, previous, err := decodeRequest(request, ValidationStrict)
	if err != nil {
		return admission.Errored(http.StatusBadRequest, err)
	}
	if request.Operation == admissionv1.Delete {
		var options metav1.DeleteOptions
		if err := decodeJSON(request.Options.Raw, &options, true); err != nil {
			return admission.Denied("CoordinationRequired: deletion requires explicit UID/resourceVersion preconditions and background propagation")
		}
		if err := h.coordination.AuthorizeConfigurationDeletion(ctx, previous, options); err != nil {
			if errors.Is(err, sandboxcoordination.ErrConflict) {
				return admission.Denied("CoordinationRequired: configuration deletion requires the exact submitted delete reservation; use sandbox-config-change")
			}
			return dependencyError(ctx, err)
		}
		return response
	}
	if garbageCollectorFinalizerUpdate(request, object, previous) {
		return response
	}
	if !previous.GetDeletionTimestamp().IsZero() {
		if !rawMetadataOnly(request) {
			return admission.Denied("CoordinationRequired: terminating configuration may only remove finalizers")
		}
		if err := h.coordination.AuthorizeConfigurationFinalization(ctx, previous, object); err != nil {
			if errors.Is(err, sandboxcoordination.ErrConflict) {
				return admission.Denied("CoordinationRequired: finalizer removal requires unchanged configuration and no outstanding operations")
			}
			return dependencyError(ctx, err)
		}
		return response
	}
	if err := h.coordination.AuthorizeConfigurationUpdate(ctx, previous, object); err != nil {
		if errors.Is(err, sandboxcoordination.ErrConflict) {
			return admission.Denied("CoordinationRequired: configuration updates require the exact submitted change reservation; use sandbox-config-change")
		}
		return dependencyError(ctx, err)
	}
	return response
}

func coordinationConflictResponse(message string) admission.Response {
	return admission.Response{
		AdmissionResponse: admissionv1.AdmissionResponse{
			Allowed: false,
			Result: &metav1.Status{
				Status:  metav1.StatusFailure,
				Reason:  metav1.StatusReasonConflict,
				Code:    http.StatusConflict,
				Message: message,
			},
		},
	}
}
