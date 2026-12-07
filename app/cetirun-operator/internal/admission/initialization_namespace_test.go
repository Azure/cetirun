// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxadmission

import (
	"context"
	"strings"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	admissionv1 "k8s.io/api/admission/v1"
)

func TestInitializationNamespaceBindingAdmission(t *testing.T) {
	for _, tc := range []struct {
		name, username string
		before         func(*api.Agent)
		change         func(*api.Agent)
		create         bool
		status         bool
		allowed        bool
	}{
		{name: "reject at create", username: initializationWriterPortal, create: true},
		{name: "bind without drain", username: initializationWriterPortal},
		{name: "originating writer acknowledgement", username: initializationWriterPortal, change: acknowledgeInitializationWriter, allowed: true},
		{name: "controller cannot bind", username: testController, change: acknowledgeInitializationWriter},
		{name: "member cannot bind", username: "member", change: acknowledgeInitializationWriter},
		{name: "status cannot bind", username: initializationWriterPortal, change: acknowledgeInitializationWriter, status: true},
		{name: "empty UID", username: initializationWriterPortal, change: func(a *api.Agent) {
			acknowledgeInitializationWriter(a)
			a.Annotations[api.AnnotationInitializationNamespaceUID] = ""
		}},
		{name: "invalid UID", username: initializationWriterPortal, change: func(a *api.Agent) {
			acknowledgeInitializationWriter(a)
			a.Annotations[api.AnnotationInitializationNamespaceUID] = "namespace\nuid"
		}},
		{name: "oversize UID", username: initializationWriterPortal, change: func(a *api.Agent) {
			acknowledgeInitializationWriter(a)
			a.Annotations[api.AnnotationInitializationNamespaceUID] = strings.Repeat("a", 129)
		}},
		{name: "bind after drain", username: initializationWriterPortal, before: acknowledgeInitializationWriter},
		{name: "replace binding", username: initializationWriterPortal, before: func(a *api.Agent) {
			acknowledgeInitializationWriter(a)
			a.Annotations[api.AnnotationInitializationNamespaceUID] = "original-namespace"
		}},
		{name: "remove binding", username: initializationWriterPortal, before: func(a *api.Agent) {
			acknowledgeInitializationWriter(a)
			a.Annotations[api.AnnotationInitializationNamespaceUID] = "namespace-uid"
		}, change: func(a *api.Agent) { delete(a.Annotations, api.AnnotationInitializationNamespaceUID) }},
		{name: "preserve binding", username: initializationWriterPortal, before: func(a *api.Agent) {
			acknowledgeInitializationWriter(a)
			a.Annotations[api.AnnotationInitializationNamespaceUID] = "namespace-uid"
		}, allowed: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newFixture(t)
			old := initializationWriterTestAgent()
			if tc.before != nil {
				tc.before(old)
			}
			current := old.DeepCopy()
			current.Annotations[api.AnnotationInitializationNamespaceUID] = "namespace-uid"
			if tc.change != nil {
				tc.change(current)
			}
			request := requestFor(t, admissionv1.Update, current, old, tc.username)
			if tc.create {
				current.UID, current.ResourceVersion = "", ""
				request = requestFor(t, admissionv1.Create, current, nil, tc.username)
			}
			if tc.status {
				request.SubResource = "status"
				requireResponse(t, f.handler.Validate(context.Background(), request), tc.allowed, "")
			} else {
				requireInitializationWriterAdmission(t, f.handler, request, tc.allowed)
			}
		})
	}
}
