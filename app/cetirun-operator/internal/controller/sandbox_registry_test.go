// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package controller

import (
	"context"
	"reflect"
	"slices"
	"strings"
	"testing"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/egresscapture"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/ingressmtls"
	w "github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxworkload"
	"github.com/Azure/CetiRun/app/internal/registryauth"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

func reconciledRegistryFixture(t *testing.T, kind string, setup ...func(*AgentReconciler, client.Client)) (*nativeSandboxFixture, *corev1.Secret) {
	t.Helper()
	f, _ := newUnreconciledSandboxRuntimeFixture(t, true, nil, true, kind, true, false, setup...)
	ctx := context.Background()
	agent := f.current(t)
	agent.Spec.Agent.RegistrySecretRef = &api.RegistrySecretRef{Name: "registry-source-example"}
	if agent.Annotations == nil {
		agent.Annotations = map[string]string{}
	}
	agent.Annotations[registryauth.Operation] = "synthetic-operation"
	if err := f.kube.Update(ctx, agent); err != nil {
		t.Fatal(err)
	}
	raw, err := registryauth.Encode(*agent.Spec.Agent.Image,
		registryauth.Credentials{Username: "example", Password: "synthetic-token"})
	if err != nil {
		t.Fatal(err)
	}
	source := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{
			Name: agent.Spec.Agent.RegistrySecretRef.Name, Namespace: f.r.registryNamespace(),
			OwnerReferences: []metav1.OwnerReference{registryauth.Owner(agent)}, Labels: registryauth.Labels(agent.UID),
			Annotations: map[string]string{registryauth.Operation: agent.Annotations[registryauth.Operation]},
		},
		Type: corev1.SecretTypeDockerConfigJson, Data: map[string][]byte{corev1.DockerConfigJsonKey: raw},
	}
	if err := f.kube.Create(ctx, source); err != nil {
		t.Fatal(err)
	}
	audit := &registryAuditClient{Client: f.kube}
	f.r.Client, f.r.APIReader = audit, audit
	return f, source
}

func TestReconciledSandboxRegistryColdStart(t *testing.T) {
	for _, kind := range []string{"openclaw", "hermes"} {
		for _, pinned := range []bool{false, true} {
			t.Run(kind+"/port-pinned="+map[bool]string{false: "false", true: "true"}[pinned], func(t *testing.T) {
				f, source := reconciledRegistryFixture(t, kind)
				ctx := context.Background()
				agent := f.current(t)
				if !pinned {
					agent.Spec.Agent.Port = nil
					if err := f.kube.Update(ctx, agent); err != nil {
						t.Fatal(err)
					}
					f.reconcileOK(t)
					if err := f.kube.Get(ctx, client.ObjectKey{Name: instanceNamespace(agent.Name)}, &corev1.Namespace{}); !apierrors.IsNotFound(err) {
						t.Fatalf("runtime defaulting created an unbootstrapped namespace: %v", err)
					}
				}
				for range 3 {
					f.reconcileOK(t)
				}
				agent = f.current(t)
				namespace := &corev1.Namespace{}
				if err := f.kube.Get(ctx, client.ObjectKey{Name: instanceNamespace(agent.Name)}, namespace); err != nil {
					t.Fatal(err)
				}
				if err := f.r.validateSandboxBootstrapNamespace(ctx, agent, namespace); err != nil {
					t.Fatal("private-image Agent lacks owned namespace bootstrap:", err)
				}
				name, err := registryauth.PullSecretName(agent.UID)
				if err != nil {
					t.Fatal(err)
				}
				target := &corev1.Secret{}
				key := client.ObjectKey{Namespace: namespace.Name, Name: name}
				if err := f.kube.Get(ctx, key, target); err != nil {
					t.Fatal(err)
				}
				if !registryauth.Owned(target, agent) || !reflect.DeepEqual(source.Data, target.Data) ||
					agent.Status.RegistryCredentials == nil || f.installer.stages != 1 {
					t.Fatal("cold private-image creation did not synchronize credentials and apply the common workload")
				}
				state := &corev1.ConfigMap{}
				if err := f.kube.Get(ctx, client.ObjectKey{Namespace: f.r.OperatorNamespace,
					Name: w.PodExpectationName(namespace.Name, namespace.UID)}, state); err != nil {
					t.Fatal(err)
				}
				expected, err := w.ReadReconcileExpectation(state)
				if err != nil {
					t.Fatal(err)
				}
				if !slices.ContainsFunc(expected.Sources, func(reference w.SourceReference) bool {
					return reference.Kind == "Secret" && reference.Namespace == namespace.Name && reference.Name == target.Name &&
						reference.UID == target.UID && reference.ResourceVersion == target.ResourceVersion
				}) || !slices.Equal(f.workload(t).Spec.Template.Spec.ImagePullSecrets, []corev1.LocalObjectReference{{Name: target.Name}}) {
					t.Fatal("published workload did not pin the exact owned image-pull Secret")
				}
				home := &corev1.PersistentVolumeClaim{}
				homeKey := client.ObjectKey{Namespace: namespace.Name, Name: f.r.SandboxPreparation.bootstrap.HomeClaimName}
				if err := f.kube.Get(ctx, homeKey, home); err != nil {
					t.Fatal(err)
				}
				pullUID, homeUID := target.UID, home.UID
				workload := f.workload(t)
				source.Data[corev1.DockerConfigJsonKey], err = registryauth.Encode(*agent.Spec.Agent.Image,
					registryauth.Credentials{Username: "example", Password: "rotated-synthetic-token"})
				if err != nil {
					t.Fatal(err)
				}
				if err := f.kube.Update(ctx, source); err != nil {
					t.Fatal(err)
				}
				f.reconcileOK(t)
				if err := f.kube.Get(ctx, key, target); err != nil {
					t.Fatal(err)
				}
				if err := f.kube.Get(ctx, homeKey, home); err != nil {
					t.Fatal(err)
				}
				if target.UID != pullUID || home.UID != homeUID || !reflect.DeepEqual(target.Data, source.Data) {
					t.Fatal("registry rotation did not preserve the owned pull Secret and HOME")
				}
				if current := f.workload(t); current.UID != workload.UID || !reflect.DeepEqual(current.Spec, workload.Spec) {
					t.Fatal("registry credential rotation changed the workload or its Pod template")
				}
			})
		}
	}
}

