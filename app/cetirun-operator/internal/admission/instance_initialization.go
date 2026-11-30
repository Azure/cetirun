// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxadmission

import (
	"fmt"
	"slices"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"sigs.k8s.io/controller-runtime/pkg/webhook/admission"
)

func (h *Handler) validateInitializationMarker(request admission.Request, agent, old *api.Agent) error {
	value, pending := agent.Annotations[api.AnnotationInitializationPending]
	if old == nil {
		if pending && (value != "true" || !h.config.administrator(request.UserInfo) ||
			!slices.Contains(agent.Finalizers, api.Finalizer)) {
			return fmt.Errorf("initialization requires a platform administrator, the cleanup finalizer and a true marker")
		}
		return nil
	}
	previous, wasPending := old.Annotations[api.AnnotationInitializationPending]
	if pending && (!wasPending || value != previous) {
		return fmt.Errorf("initialization cannot be added or changed after Agent creation")
	}
	if wasPending && !pending && !h.config.administrator(request.UserInfo) &&
		!(request.UserInfo.Username == h.config.ControllerUsername && authenticated(request.UserInfo)) {
		return fmt.Errorf("only a platform administrator or the Operator can complete initialization")
	}
	return nil
}
