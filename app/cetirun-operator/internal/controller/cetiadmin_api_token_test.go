// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/cetiadmin"
	authenticationv1 "k8s.io/api/authentication/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

// apiTokenReviewer answers the TokenRequest and the TokenReview of the API
// token check, and records what the operator asked.
type apiTokenReviewer struct {
	requestErr, reviewErr error
	status                authenticationv1.TokenReviewStatus
	requested             *authenticationv1.TokenRequest
	requestedFor          client.ObjectKey
	reviewed              []string
}

func (a *apiTokenReviewer) client(t *testing.T) client.Client {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := clientgoscheme.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := api.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	return fake.NewClientBuilder().WithScheme(scheme).WithInterceptorFuncs(interceptor.Funcs{
		SubResourceCreate: func(_ context.Context, _ client.Client, name string, object client.Object, subResource client.Object, _ ...client.SubResourceCreateOption) error {
			request, ok := subResource.(*authenticationv1.TokenRequest)
			if name != "token" || !ok {
				return errors.New("unexpected subresource")
			}
			a.requested, a.requestedFor = request.DeepCopy(), client.ObjectKeyFromObject(object)
			if a.requestErr != nil {
				return a.requestErr
			}
			request.Status.Token = "synthetic-token"
			return nil
		},
		Create: func(ctx context.Context, kube client.WithWatch, object client.Object, options ...client.CreateOption) error {
			review, ok := object.(*authenticationv1.TokenReview)
			if !ok {
				return kube.Create(ctx, object, options...)
			}
			a.reviewed = append(a.reviewed, review.Spec.Token)
			if a.reviewErr != nil {
				return a.reviewErr
			}
			review.Status = a.status
			return nil
		},
	}).Build()
}

