// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"encoding/base64"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"math/big"
	"net/http"
	"net/http/httptest"
	"net/url"
	"slices"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/Azure/CetiRun/app/cetirun-operator/internal/cetiadmin"
	"helm.sh/helm/v3/pkg/chart/loader"
	"helm.sh/helm/v3/pkg/chartutil"
	"helm.sh/helm/v3/pkg/engine"
	admissionv1 "k8s.io/api/admissionregistration/v1"
	appsv1 "k8s.io/api/apps/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/rest"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/yaml"
)

func cetiAdminWebhookFixture() *admissionv1.ValidatingWebhookConfiguration {
	object := &admissionv1.ValidatingWebhookConfiguration{ObjectMeta: metav1.ObjectMeta{Name: cetiAdminAdmissionName}}
	for kind, rules := range cetiAdminRequiredRules() {
		object.Webhooks = append(object.Webhooks, admissionv1.ValidatingWebhook{Name: "cetiadmin-" + kind + ".cetirun.microsoft.com", Rules: rules,
			ClientConfig:  admissionv1.WebhookClientConfig{CABundle: []byte("synthetic-CA"), Service: &admissionv1.ServiceReference{Name: "cetirun-sandbox-admission", Namespace: "platform-test", Path: ptr.To(cetiadmin.AdmissionValidationPath), Port: ptr.To(int32(443))}},
			FailurePolicy: ptr.To(admissionv1.Fail), MatchPolicy: ptr.To(admissionv1.Equivalent), SideEffects: ptr.To(admissionv1.SideEffectClassNone), MatchConditions: cetiAdminWebhookConditions(kind, "platform-test", "cetiadmin", "cetirun-cetiadmin-config")})
		if kind == "workloads" {
			object.Webhooks[len(object.Webhooks)-1].NamespaceSelector = &metav1.LabelSelector{MatchLabels: map[string]string{"app.kubernetes.io/managed-by": "cetirun-operator"}}
		}
	}
	return object
}

func TestCetiAdminAdmissionContractRejectsBypasses(t *testing.T) {
	if err := checkCetiAdminWebhookContract(cetiAdminWebhookFixture(), "platform-test", "cetiadmin", "cetirun-cetiadmin-config"); err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct {
		name   string
		change func(*admissionv1.ValidatingWebhookConfiguration)
	}{
		{"missing handler", func(o *admissionv1.ValidatingWebhookConfiguration) { o.Webhooks = o.Webhooks[:2] }},
		{"fail open", func(o *admissionv1.ValidatingWebhookConfiguration) {
			o.Webhooks[0].FailurePolicy = ptr.To(admissionv1.Ignore)
		}},
		{"wrong server", func(o *admissionv1.ValidatingWebhookConfiguration) { o.Webhooks[0].ClientConfig.Service.Name = "other" }},
		{"CA absent", func(o *admissionv1.ValidatingWebhookConfiguration) { o.Webhooks[0].ClientConfig.CABundle = nil }},
		{"bypass selector", func(o *admissionv1.ValidatingWebhookConfiguration) {
			o.Webhooks[0].ObjectSelector = &metav1.LabelSelector{MatchLabels: map[string]string{"optional": "true"}}
		}},
		{"false condition", func(o *admissionv1.ValidatingWebhookConfiguration) {
			o.Webhooks[0].MatchConditions = []admissionv1.MatchCondition{{Name: "never", Expression: "false"}}
		}},
		{"missing rules", func(o *admissionv1.ValidatingWebhookConfiguration) { o.Webhooks[0].Rules = nil }},
		{"unguarded ConfigMap restoration", func(o *admissionv1.ValidatingWebhookConfiguration) {
			for i := range o.Webhooks {
				if o.Webhooks[i].Name == "cetiadmin-workloads.cetirun.microsoft.com" {
					for j := range o.Webhooks[i].Rules {
						o.Webhooks[i].Rules[j].Resources = slices.DeleteFunc(o.Webhooks[i].Rules[j].Resources, func(resource string) bool { return resource == "configmaps" })
					}
				}
			}
		}},
		{"cluster only", func(o *admissionv1.ValidatingWebhookConfiguration) {
			for i := range o.Webhooks {
				for j := range o.Webhooks[i].Rules {
					o.Webhooks[i].Rules[j].Scope = ptr.To(admissionv1.ClusterScope)
				}
			}
		}},
		{"namespaced only", func(o *admissionv1.ValidatingWebhookConfiguration) {
			for i := range o.Webhooks {
				for j := range o.Webhooks[i].Rules {
					o.Webhooks[i].Rules[j].Scope = ptr.To(admissionv1.NamespacedScope)
				}
			}
		}},
	} {
		t.Run(test.name, func(t *testing.T) {
			object := cetiAdminWebhookFixture()
			test.change(object)
			if checkCetiAdminWebhookContract(object, "platform-test", "cetiadmin", "cetirun-cetiadmin-config") == nil {
				t.Fatal("incomplete or bypassable admission was accepted")
			}
		})
	}
}

