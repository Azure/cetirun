// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package registryauth

import (
	"context"
	"slices"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	authorizationv1 "k8s.io/api/authorization/v1"
	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// cetiAdminInstallation marks the objects that the Operator creates for
// CetiAdmin. CetiAdmin admission refuses every other writer of this marker.
const cetiAdminInstallation = "cetirun.microsoft.com/cetiadmin-installation-uid"

type cetiAdminGrant struct{ user, namespace string }

// The Operator gives CetiAdmin access to the namespace of each Agent only while
// CetiAdmin admission is ready, and admission narrows that access. SAR cannot
// evaluate admission, so verify each binding before accepting its access. By
// design, CetiAdmin can read the Secrets of a standard Agent, but not those of
// a Sandbox Agent.
func cetiAdminGrants(ctx context.Context, c client.Reader, bindings []rbacv1.RoleBinding, agents map[string]*api.Agent, sourceNS, targetNS string) map[cetiAdminGrant]bool {
	grants := map[cetiAdminGrant]bool{}
	for _, binding := range bindings {
		installation, agent := binding.Annotations[cetiAdminInstallation], agents[binding.Namespace]
		if agent == nil || binding.Namespace == sourceNS ||
			installation == "" || len(binding.Subjects) != 1 || len(binding.OwnerReferences) != 1 {
			continue
		}
		account := binding.Subjects[0]
		admin := agents[account.Namespace]
		if admin != nil && admin.Annotations[cetiAdminInstallation] == installation &&
			account == (rbacv1.Subject{Kind: rbacv1.ServiceAccountKind, Namespace: account.Namespace, Name: "cetirun-" + admin.Name}) &&
			binding.OwnerReferences[0] == Owner(agent) &&
			(binding.Namespace != targetNS || standardCetiAdminTarget(ctx, c, agent, targetNS)) {
			grants[cetiAdminGrant{"system:serviceaccount:" + account.Namespace + ":" + account.Name, binding.Namespace}] = true
		}
	}
	return grants
}

// Match ResolveRuntimeTarget in the Operator. A Team or namespace can become
// protected before the Operator replaces the old standard Agent binding.
func standardCetiAdminTarget(ctx context.Context, c client.Reader, agent *api.Agent, namespace string) bool {
	if agent.Spec.SandboxRef != "" || agent.Status.Sandbox != nil || agent.Status.Policy != nil ||
		slices.Contains(agent.Finalizers, api.SandboxHoldFinalizer) {
		return false
	}
	ns := &corev1.Namespace{}
	if c.Get(ctx, client.ObjectKey{Name: namespace}, ns) != nil || ns.UID == "" || ns.DeletionTimestamp != nil ||
		ns.Labels["cetirun.microsoft.com/sandbox-protected"] == "true" {
		return false
	}
	if agent.Spec.Team == "" {
		return true
	}
	team := &api.Team{}
	return c.Get(ctx, client.ObjectKey{Name: agent.Spec.Team}, team) == nil && team.UID != "" &&
		team.DeletionTimestamp == nil && !team.Spec.PolicyConfigured()
}

// cetiAdminAccess lists the access that cannot reach credentials outside its
// namespace. Admission denies that CetiAdmin creates Secrets or changes
// workloads, and exec reaches only a runtime identity that is checked on its own.
func cetiAdminAccess(access authorizationv1.ResourceAttributes) bool {
	switch access.Group + "/" + access.Resource + "/" + access.Subresource {
	case "/secrets/":
		return slices.Contains([]string{"get", "list", "watch", "create", "update", "patch"}, access.Verb)
	case "/pods/exec":
		return access.Verb == "create"
	case "apps/deployments/", "apps/statefulsets/":
		return access.Verb == "update" || access.Verb == "patch"
	}
	return false
}