func TestCetiAdminAPITokenCheck(t *testing.T) {
	agent := &api.Agent{ObjectMeta: metav1.ObjectMeta{Name: "cetiadmin", UID: "admin-uid"}, Spec: api.AgentSpec{
		Agent: api.HarnessSpec{Type: api.AgentTypeHermes, Username: ptr.To("vibe")}, User: api.UserSpec{Alias: "owner"},
		Team: "cetiadmin", Model: "auto", GatewayTokenSecretRef: "native-auth", Helm: api.HelmSpec{Version: "0.1.1"}}}
	provider := boundCetiAdminForTest(t, agent, "100")
	account := client.ObjectKey{Namespace: "cetirun-cetiadmin", Name: "cetirun-cetiadmin"}
	username := "system:serviceaccount:" + account.Namespace + ":" + account.Name
	refusedReview := `token audiences ["kubernetes-api"] is invalid for the target audiences ["https://issuer.example.invalid/"]`
	for _, c := range []struct {
		name                  string
		requestErr, reviewErr error
		status                authenticationv1.TokenReviewStatus
		want                  metav1.ConditionStatus
		reason                string
	}{
		{name: "accepted", status: authenticationv1.TokenReviewStatus{Authenticated: true, User: authenticationv1.UserInfo{Username: username}},
			want: metav1.ConditionTrue, reason: "APITokenAccepted"},
		{name: "refused", status: authenticationv1.TokenReviewStatus{Error: refusedReview}, want: metav1.ConditionFalse, reason: "APITokenRefused"},
		{name: "another identity", status: authenticationv1.TokenReviewStatus{Authenticated: true, User: authenticationv1.UserInfo{Username: "system:serviceaccount:default:default"}},
			want: metav1.ConditionFalse, reason: "APITokenRefused"},
		{name: "review echoes the token", status: authenticationv1.TokenReviewStatus{Error: "invalid bearer token synthetic-token"},
			want: metav1.ConditionFalse, reason: "APITokenRefused"},
		{name: "token request failed", requestErr: errors.New("synthetic forbidden"), want: metav1.ConditionUnknown, reason: "APITokenCheckFailed"},
		{name: "review failed", reviewErr: errors.New("synthetic unavailable"), want: metav1.ConditionUnknown, reason: "APITokenCheckFailed"},
	} {
		t.Run(c.name, func(t *testing.T) {
			reviewer := &apiTokenReviewer{requestErr: c.requestErr, reviewErr: c.reviewErr, status: c.status}
			r := &AgentReconciler{Client: reviewer.client(t), CetiAdmin: provider}
			instance := agent.DeepCopy()
			refusal := r.checkCetiAdminAPIToken(context.Background(), instance)
			condition := meta.FindStatusCondition(instance.Status.Conditions, api.ConditionKubernetesAPIReady)
			if condition == nil || condition.Status != c.want || condition.Reason != c.reason {
				t.Fatalf("condition = %+v, want %s %s", condition, c.want, c.reason)
			}
			if (refusal != "") != (c.want == metav1.ConditionFalse) || (refusal != "" && refusal != condition.Message) {
				t.Fatalf("refusal %q does not match the condition %+v", refusal, condition)
			}
			if reviewer.requested == nil || reviewer.requestedFor != account || !slices.Equal(reviewer.requested.Spec.Audiences, []string{"kubernetes-api"}) ||
				ptr.Deref(reviewer.requested.Spec.ExpirationSeconds, 0) != cetiadmin.TokenExpirationSeconds {
				t.Fatalf("the operator did not request a ten-minute token of %s for the configured audience: %+v", account, reviewer.requested)
			}
			if c.requestErr == nil && !slices.Equal(reviewer.reviewed, []string{"synthetic-token"}) {
				t.Fatalf("the requested token was not reviewed: %v", reviewer.reviewed)
			}
			if strings.Contains(condition.Message, "synthetic-token") {
				t.Fatal("the condition shows the token")
			}
			if c.want == metav1.ConditionFalse && (!strings.Contains(refusal, "audience kubernetes-api") || !strings.Contains(refusal, "cetiadmin.kubernetes.apiAudience")) {
				t.Fatalf("the refusal does not name the audience and the setting: %s", refusal)
			}
			if c.name == "refused" && !strings.Contains(refusal, "target audiences") {
				t.Fatalf("the refusal drops the answer of the review: %s", refusal)
			}
		})
	}
	t.Run("other Agents", func(t *testing.T) {
		reviewer := &apiTokenReviewer{}
		r := &AgentReconciler{Client: reviewer.client(t), CetiAdmin: provider}
		other := agent.DeepCopy()
		other.UID = "ordinary-uid"
		if refusal := r.checkCetiAdminAPIToken(context.Background(), other); refusal != "" || reviewer.requested != nil ||
			meta.FindStatusCondition(other.Status.Conditions, api.ConditionKubernetesAPIReady) != nil {
			t.Fatal("an ordinary Agent got a token check")
		}
		r.CetiAdmin = nil
		if refusal := r.checkCetiAdminAPIToken(context.Background(), agent.DeepCopy()); refusal != "" || reviewer.requested != nil {
			t.Fatal("an operator without CetiAdmin checked a token")
		}
	})
	// A check that could not run keeps the refusal of the same ServiceAccount
	// and audience until a review accepts the token, but not the refusal of
	// another audience.
	t.Run("a check that could not run after a refusal", func(t *testing.T) {
		r := &AgentReconciler{Client: (&apiTokenReviewer{status: authenticationv1.TokenReviewStatus{Error: refusedReview}}).client(t), CetiAdmin: provider}
		instance := agent.DeepCopy()
		refusal := r.checkCetiAdminAPIToken(context.Background(), instance)
		refused := *meta.FindStatusCondition(instance.Status.Conditions, api.ConditionKubernetesAPIReady)
		for _, failed := range []*apiTokenReviewer{{requestErr: errors.New("synthetic forbidden")}, {reviewErr: errors.New("synthetic unavailable")}} {
			r.Client = failed.client(t)
			kept := r.checkCetiAdminAPIToken(context.Background(), instance)
			if condition := meta.FindStatusCondition(instance.Status.Conditions, api.ConditionKubernetesAPIReady); kept != refusal || *condition != refused {
				t.Fatalf("refusal %q, condition %+v; want the earlier refusal %+v", kept, condition, refused)
			}
		}
		other := instance.DeepCopy()
		meta.FindStatusCondition(other.Status.Conditions, api.ConditionKubernetesAPIReady).Message = strings.Replace(refusal, "audience kubernetes-api", "audience api://other", 1)
		r.Client = (&apiTokenReviewer{reviewErr: errors.New("synthetic unavailable")}).client(t)
		if kept := r.checkCetiAdminAPIToken(context.Background(), other); kept != "" ||
			meta.FindStatusCondition(other.Status.Conditions, api.ConditionKubernetesAPIReady).Status != metav1.ConditionUnknown {
			t.Fatalf("the refusal of another audience was kept: %q", kept)
		}
		r.Client = (&apiTokenReviewer{status: authenticationv1.TokenReviewStatus{Authenticated: true, User: authenticationv1.UserInfo{Username: username}}}).client(t)
		if kept := r.checkCetiAdminAPIToken(context.Background(), instance); kept != "" ||
			!meta.IsStatusConditionTrue(instance.Status.Conditions, api.ConditionKubernetesAPIReady) {
			t.Fatalf("an accepted token did not end the refusal: %q", kept)
		}
	})
}