func TestCetiAdminAdmissionContractRecognizesExactAKSExclusions(t *testing.T) {
	object := cetiAdminWebhookFixture()
	for i := range object.Webhooks {
		if object.Webhooks[i].NamespaceSelector == nil {
			object.Webhooks[i].NamespaceSelector = &metav1.LabelSelector{}
		}
		object.Webhooks[i].NamespaceSelector.MatchExpressions = []metav1.LabelSelectorRequirement{
			{Key: "control-plane", Operator: metav1.LabelSelectorOpNotIn, Values: []string{"true"}},
			{Key: "kubernetes.azure.com/managedby", Operator: metav1.LabelSelectorOpNotIn, Values: []string{"aks"}},
		}
	}
	if err := checkCetiAdminWebhookContract(object, "platform-test", "cetiadmin", "cetirun-cetiadmin-config"); err != nil {
		t.Fatal(err)
	}
	object.Webhooks[0].NamespaceSelector.MatchExpressions = append(object.Webhooks[0].NamespaceSelector.MatchExpressions,
		metav1.LabelSelectorRequirement{Key: "tenant-controlled", Operator: metav1.LabelSelectorOpDoesNotExist})
	if checkCetiAdminWebhookContract(object, "platform-test", "cetiadmin", "cetirun-cetiadmin-config") == nil {
		t.Fatal("an unrelated namespace bypass was accepted")
	}
}

// The answer of the API server when it loses the connection to the webhook
// before the webhook answers.
var cetiAdminDroppedWebhookCall = apierrors.NewInternalError(errors.New(`failed calling webhook "cetiadmin-configuration.cetirun.microsoft.com": ` +
	`failed to call webhook: Post "https://cetirun-sandbox-admission.platform-test.svc:443/validate-cetiadmin?timeout=10s": EOF`))

