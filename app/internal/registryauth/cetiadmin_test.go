// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package registryauth

import (
	"context"
	"slices"
	"strings"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	authorizationv1 "k8s.io/api/authorization/v1"
	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func TestIsolationAcceptsOnlyBoundCetiAdminAccess(t *testing.T) {
	accepted := []string{"bound", "standard-agent", "same-standard-agent", "deleted-admin"}
	for _, test := range slices.Concat(accepted, []string{"unmarked", "admin-marker", "binding-marker", "installation", "binding-owner", "extra-owner", "other-account", "extra-subject", "ordinary-binding",
		"same-sandbox-status", "same-policy", "same-held", "same-missing-team", "same-missing-namespace", "same-stale-owner",
		"same-agent", "same-standard-agent-unmarked", "source", "other-namespace", "secret-delete", "pod-create", "exec-get", "workload-create", "token-mint", "wildcard"}) {
		t.Run(test, func(t *testing.T) {
			admin := &api.Agent{ObjectMeta: metav1.ObjectMeta{Name: "operations", UID: "admin-uid", Annotations: map[string]string{cetiAdminInstallation: "installation-uid"}}}
			agent := &api.Agent{ObjectMeta: metav1.ObjectMeta{Name: "example", UID: "example-uid"}, Spec: api.AgentSpec{SandboxRef: "sandbox"}}
			namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "cetirun-example", UID: "example-ns-uid"}}
			other := &api.Agent{ObjectMeta: metav1.ObjectMeta{Name: "other", UID: "other-uid"}}
			// The name of an Agent can collide with the credential namespace.
			collision := &api.Agent{ObjectMeta: metav1.ObjectMeta{Name: strings.TrimPrefix(DefaultNamespace, "cetirun-"), UID: "collision-uid"}}
			role := &rbacv1.ClusterRole{ObjectMeta: metav1.ObjectMeta{Name: "cetiadmin-runtime"}, Rules: []rbacv1.PolicyRule{
				{APIGroups: []string{""}, Resources: []string{"secrets"}, Verbs: []string{"get", "list", "watch", "create", "update", "patch"}},
				{APIGroups: []string{""}, Resources: []string{"pods/exec"}, Verbs: []string{"create"}},
				{APIGroups: []string{"apps"}, Resources: []string{"statefulsets", "deployments"}, Verbs: []string{"update", "patch"}},
			}}
			binding := &rbacv1.RoleBinding{ObjectMeta: metav1.ObjectMeta{Name: role.Name, Namespace: "cetirun-other", OwnerReferences: []metav1.OwnerReference{Owner(other)},
				Annotations: map[string]string{cetiAdminInstallation: "installation-uid"}},
				Subjects: []rbacv1.Subject{{Kind: "ServiceAccount", Namespace: "cetirun-operations", Name: "cetirun-operations"}},
				RoleRef:  rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: role.Name}}
			second := &rbacv1.RoleBinding{ObjectMeta: metav1.ObjectMeta{Name: "second", Namespace: binding.Namespace}, RoleRef: binding.RoleRef}
			if strings.HasPrefix(test, "same-") {
				agent.Spec.SandboxRef = ""
				binding.Namespace, binding.OwnerReferences = namespace.Name, []metav1.OwnerReference{Owner(agent)}
			}
			// Only the RBAC inventory finds a named grant other than get.
			named := []rbacv1.PolicyRule{{APIGroups: []string{""}, Resources: []string{"secrets"}, ResourceNames: []string{"registry-source-example"}, Verbs: []string{"patch"}}}
			switch test {
			case "standard-agent":
				agent.Spec.SandboxRef = ""
			case "same-sandbox-status":
				agent.Status.Sandbox = &api.SandboxStatus{}
			case "same-policy":
				agent.Status.Policy = &api.PolicyStatus{}
			case "same-held":
				agent.Finalizers = []string{api.SandboxHoldFinalizer}
			case "same-missing-team":
				agent.Spec.Team = "missing"
			case "same-missing-namespace":
				namespace.Name = "cetirun-other"
			case "deleted-admin":
				binding.Subjects[0].Namespace, binding.Subjects[0].Name = "cetirun-deleted", "cetirun-deleted"
			case "unmarked":
				admin.Annotations, binding.Annotations = nil, nil
			case "admin-marker":
				admin.Annotations = nil
			case "binding-marker", "same-standard-agent-unmarked":
				binding.Annotations = nil
			case "installation":
				binding.Annotations[cetiAdminInstallation] = "previous-uid"
			case "binding-owner", "same-stale-owner":
				binding.OwnerReferences[0].UID = "previous-uid"
			case "extra-owner":
				binding.OwnerReferences = append(binding.OwnerReferences, Owner(admin))
			case "other-account":
				binding.Subjects[0].Name = "default"
			case "extra-subject":
				binding.Subjects = append(binding.Subjects, rbacv1.Subject{APIGroup: rbacv1.GroupName, Kind: "User", Name: "example"})
			case "ordinary-binding":
				second.Subjects = []rbacv1.Subject{{Kind: "ServiceAccount", Namespace: "cetirun-other", Name: "cetirun-other"}}
			case "same-agent":
				agent.Spec.SandboxRef = "sandbox"
				role.Rules = named
			case "source":
				binding.Namespace, binding.OwnerReferences, role.Rules = DefaultNamespace, []metav1.OwnerReference{Owner(collision)}, named
			case "other-namespace":
				binding.Namespace = "platform"
			case "secret-delete":
				role.Rules[0].Verbs = []string{"delete"}
			case "pod-create":
				role.Rules[1].Resources = []string{"pods"}
			case "exec-get":
				role.Rules[1].Verbs = []string{"get"}
			case "workload-create":
				role.Rules[2].Verbs = []string{"create"}
			case "token-mint":
				role.Rules[1].Resources = []string{"serviceaccounts/token"}
			case "wildcard":
				role.Rules = []rbacv1.PolicyRule{{APIGroups: []string{"*"}, Resources: []string{"*"}, Verbs: []string{"*"}}}
			}
			c := fake.NewClientBuilder().WithScheme(isolationScheme(t)).WithObjects(admin, agent, namespace, other, collision, role, binding, second).
				WithInterceptorFuncs(interceptor.Funcs{Create: func(_ context.Context, _ client.WithWatch, object client.Object, _ ...client.CreateOption) error {
					review := object.(*authorizationv1.SubjectAccessReview)
					access := review.Spec.ResourceAttributes
					resource := access.Resource
					if access.Subresource != "" {
						resource += "/" + access.Subresource
					}
					contains := func(items []string, item string) bool {
						return slices.Contains(items, "*") || slices.Contains(items, item)
					}
					review.Status.Allowed = access.Namespace == binding.Namespace &&
						slices.ContainsFunc(slices.Concat(binding.Subjects, second.Subjects), func(s rbacv1.Subject) bool {
							return review.Spec.User == "system:serviceaccount:"+s.Namespace+":"+s.Name
						}) &&
						slices.ContainsFunc(role.Rules, func(rule rbacv1.PolicyRule) bool {
							return contains(rule.APIGroups, access.Group) && contains(rule.Resources, resource) && contains(rule.Verbs, access.Verb) &&
								(len(rule.ResourceNames) == 0 || slices.Contains(rule.ResourceNames, access.Name))
						})
					return nil
				}}).Build()
			err := CheckIsolation(context.Background(), c, DefaultNamespace, "cetirun-example", "default", "registry-source-example")
			if (err == nil) != slices.Contains(accepted, test) {
				t.Fatalf("CetiAdmin isolation result: %v", err)
			}
		})
	}
}