// A running CetiAdmin whose API token the API server refuses is not Ready: the
// phase is Failed, Ready names the refusal, one Warning event reports it, and
// the operator checks again within ten minutes. It is Ready again once the API
// server accepts the token.
func TestRefusedAPITokenFailsTheRunningCetiAdmin(t *testing.T) {
	f := newDeployedAgent(t)
	ctx := context.Background()
	refusal := "The API server refuses the token of ServiceAccount cetirun-alice/cetirun-alice for audience kubernetes-api"
	checks := 0
	f.r.cetiAdminTokenCheck = func(_ context.Context, instance *api.Agent) string {
		checks++
		if refusal != "" {
			setCondition(&instance.Status.Conditions, api.ConditionKubernetesAPIReady, metav1.ConditionFalse, "APITokenRefused", refusal)
		}
		return refusal
	}
	for pass := range 2 {
		f.verificationDue(t)
		result, err := f.r.Reconcile(ctx, f.req)
		if err != nil || result.RequeueAfter != 10*time.Minute {
			t.Fatalf("pass %d: result = %+v, error = %v; want a check again within ten minutes", pass, result, err)
		}
		current := f.agent(t)
		ready := meta.FindStatusCondition(current.Status.Conditions, api.ConditionReady)
		if current.Status.Phase != api.PhaseFailed || ready == nil || ready.Status != metav1.ConditionFalse ||
			ready.Reason != "KubernetesAPITokenRefused" || ready.Message != refusal {
			t.Fatalf("pass %d: phase %s, Ready %+v; want Failed and the refusal", pass, current.Status.Phase, ready)
		}
		var want []string
		if pass == 0 {
			want = []string{"Warning KubernetesAPITokenRefused " + refusal}
		}
		if warnings := f.warnings(); !slices.Equal(warnings, want) {
			t.Fatalf("pass %d: warning events = %q, want %q", pass, warnings, want)
		}
	}
	refusal = ""
	f.verificationDue(t)
	if _, err := f.r.Reconcile(ctx, f.req); err != nil {
		t.Fatal(err)
	}
	current := f.agent(t)
	if current.Status.Phase != api.PhaseReady || !meta.IsStatusConditionTrue(current.Status.Conditions, api.ConditionReady) || checks != 3 {
		t.Fatalf("an accepted token did not make the Agent Ready again: phase %s, checks %d", current.Status.Phase, checks)
	}
}

// A CetiAdmin whose token the API server refuses again for the same
// ServiceAccount and audience keeps its status for ten minutes, also when the
// API server words its answer differently. Its own status event then does not
// start the next check before the timer. A refusal of another audience is
// written at once, with a Warning event.
func TestARepeatedAPITokenRefusalKeepsTheStatus(t *testing.T) {
	f := newDeployedAgent(t)
	ctx := context.Background()
	refusal, reviews := "The API server refuses the token of ServiceAccount cetirun-alice/cetirun-alice for audience kubernetes-api", 0
	f.r.cetiAdminTokenCheck = func(_ context.Context, instance *api.Agent) string {
		reviews++
		message := fmt.Sprintf("%s%sreview %d", refusal, apiTokenReviewAnswer, reviews)
		setCondition(&instance.Status.Conditions, api.ConditionKubernetesAPIReady, metav1.ConditionFalse, "APITokenRefused", message)
		return message
	}
	reconcile := func(step string) *api.Agent {
		t.Helper()
		if result, err := f.r.Reconcile(ctx, f.req); err != nil || result.RequeueAfter != 10*time.Minute {
			t.Fatalf("%s: result = %+v, error = %v; want a check again in ten minutes", step, result, err)
		}
		return f.agent(t)
	}
	f.verificationDue(t)
	failed := reconcile("first refusal")
	if warnings := f.warnings(); failed.Status.Phase != api.PhaseFailed || len(warnings) != 1 {
		t.Fatalf("phase %s, warning events %q; want Failed and one Warning event", failed.Status.Phase, warnings)
	}
	for pass := range 3 {
		if current := reconcile(fmt.Sprintf("pass %d", pass)); current.ResourceVersion != failed.ResourceVersion {
			t.Fatalf("pass %d: the repeated refusal changed the status from %+v to %+v", pass, failed.Status, current.Status)
		}
	}
	// Ten minutes after the last status write, the latest answer is written once.
	stale := f.agent(t)
	stale.Status.LastReconcileTime = &metav1.Time{Time: time.Now().Add(-11 * time.Minute)}
	if err := f.r.Status().Update(ctx, stale); err != nil {
		t.Fatal(err)
	}
	renewed := reconcile("ten minutes later")
	ready := meta.FindStatusCondition(renewed.Status.Conditions, api.ConditionReady)
	if time.Since(renewed.Status.LastReconcileTime.Time) > time.Minute || !strings.HasSuffix(ready.Message, fmt.Sprintf("review %d", reviews)) {
		t.Fatalf("last reconcile %v, Ready %q; want the latest answer now", renewed.Status.LastReconcileTime, ready.Message)
	}
	if current := reconcile("after the renewal"); current.ResourceVersion != renewed.ResourceVersion {
		t.Fatal("the renewed refusal changed the status again")
	}
	if warnings := f.warnings(); len(warnings) != 0 {
		t.Fatalf("a repeated refusal recorded warning events %q", warnings)
	}
	refusal = strings.Replace(refusal, "audience kubernetes-api", "audience api://other", 1)
	if current := reconcile("another audience"); !strings.HasPrefix(meta.FindStatusCondition(current.Status.Conditions, api.ConditionReady).Message, refusal) {
		t.Fatal("the refusal of another audience was not written")
	}
	if warnings := f.warnings(); len(warnings) != 1 || !strings.Contains(warnings[0], "api://other") {
		t.Fatalf("warning events %q; want one for the other audience", warnings)
	}
}
