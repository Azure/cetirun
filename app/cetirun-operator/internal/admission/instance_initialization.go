// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxadmission

import (
	"fmt"
	"slices"
	"strings"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	admissionv1 "k8s.io/api/admission/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/webhook/admission"
)

func (h *Handler) validateInitializationMarker(request admission.Request, agent, old *api.Agent) error {
	value, pending := agent.Annotations[api.AnnotationInitializationPending]
	writer := slices.Contains(agent.Finalizers, api.FinalizerInitializationWriter)
	receipt, drained := agent.Annotations[api.AnnotationInitializationWritesDrained]
	namespaceUID, bound := agent.Annotations[api.AnnotationInitializationNamespaceUID]
	if old == nil {
		if drained || bound {
			return fmt.Errorf("initialization drain receipts and namespace bindings cannot be supplied at creation")
		}
		if (pending || writer) && (!pending || !writer || value != "true" || !h.config.administrator(request.UserInfo) ||
			!slices.Contains(agent.Finalizers, api.Finalizer)) {
			return fmt.Errorf("initialization requires a platform administrator, cleanup and writer finalizers and a true marker")
		}
		return nil
	}
	previous, wasPending := old.Annotations[api.AnnotationInitializationPending]
	wasWriter := slices.Contains(old.Finalizers, api.FinalizerInitializationWriter)
	oldReceipt, wasDrained := old.Annotations[api.AnnotationInitializationWritesDrained]
	oldNamespaceUID, wasBound := old.Annotations[api.AnnotationInitializationNamespaceUID]
	if writer && !wasWriter {
		return fmt.Errorf("initialization writer registration is creation-only")
	}
	if wasDrained && (!drained || oldReceipt != receipt) {
		return fmt.Errorf("initialization drain receipt is immutable")
	}
	if wasBound && (!bound || oldNamespaceUID != namespaceUID) {
		return fmt.Errorf("initialization namespace binding is immutable")
	}
	if pending && (!wasPending || value != previous) {
		return fmt.Errorf("initialization cannot be added or changed after Agent creation")
	}
	acknowledging := wasWriter && !writer || drained && !wasDrained
	if bound && !wasBound && (!acknowledging || wasDrained || namespaceUID == "" ||
		len(namespaceUID) > 128 || strings.IndexFunc(namespaceUID, func(r rune) bool { return r < '!' || r > '~' }) >= 0) {
		return fmt.Errorf("initialization namespace binding requires a valid UID in the drain acknowledgement")
	}
	if acknowledging {
		if request.Operation != admissionv1.Update || request.SubResource != "" ||
			!h.config.administrator(request.UserInfo) || !wasPending || previous != "true" ||
			wasDrained || !drained || receipt != "true" || writer ||
			!slices.Equal(agent.Finalizers, slices.DeleteFunc(slices.Clone(old.Finalizers), func(f string) bool {
				return f == api.FinalizerInitializationWriter
			})) || !rawChangesOnly(request, nil, []string{"finalizers", "managedFields"},
			api.AnnotationInitializationPending, api.AnnotationInitializationWritesDrained, api.AnnotationInitializationNamespaceUID) {
			return fmt.Errorf("only an administrator may acknowledge the originating writer in an exact metadata-only update")
		}
		if !pending && (!wasWriter || !old.DeletionTimestamp.IsZero()) {
			return fmt.Errorf("administrative recovery and deleting acknowledgements must retain initialization pending")
		}
	}
	if wasPending && !pending {
		if writer || receipt != "true" || !drained ||
			!h.config.administrator(request.UserInfo) &&
				!(request.UserInfo.Username == h.config.ControllerUsername && authenticated(request.UserInfo)) {
			return fmt.Errorf("initialization completion requires authorized metadata-only acknowledgement of drained writes")
		}
		if !acknowledging && !rawChangesOnly(request, nil, []string{"managedFields"}, api.AnnotationInitializationPending) {
			return fmt.Errorf("initialization completion must be metadata-only")
		}
	}
	return nil
}

func initializationMetadataUpdate(request admission.Request, agent, old *api.Agent) bool {
	return old != nil &&
		(!sameAnnotation(agent, old, api.AnnotationInitializationPending) ||
			!sameAnnotation(agent, old, api.AnnotationInitializationWritesDrained)) &&
		rawChangesOnly(request, nil, []string{"finalizers", "managedFields"},
			api.AnnotationInitializationPending, api.AnnotationInitializationWritesDrained, api.AnnotationInitializationNamespaceUID)
}

func initializationStatusMetadataUnchanged(request admission.Request) bool {
	if request.Resource.Resource != "agents" {
		return true
	}
	// The CRD status strategy already resets metadata. Check just this protocol
	// defensively if presented with a status object before that reset.
	var current, old struct {
		Metadata metav1.ObjectMeta `json:"metadata"`
	}
	if decodeJSON(request.Object.Raw, &current, false) != nil || decodeJSON(request.OldObject.Raw, &old, false) != nil {
		return false
	}
	for _, key := range []string{api.AnnotationInitializationPending, api.AnnotationInitializationWritesDrained, api.AnnotationInitializationNamespaceUID} {
		value, present := current.Metadata.Annotations[key]
		previous, wasPresent := old.Metadata.Annotations[key]
		if present != wasPresent || value != previous {
			return false
		}
	}
	return slices.Contains(current.Metadata.Finalizers, api.FinalizerInitializationWriter) == slices.Contains(old.Metadata.Finalizers, api.FinalizerInitializationWriter)
}