// Only a call that did not complete is tried again. A denial, a certificate
// that the API server cannot verify, or a registration that changed ends the
// check at once.
func TestCetiAdminAdmissionCheckRetriesOnlyIncompleteCalls(t *testing.T) {
	denial := apierrors.NewForbidden(schema.GroupResource{Resource: "configmaps"}, "cetiadmin-admission-probe-x",
		errors.New(`admission webhook "cetiadmin-configuration.cetirun.microsoft.com" denied the request`))
	for _, test := range []struct {
		name       string
		err        error
		incomplete bool
	}{
		{"dropped webhook call", cetiAdminDroppedWebhookCall, true},
		{"dropped webhook call in the check's error", fmt.Errorf("CetiAdmin served admission dry-run failed: %w", cetiAdminDroppedWebhookCall), true},
		{"API server timeout", apierrors.NewTimeoutError("request did not complete", 0), true},
		{"unavailable", apierrors.NewServiceUnavailable("the handler cannot read its authority"), true},
		{"throttled", apierrors.NewTooManyRequests("throttled", 1), true},
		{"closed API connection", &url.Error{Op: "Post", URL: "https://api.example.invalid", Err: io.EOF}, true},
		{"refused API connection", &url.Error{Op: "Get", URL: "https://api.example.invalid", Err: syscall.ECONNREFUSED}, true},
		{"denial", denial, false},
		{"untrusted webhook certificate", apierrors.NewInternalError(errors.New(`failed calling webhook "cetiadmin-configuration.cetirun.microsoft.com": ` +
			`failed to call webhook: Post "https://cetirun-sandbox-admission.platform-test.svc:443/validate-cetiadmin?timeout=10s": ` +
			`tls: failed to verify certificate: x509: certificate signed by unknown authority`)), false},
		{"changed registration", errors.New("CetiAdmin configuration endpoint must be fail-closed without bypass selectors"), false},
		{"missing Service", apierrors.NewNotFound(schema.GroupResource{Resource: "services"}, "cetirun-sandbox-admission"), false},
	} {
		t.Run(test.name, func(t *testing.T) {
			if incompleteAdmissionCall(test.err) != test.incomplete {
				t.Fatalf("incomplete = %v, want %v", !test.incomplete, test.incomplete)
			}
		})
	}
	waits := []time.Duration{time.Millisecond, time.Millisecond}
	for _, test := range []struct {
		name     string
		failures []error
		calls    int
		want     error
	}{
		{"one dropped call", []error{cetiAdminDroppedWebhookCall}, 2, nil},
		{"two dropped calls", []error{cetiAdminDroppedWebhookCall, cetiAdminDroppedWebhookCall}, 3, nil},
		{"every call dropped", []error{cetiAdminDroppedWebhookCall, cetiAdminDroppedWebhookCall, cetiAdminDroppedWebhookCall}, 3, cetiAdminDroppedWebhookCall},
		{"denial", []error{denial}, 1, denial},
		{"dropped call, then a denial", []error{cetiAdminDroppedWebhookCall, denial}, 2, denial},
	} {
		t.Run(test.name, func(t *testing.T) {
			calls := 0
			err := retryIncompleteAdmissionCheck(context.Background(), waits, func(context.Context) error {
				calls++
				if calls <= len(test.failures) {
					return test.failures[calls-1]
				}
				return nil
			})
			if calls != test.calls || !errors.Is(err, test.want) || (test.want == nil && err != nil) {
				t.Fatalf("calls = %d, error = %v; want %d calls and %v", calls, err, test.calls, test.want)
			}
		})
	}
	ctx, cancel := context.WithCancel(context.Background())
	calls := 0
	err := retryIncompleteAdmissionCheck(ctx, []time.Duration{time.Hour}, func(context.Context) error {
		calls++
		cancel()
		return cetiAdminDroppedWebhookCall
	})
	if calls != 1 || !errors.Is(err, cetiAdminDroppedWebhookCall) {
		t.Fatalf("a cancelled check waited or lost its error: calls = %d, error = %v", calls, err)
	}
}

// The dry-run PATCH of the namespace guard keeps the cause of a failed call, so
// that the check tries a call that did not complete again. An allowed PATCH or
// a denial by another check fails the guard at once.
func TestCetiAdminNamespaceGuardKeepsTheCauseOfAFailedCall(t *testing.T) {
	guarded := apierrors.NewForbidden(schema.GroupResource{Resource: "namespaces"}, "platform-test",
		errors.New(`ValidatingAdmissionPolicy '`+cetiadmin.NamespaceAdmissionGuardName+`' denied request`))
	if err := namespaceGuardRefusal(guarded); err != nil {
		t.Fatal("the guard's own denial was not accepted:", err)
	}
	for _, test := range []struct {
		name       string
		err        error
		incomplete bool
	}{
		{"allowed", nil, false},
		{"another denial", apierrors.NewForbidden(schema.GroupResource{Resource: "namespaces"}, "platform-test", errors.New("denied by another policy")), false},
		{"unavailable", apierrors.NewServiceUnavailable("the API server is briefly unavailable"), true},
		{"dropped webhook call", cetiAdminDroppedWebhookCall, true},
	} {
		t.Run(test.name, func(t *testing.T) {
			err := namespaceGuardRefusal(test.err)
			if err == nil || incompleteAdmissionCall(err) != test.incomplete || (test.err != nil && !errors.Is(err, test.err)) {
				t.Fatalf("error = %v, incomplete = %v; want a failed guard, incomplete %v", err, incompleteAdmissionCall(err), test.incomplete)
			}
		})
	}
}