func TestReconciledSandboxRegistryRequiresBootstrap(t *testing.T) {
	for _, kind := range []string{"openclaw", "hermes"} {
		for _, failure := range []string{"bootstrap-unavailable", "unreceipted-namespace"} {
			t.Run(kind+"/"+failure, func(t *testing.T) {
				f, _ := reconciledRegistryFixture(t, kind)
				ctx := context.Background()
				agent := f.current(t)
				namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
					Name: instanceNamespace(agent.Name), OwnerReferences: []metav1.OwnerReference{registryauth.Owner(agent)},
				}}
				if failure == "bootstrap-unavailable" {
					f.r.SandboxPreparation.bootstrap = nil
				} else if err := f.kube.Create(ctx, namespace); err != nil {
					t.Fatal(err)
				}
				before := namespace.DeepCopy()
				for range 2 {
					if _, err := f.reconcile(); err == nil {
						t.Fatal("missing owned bootstrap was accepted")
					}
				}
				name, err := registryauth.PullSecretName(agent.UID)
				if err != nil {
					t.Fatal(err)
				}
				if err := f.kube.Get(ctx, client.ObjectKey{Namespace: namespace.Name, Name: name}, &corev1.Secret{}); !apierrors.IsNotFound(err) {
					t.Fatalf("credentials reached an unbootstrapped namespace: %v", err)
				}
				err = f.kube.Get(ctx, client.ObjectKeyFromObject(namespace), namespace)
				if failure == "bootstrap-unavailable" {
					if !apierrors.IsNotFound(err) {
						t.Fatalf("registry synchronization created a namespace without bootstrap: %v", err)
					}
				} else if err != nil || !reflect.DeepEqual(before, namespace) {
					t.Fatal("unreceipted namespace was changed or adopted")
				}
				f.assertNotReady(t)
			})
		}
	}
}

