// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package registryauth

import (
	"slices"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	authorizationv1 "k8s.io/api/authorization/v1"
	rbacv1 "k8s.io/api/rbac/v1"
)

// cetiAdminInstallation marks the objects that the Operator creates for
// CetiAdmin. CetiAdmin admission refuses every other writer of this marker.
const cetiAdminInstallation = "cetirun.microsoft.com/cetiadmin-installation-uid"

type cetiAdminGrant struct{ user, namespace string }

// The Operator gives CetiAdmin access to the namespace of each Agent only while
// CetiAdmin admission is ready, and admission narrows that access. SAR cannot
// evaluate admission, so verify each binding before accepting its access to
// another Agent. Only credentials of a Sandbox Agent get this exception. The
// Operator lets CetiAdmin read the Secrets of a standard Agent, and can bind it
// after this check.
func cetiAdminGrants(bindings []rbacv1.RoleBinding, agents map[string]*api.Agent, sourceNS, targetNS string) map[cetiAdminGrant]bool {
	grants := map[cetiAdminGrant]bool{}
	if target := agents[targetNS]; target == nil || target.Spec.SandboxRef == "" {
		return grants
	}
	for _, binding := range bindings {
		installation := binding.Annotations[cetiAdminInstallation]
		if binding.Namespace == sourceNS || binding.Namespace == targetNS ||
			installation == "" || len(binding.Subjects) != 1 || len(binding.OwnerReferences) != 1 {
			continue
		}
		account := binding.Subjects[0]
		admin, agent := agents[account.Namespace], agents[binding.Namespace]
		if admin != nil && admin.Annotations[cetiAdminInstallation] == installation &&
			account == (rbacv1.Subject{Kind: rbacv1.ServiceAccountKind, Namespace: account.Namespace, Name: "cetirun-" + admin.Name}) &&
			agent != nil && binding.OwnerReferences[0] == Owner(agent) {
			grants[cetiAdminGrant{"system:serviceaccount:" + account.Namespace + ":" + account.Name, binding.Namespace}] = true
		}
	}
	return grants
}

// cetiAdminAccess lists the access that cannot reach the credentials of another
// Agent. Admission denies that CetiAdmin creates Secrets or changes workloads,
// and exec reaches only a runtime identity that is checked on its own.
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