// The probe that the operator uses tries the whole check again after a call
// that did not complete, and then reports the answer of the next attempt.
func TestCetiAdminAdmissionProbeTriesAnIncompleteCallAgain(t *testing.T) {
	waits := cetiAdminAdmissionRetryWaits
	cetiAdminAdmissionRetryWaits = []time.Duration{time.Millisecond, time.Millisecond}
	t.Cleanup(func() { cetiAdminAdmissionRetryWaits = waits })
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if calls.Add(1) == 1 {
			// Without Retry-After, the client itself does not try again.
			http.Error(w, "the API server is briefly unavailable", http.StatusServiceUnavailable)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"gitVersion":"v1.37.0"}`))
	}))
	defer server.Close()
	probe, err := (&CetiAdminReconciler{}).NewAdmissionProbe(&rest.Config{Host: server.URL})
	if err != nil {
		t.Fatal(err)
	}
	// The second attempt reaches the check of the prerequisites, which this
	// reconciler does not have.
	if err := probe(context.Background()); calls.Load() != 2 || err == nil || !strings.Contains(err.Error(), "prerequisites are not configured") {
		t.Fatalf("calls = %d, error = %v; want a second attempt and its answer", calls.Load(), err)
	}
}

func TestCetiAdminAdmissionChecksActualServerVersion(t *testing.T) {
	for _, version := range []string{"v1.36.9", "unrecognized"} {
		t.Run(version, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/version" {
					t.Error("unexpected API operation")
					w.WriteHeader(http.StatusNotFound)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(`{"gitVersion":"` + version + `"}`))
			}))
			defer server.Close()
			r := &CetiAdminReconciler{}
			probe, err := r.NewAdmissionProbe(&rest.Config{Host: server.URL})
			if err != nil {
				t.Fatal(err)
			}
			if err = probe(context.Background()); err == nil || !strings.Contains(err.Error(), ">= 1.37") {
				t.Fatalf("old/unknown API server accepted: %v", err)
			}
		})
	}
}

func TestCetiAdminRenderedAdmissionMeetsControllerContract(t *testing.T) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	certificate := &x509.Certificate{SerialNumber: big.NewInt(1), IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign, NotBefore: time.Now().Add(-time.Minute), NotAfter: time.Now().Add(time.Hour)}
	der, err := x509.CreateCertificate(rand.Reader, certificate, certificate, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	ca := base64.StdEncoding.EncodeToString(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}))
	chart, err := loader.Load("../../chart")
	if err != nil {
		t.Fatal(err)
	}
	for _, enforce := range []bool{false, true} {
		values := map[string]any{"namespace": "platform-test", "domainSuffix": "agents.example.com",
			"cetiadmin":        map[string]any{"owner": map[string]any{"alias": "owner", "tenantID": "11111111-1111-1111-1111-111111111111", "objectID": "22222222-2222-2222-2222-222222222222"}, "model": map[string]any{"initialMonthlyBudgetUSD": "100"}, "kubernetes": map[string]any{"apiAudience": "kubernetes-api", "apiEgressCIDRs": []any{"192.0.2.10/32"}}},
			"sandboxAdmission": map[string]any{"enabled": enforce, "enforce": enforce, "tlsSecretName": "fixture-tls", "caBundle": ca, "adminUsers": []any{"administrator"}}}
		capabilities := chartutil.DefaultCapabilities.Copy()
		capabilities.KubeVersion.Version = "v1.37.0"
		input, err := chartutil.ToRenderValues(chart, values, chartutil.ReleaseOptions{Name: "operator", Namespace: "platform-test", IsInstall: true}, capabilities)
		if err != nil {
			t.Fatal(err)
		}
		manifests, err := engine.Render(chart, input)
		if err != nil {
			t.Fatal(err)
		}
		found := false
		var guard *admissionv1.ValidatingAdmissionPolicy
		var guardBinding *admissionv1.ValidatingAdmissionPolicyBinding
		for _, document := range strings.Split(manifests["cetirun-operator/templates/cetiadmin-admission.yaml"], "\n---") {
			var kind struct {
				Kind string `json:"kind"`
			}
			if yaml.Unmarshal([]byte(document), &kind) != nil {
				t.Fatal("rendered document is not YAML")
			}
			if kind.Kind == "ValidatingWebhookConfiguration" {
				object := &admissionv1.ValidatingWebhookConfiguration{}
				if err := yaml.Unmarshal([]byte(document), object); err != nil {
					t.Fatal(err)
				}
				if err := checkCetiAdminWebhookContract(object, "platform-test", "cetiadmin", "cetirun-cetiadmin-config"); err != nil {
					t.Fatalf("enforce=%v: %v", enforce, err)
				}
				found = true
			}
			if kind.Kind == "ValidatingAdmissionPolicy" {
				guard = &admissionv1.ValidatingAdmissionPolicy{}
				if err := yaml.Unmarshal([]byte(document), guard); err != nil {
					t.Fatal(err)
				}
			}
			if kind.Kind == "ValidatingAdmissionPolicyBinding" {
				guardBinding = &admissionv1.ValidatingAdmissionPolicyBinding{}
				if err := yaml.Unmarshal([]byte(document), guardBinding); err != nil {
					t.Fatal(err)
				}
			}
		}
		if !found {
			t.Fatal("CetiAdmin validation rules were not rendered")
		}
		if guard == nil || guardBinding == nil {
			t.Fatal("independent namespace label protection was not rendered")
		}
		if err := cetiadmin.ValidateNamespaceAdmissionGuard(guard, guardBinding, "platform-test", "cetirun-cetiadmin"); err != nil {
			t.Fatal(err)
		}
	}
}

// The admission Deployment serves CetiAdmin while it runs its current template
// and one replica is available. A replaced Pod, for example during a node
// drain, does not stop CetiAdmin; an unfinished rollout, a Deployment without
// an available replica, and a Deployment with one replica do.
func TestCetiAdminAdmissionDeploymentServing(t *testing.T) {
	deployment := func(replicas int32, status appsv1.DeploymentStatus) *appsv1.Deployment {
		return &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Generation: 3}, Spec: appsv1.DeploymentSpec{Replicas: ptr.To(replicas)}, Status: status}
	}
	for _, c := range []struct {
		name       string
		deployment *appsv1.Deployment
		want       string
	}{
		{name: "every replica available",
			deployment: deployment(2, appsv1.DeploymentStatus{ObservedGeneration: 3, Replicas: 2, UpdatedReplicas: 2, ReadyReplicas: 2, AvailableReplicas: 2})},
		{name: "a replaced Pod starts",
			deployment: deployment(2, appsv1.DeploymentStatus{ObservedGeneration: 3, Replicas: 2, UpdatedReplicas: 2, ReadyReplicas: 1, AvailableReplicas: 1})},
		{name: "a deleted Pod is not replaced yet",
			deployment: deployment(2, appsv1.DeploymentStatus{ObservedGeneration: 3, Replicas: 1, UpdatedReplicas: 1, ReadyReplicas: 1, AvailableReplicas: 1})},
		{name: "a Pod of the earlier template remains",
			deployment: deployment(2, appsv1.DeploymentStatus{ObservedGeneration: 3, Replicas: 3, UpdatedReplicas: 2, ReadyReplicas: 3, AvailableReplicas: 3}),
			want:       "has not completed its current rollout"},
		{name: "the new generation is not observed",
			deployment: deployment(2, appsv1.DeploymentStatus{ObservedGeneration: 2, Replicas: 2, UpdatedReplicas: 2, ReadyReplicas: 2, AvailableReplicas: 2}),
			want:       "has not completed its current rollout"},
		{name: "no replica available",
			deployment: deployment(2, appsv1.DeploymentStatus{ObservedGeneration: 3, Replicas: 2, UpdatedReplicas: 2}),
			want:       "has no available replica"},
		{name: "one replica",
			deployment: deployment(1, appsv1.DeploymentStatus{ObservedGeneration: 3, Replicas: 1, UpdatedReplicas: 1, ReadyReplicas: 1, AvailableReplicas: 1}),
			want:       "has not completed its current rollout"},
	} {
		t.Run(c.name, func(t *testing.T) {
			err := admissionDeploymentServing(c.deployment)
			if (c.want == "") != (err == nil) || (err != nil && !strings.Contains(err.Error(), c.want)) {
				t.Fatalf("error = %v, want %q", err, c.want)
			}
		})
	}
	deleting := deployment(2, appsv1.DeploymentStatus{ObservedGeneration: 3, Replicas: 2, UpdatedReplicas: 2, ReadyReplicas: 2, AvailableReplicas: 2})
	deleting.DeletionTimestamp = &metav1.Time{Time: time.Now()}
	if admissionDeploymentServing(deleting) == nil {
		t.Fatal("a Deployment that is being deleted serves CetiAdmin")
	}
}
