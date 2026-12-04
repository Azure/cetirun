// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"fmt"
	"strings"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/cetiadmin"
	authenticationv1 "k8s.io/api/authentication/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/log"
)

// checkCetiAdminAPIToken asks the API server whether it accepts the Kubernetes
// API token of CetiAdmin, and reports the answer in KubernetesAPIReady. Other
// Agents are left alone. The operator requests a ten-minute token of the
// CetiAdmin ServiceAccount for the configured audience, as the kubelet does for
// the Pod, and reviews it. A TokenReview without its own audiences checks the
// token against the audiences of the API server, as a request with the token
// does. The token is neither stored nor logged. It returns the message of a
// refusal, or "" when the API server accepts the token or the check could not
// run. A check that could not run keeps an earlier refusal of the same
// ServiceAccount and audience, because no review has accepted the token since;
// otherwise it leaves the condition Unknown.
func (r *AgentReconciler) checkCetiAdminAPIToken(ctx context.Context, instance *api.Agent) string {
	if r.CetiAdmin == nil {
		return ""
	}
	binding, managed, err := r.CetiAdmin.BindingForAgent(ctx, instance)
	if !managed || err != nil {
		return ""
	}
	record, audience := binding.Record(), binding.Config().Kubernetes.APIAudience
	account := &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: record.ServiceAccount.Name, Namespace: record.ServiceAccount.Namespace}}
	refusal := fmt.Sprintf("The API server refuses the token of ServiceAccount %s/%s for audience %s, so CetiAdmin cannot use the Kubernetes API. "+
		"Set cetiadmin.kubernetes.apiAudience to an audience that the API server accepts", account.Namespace, account.Name, audience)
	checkFailed := func(message string) string {
		if previous := meta.FindStatusCondition(instance.Status.Conditions, api.ConditionKubernetesAPIReady); previous != nil &&
			previous.Status == metav1.ConditionFalse && previous.Reason == "APITokenRefused" && sameAPITokenRefusal(previous.Message, refusal) {
			log.FromContext(ctx).Info("Keeping the last refusal of the CetiAdmin API token", "reason", message)
			return previous.Message
		}
		setCondition(&instance.Status.Conditions, api.ConditionKubernetesAPIReady, metav1.ConditionUnknown, "APITokenCheckFailed", message)
		return ""
	}
	request := &authenticationv1.TokenRequest{Spec: authenticationv1.TokenRequestSpec{
		Audiences: []string{audience}, ExpirationSeconds: ptr.To(cetiadmin.TokenExpirationSeconds)}}
	if err := r.SubResource("token").Create(ctx, account, request); err != nil {
		return checkFailed(fmt.Sprintf("The operator could not request a token of ServiceAccount %s/%s to check it: %v", account.Namespace, account.Name, err))
	}
	token := request.Status.Token
	review := &authenticationv1.TokenReview{Spec: authenticationv1.TokenReviewSpec{Token: token}}
	if err := r.Create(ctx, review); err != nil {
		return checkFailed(fmt.Sprintf("The operator could not have the token of ServiceAccount %s/%s reviewed: %v", account.Namespace, account.Name, err))
	}
	username := "system:serviceaccount:" + account.Namespace + ":" + account.Name
	if review.Status.Authenticated && review.Status.User.Username == username {
		setCondition(&instance.Status.Conditions, api.ConditionKubernetesAPIReady, metav1.ConditionTrue, "APITokenAccepted",
			fmt.Sprintf("The API server accepts the token of ServiceAccount %s/%s for audience %s", account.Namespace, account.Name, audience))
		return ""
	}
	if reason := strings.Join(strings.Fields(review.Status.Error), " "); reason != "" && (token == "" || !strings.Contains(reason, token)) {
		if len(reason) > 300 {
			reason = reason[:300]
		}
		refusal += apiTokenReviewAnswer + reason
	}
	setCondition(&instance.Status.Conditions, api.ConditionKubernetesAPIReady, metav1.ConditionFalse, "APITokenRefused", refusal)
	return refusal
}

// apiTokenReviewAnswer begins the answer of the API server in a refusal.
const apiTokenReviewAnswer = ". The review answered: "

// sameAPITokenRefusal reports whether two refusals name the same
// ServiceAccount and audience. Their answers from the API server can differ in
// wording between reviews.
func sameAPITokenRefusal(a, b string) bool {
	a, _, _ = strings.Cut(a, apiTokenReviewAnswer)
	b, _, _ = strings.Cut(b, apiTokenReviewAnswer)
	return a == b
}

// restoreCondition gives a condition back an earlier value, with its
// transition time.
func restoreCondition(conditions []metav1.Condition, earlier metav1.Condition) {
	for i := range conditions {
		if conditions[i].Type == earlier.Type {
			conditions[i] = earlier
		}
	}
}