func TestReconciledSandboxRegistryWithManagedProxyControls(t *testing.T) {
	modes := []struct {
		name string
		mtls bool
		sni  bool
	}{
		{name: "fqdn-only", sni: true},
		{name: "mtls-only", mtls: true},
		{name: "both", mtls: true, sni: true},
	}
	for _, kind := range []string{"openclaw", "hermes"} {
		for _, mode := range modes {
			t.Run(kind+"/"+mode.name, func(t *testing.T) {
				options := []func(*AgentReconciler, client.Client){withNativeHomeAccessMode(t, corev1.ReadWriteOnce)}
				if mode.mtls {
					options = append(options, withIngressMTLS(t, kind))
				}
				if mode.sni {
					options = append(options, withObservedSNI(t, kind))
				}
				f, _ := reconciledRegistryFixture(t, kind, options...)
				ctx := context.Background()
				for range 3 {
					f.reconcileOK(t)
				}
				agent := f.current(t)
				if agent.Status.RegistryCredentials == nil || f.installer.stages != 1 {
					t.Fatalf("managed proxy Agent with registrySecretRef did not install: stages=%d conditions=%+v",
						f.installer.stages, agent.Status.Conditions)
				}
				if cond := meta.FindStatusCondition(agent.Status.Conditions, api.ConditionRegistryCredentialsReady); cond == nil || cond.Status != metav1.ConditionTrue {
					t.Fatalf("registry credentials were not ready: %+v", cond)
				}
				pullName, err := registryauth.PullSecretName(agent.UID)
				if err != nil {
					t.Fatal(err)
				}
				spec := f.workload(t).Spec.Template.Spec
				if !slices.Equal(spec.ImagePullSecrets, []corev1.LocalObjectReference{{Name: pullName}}) {
					t.Fatalf("expected pinned pull secret %q, got %+v", pullName, spec.ImagePullSecrets)
				}
				if mode.sni && !slices.ContainsFunc(spec.InitContainers, func(c corev1.Container) bool { return c.Name == egresscapture.InitContainerName }) {
					t.Fatal("observed-SNI capture initializer missing from workload")
				}
				if mode.mtls && !mode.sni && !slices.ContainsFunc(spec.Containers, func(c corev1.Container) bool { return c.Name == ingressmtls.ContainerName }) {
					t.Fatal("ingress mTLS sidecar missing from workload")
				}
				// Ensure the registry pull Secret is never mounted as a volume into any container.
				for _, vol := range spec.Volumes {
					if vol.Secret != nil && vol.Secret.SecretName == pullName {
						t.Fatalf("registry pull Secret %q was mounted as volume %q", pullName, vol.Name)
					}
				}
				_ = ctx
			})
		}
	}
}

func TestReconciledSandboxRegistryWithManagedProxyStillRejectsUnauthorizedSurfacesAndRBAC(t *testing.T) {
	t.Run("rejects-user-extra-volume", func(t *testing.T) {
		f, _ := reconciledRegistryFixture(t, "hermes",
			withNativeHomeAccessMode(t, corev1.ReadWriteOnce),
			withObservedSNI(t, "hermes"),
		)
		ctx := context.Background()
		agent := f.current(t)
		agent.Spec.Helm.Values = map[string]runtime.RawExtension{
			"extraVolumes": {Raw: []byte(`[{"name":"user-extra","emptyDir":{}}]`)},
		}
		agent.Generation++
		if err := f.kube.Update(ctx, agent); err != nil {
			t.Fatal(err)
		}
		for range 3 {
			f.reconcileOK(t)
		}
		if f.installer.stages != 0 {
			t.Fatal("user-injected extraVolumes bypassed registry isolation")
		}
		cond := meta.FindStatusCondition(f.current(t).Status.Conditions, api.ConditionRegistryCredentialsReady)
		if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != "RegistryIsolationUnverified" {
			t.Fatalf("expected RegistryIsolationUnverified for user extraVolumes, got %+v", cond)
		}
	})

	t.Run("rejects-rbac-allowed-subject-access-review", func(t *testing.T) {
		f, _ := reconciledRegistryFixture(t, "hermes",
			withNativeHomeAccessMode(t, corev1.ReadWriteOnce),
			withObservedSNI(t, "hermes"),
		)
		audit := f.r.Client.(*registryAuditClient)
		audit.allow.Store(true)
		for range 2 {
			f.reconcileOK(t)
		}
		if f.installer.stages != 0 {
			t.Fatal("allowed SubjectAccessReview bypassed registry isolation with managed proxy")
		}
		cond := meta.FindStatusCondition(f.current(t).Status.Conditions, api.ConditionRegistryCredentialsReady)
		if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != "RegistryIsolationUnverified" {
			t.Fatalf("expected RegistryIsolationUnverified on SAR failure, got %+v", cond)
		}
		if !strings.Contains(cond.Message, "Registry credentials are not synchronized") {
			t.Fatalf("unexpected condition message: %+v", cond)
		}
	})
}
