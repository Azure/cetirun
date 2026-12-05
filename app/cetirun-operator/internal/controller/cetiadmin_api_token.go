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
// Agents do not have the condition. The operator requests a ten-minute token of
// the CetiAdmin ServiceAccount for the configured audience, as the kubelet does
// for the Pod, and reviews it. A TokenReview without its own audiences checks
// the token against the audiences of the API server, as a request with the
// token does. The tokens are neither stored nor logged.
//
// An API server that cannot check tokens also leaves a token unauthenticated.
// When the token is not authenticated, the operator therefore requests a
// control token of the same ServiceAccount for the audiences of the API server,
// and has the API server review the control token, the token again, and the
// control token again. A refusal is established when the API server
// authenticates the token as another identity, or when it does not
// authenticate the token in the second review although it authenticates the
// control token in the reviews before and after it. A token that the second
// review accepts is accepted. A check that establishes nothing, like a check
// that could not run, keeps an earlier refusal of the same ServiceAccount and
// audience, because no review has accepted the token since; otherwise it leaves
// the condition Unknown.
//
// It returns the message of the refusal, or "" when the API server accepts the
// token or no refusal is established. It returns an error when the binding of
// the CetiAdmin Agent cannot be read, so that the caller tries again without
// publishing Ready.
func (r *AgentReconciler) checkCetiAdminAPIToken(ctx context.Context, instance *api.Agent) (string, error) {
	if r.CetiAdmin == nil {
		meta.RemoveStatusCondition(&instance.Status.Conditions, api.ConditionKubernetesAPIReady)
		return "", nil
	}
	binding, managed, err := r.CetiAdmin.BindingForAgent(ctx, instance)
	if !managed {
		// An Agent that CetiAdmin does not manage keeps no earlier answer: the
		// condition holds a refusal only while the operator checks the token.
		meta.RemoveStatusCondition(&instance.Status.Conditions, api.ConditionKubernetesAPIReady)
		return "", nil
	}
	if err != nil {
		return "", fmt.Errorf("read the CetiAdmin binding for the API token check: %w", err)
	}
	record, audience := binding.Record(), binding.Config().Kubernetes.APIAudience
	account := &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: record.ServiceAccount.Name, Namespace: record.ServiceAccount.Namespace}}
	username := "system:serviceaccount:" + account.Namespace + ":" + account.Name
	refusal := fmt.Sprintf("The API server refuses the token of ServiceAccount %s/%s for audience %s, so CetiAdmin cannot use the Kubernetes API. "+
		"Set cetiadmin.kubernetes.apiAudience to an audience that the API server accepts", account.Namespace, account.Name, audience)
	inconclusive := func(message string) string {
		if previous := meta.FindStatusCondition(instance.Status.Conditions, api.ConditionKubernetesAPIReady); previous != nil &&
			previous.Status == metav1.ConditionFalse && previous.Reason == "APITokenRefused" && sameAPITokenRefusal(previous.Message, refusal) {
			log.FromContext(ctx).Info("Keeping the last refusal of the CetiAdmin API token", "reason", message)
			return previous.Message
		}
		setCondition(&instance.Status.Conditions, api.ConditionKubernetesAPIReady, metav1.ConditionUnknown, "APITokenCheckFailed", message)
		return ""
	}
	// requestToken requests a ten-minute token of the ServiceAccount for
	// audiences, or for the audiences of the API server when there are none.
	requestToken := func(audiences []string) (string, error) {
		request := &authenticationv1.TokenRequest{Spec: authenticationv1.TokenRequestSpec{
			Audiences: audiences, ExpirationSeconds: ptr.To(cetiadmin.TokenExpirationSeconds)}}
		if err := r.SubResource("token").Create(ctx, account, request); err != nil {
			return "", fmt.Errorf("The operator could not request a token of ServiceAccount %s/%s to check it: %v", account.Namespace, account.Name, err)
		}
		return request.Status.Token, nil
	}
	reviewToken := func(token string) (authenticationv1.TokenReviewStatus, error) {
		tokenReview := &authenticationv1.TokenReview{Spec: authenticationv1.TokenReviewSpec{Token: token}}
		if err := r.Create(ctx, tokenReview); err != nil {
			return authenticationv1.TokenReviewStatus{}, fmt.Errorf(
				"The operator could not have the token of ServiceAccount %s/%s reviewed: %v", account.Namespace, account.Name, err)
		}
		return tokenReview.Status, nil
	}
	token, err := requestToken([]string{audience})
	if err != nil {
		return inconclusive(err.Error()), nil
	}
	status, err := reviewToken(token)
	if err != nil {
		return inconclusive(err.Error()), nil
	}
	if !status.Authenticated {
		controlToken, err := requestToken(nil)
		if err != nil {
			return inconclusive(err.Error()), nil
		}
		// controlFailure reviews the control token. It returns why the API server
		// cannot check the tokens of the ServiceAccount, or "" when it can.
		controlFailure := func() string {
			control, err := reviewToken(controlToken)
			if err != nil {
				return err.Error()
			}
			if control.Authenticated && control.User.Username == username {
				return ""
			}
			message := fmt.Sprintf("The API server authenticates neither the token of ServiceAccount %s/%s for audience %s nor its token "+
				"for the audiences of the API server, so the operator cannot check the audience", account.Namespace, account.Name, audience)
			if detail := reviewAnswer(control.Error, controlToken); detail != "" {
				message += apiTokenReviewAnswer + detail
			}
			return message
		}
		// The API server may have been unable to check the token only for a
		// while, so the answer that counts is the one between two answers
		// that show that it can check tokens.
		if failure := controlFailure(); failure != "" {
			return inconclusive(failure), nil
		}
		if status, err = reviewToken(token); err != nil {
			return inconclusive(err.Error()), nil
		}
		if !status.Authenticated {
			if failure := controlFailure(); failure != "" {
				return inconclusive(failure), nil
			}
		}
	}
	if status.Authenticated && status.User.Username == username {
		setCondition(&instance.Status.Conditions, api.ConditionKubernetesAPIReady, metav1.ConditionTrue, "APITokenAccepted",
			fmt.Sprintf("The API server accepts the token of ServiceAccount %s/%s for audience %s", account.Namespace, account.Name, audience))
		return "", nil
	}
	if answer := reviewAnswer(status.Error, token); answer != "" {
		refusal += apiTokenReviewAnswer + answer
	}
	setCondition(&instance.Status.Conditions, api.ConditionKubernetesAPIReady, metav1.ConditionFalse, "APITokenRefused", refusal)
	return refusal, nil
}

// keepAPITokenRefusal keeps a CetiAdmin Failed while KubernetesAPIReady reports
// a refusal of its API token, in a pass that observes only its workload: a
// ready Pod does not end the refusal, only a check that accepts the token does.
func keepAPITokenRefusal(instance *api.Agent) {
	condition := meta.FindStatusCondition(instance.Status.Conditions, api.ConditionKubernetesAPIReady)
	if condition != nil && condition.Status == metav1.ConditionFalse {
		instance.Status.Phase = api.PhaseFailed
		setCondition(&instance.Status.Conditions, api.ConditionReady, metav1.ConditionFalse, "KubernetesAPITokenRefused", condition.Message)
	}
}

// reviewAnswer is the error of a review on one line and at most 300 bytes
// long. An error that contains the reviewed token is left out.
func reviewAnswer(answer, token string) string {
	answer = strings.Join(strings.Fields(answer), " ")
	if answer == "" || (token != "" && strings.Contains(answer, token)) {
		return ""
	}
	if len(answer) > 300 {
		answer = answer[:300]
	}
	return answer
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
