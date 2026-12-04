// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

//go:build envtest

package controller_test

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/controller"
	"github.com/Azure/CetiRun/app/internal/registryauth"
	corev1 "k8s.io/api/core/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/discovery"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/envtest"
)

const initializationReviewRetainedOwner = "cetirun.microsoft.com/retained-initialization-owner"

func TestInitializationReviewLifecycleAPIServer(t *testing.T) {
	assets := os.Getenv("KUBEBUILDER_ASSETS")
	if assets == "" {
		t.Fatal("KUBEBUILDER_ASSETS must name the repository-pinned local envtest binaries")
	}
	if os.Getenv("USE_EXISTING_CLUSTER") == "true" {
		t.Fatal("initialization review tests refuse an existing cluster")
	}
	environment := &envtest.Environment{
		BinaryAssetsDirectory: assets, UseExistingCluster: ptr.To(false),
		CRDDirectoryPaths: []string{filepath.Join("..", "..", "config", "crd", "bases")},
		CRDs: []*apiextensionsv1.CustomResourceDefinition{{
			ObjectMeta: metav1.ObjectMeta{Name: "virtualservices.networking.istio.io"},
			Spec: apiextensionsv1.CustomResourceDefinitionSpec{
				Group: "networking.istio.io", Scope: apiextensionsv1.NamespaceScoped,
				Names: apiextensionsv1.CustomResourceDefinitionNames{Kind: "VirtualService", Plural: "virtualservices"},
				Versions: []apiextensionsv1.CustomResourceDefinitionVersion{{Name: "v1beta1", Served: true, Storage: true,
					Schema: &apiextensionsv1.CustomResourceValidation{OpenAPIV3Schema: &apiextensionsv1.JSONSchemaProps{
						Type: "object", Properties: map[string]apiextensionsv1.JSONSchemaProps{
							"spec": {Type: "object", XPreserveUnknownFields: ptr.To(true)},
						},
					}},
				}},
			},
		}},
		ErrorIfCRDPathMissing: true, ControlPlaneStartTimeout: 60 * time.Second,
		ControlPlaneStopTimeout: 30 * time.Second,
	}
	config, err := environment.Start()
	if err != nil {
		_ = environment.Stop()
		t.Fatal("start isolated initialization review API server:", err)
	}
	t.Cleanup(func() {
		if err := environment.Stop(); err != nil {
			t.Error("stop isolated initialization review API server:", err)
		}
	})
	config = rest.CopyConfig(config)
	config.Timeout, config.QPS, config.Burst = 5*time.Second, 100, 200
	tools, err := os.ReadFile(filepath.Join("..", "..", "..", "..", "scripts", "ci", "tools.json"))
	if err != nil {
		t.Fatal(err)
	}
	var pins struct {
		Envtest struct{ Version string } `json:"envtest"`
	}
	if err := json.Unmarshal(tools, &pins); err != nil {
		t.Fatal(err)
	}
	discover, err := discovery.NewDiscoveryClientForConfig(config)
	if err != nil {
		t.Fatal(err)
	}
	version, err := discover.ServerVersion()
	if err != nil {
		t.Fatal(err)
	}
	if pins.Envtest.Version == "" || version.GitVersion != "v"+pins.Envtest.Version {
		t.Fatalf("API-server semantics must use the repository pin: got %s, want v%s", version.GitVersion, pins.Envtest.Version)
	}
	storage, err := client.NewWithWatch(config, client.Options{Scheme: testScheme()})
	if err != nil {
		t.Fatal(err)
	}
	reader, err := client.New(config, client.Options{Scheme: storage.Scheme()})
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	if err := storage.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "cetirun-system"}}); err != nil {
		t.Fatal("create namespace for in-memory Gateway fixture:", err)
	}
	for _, runtime := range []api.AgentType{api.AgentTypeHermes, api.AgentTypeOpenClaw} {
		for _, transition := range []string{"ordinary", "suspended"} {
			t.Run(string(runtime)+"/"+transition, func(t *testing.T) {
				initializationReviewLifecycleAPI(t, ctx, storage, reader, runtime, transition)
			})
		}
	}
	t.Run("unrelated-finalizer", func(t *testing.T) {
		agent := initializationReviewAgent("review-unrelated-finalizer", api.AgentTypeHermes)
		agent.Finalizers = append(agent.Finalizers, "example.com/unrelated-cleanup")
		agent.Annotations = map[string]string{
			api.AnnotationInitializationPending:       "true",
			api.AnnotationInitializationWritesDrained: "true",
		}
		if err := storage.Create(ctx, agent); err != nil {
			t.Fatal(err)
		}
		namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
			Name:            "cetirun-" + agent.Name,
			OwnerReferences: []metav1.OwnerReference{registryauth.Owner(agent)},
			Finalizers:      []string{api.FinalizerInitializationWriter},
		}}
		if err := storage.Create(ctx, namespace); err != nil {
			t.Fatal(err)
		}
		beforeAgent := initializationWriterRead(t, reader, agent).(*api.Agent)
		beforeNamespace := initializationWriterRead(t, reader, namespace)
		if !reflect.DeepEqual(beforeAgent.Status, api.AgentStatus{}) {
			t.Fatal("unrelated-finalizer fixture must have no provisioning progress")
		}
		for range 2 {
			hc := &fakeHelmClient{}
			r := initializationReviewReconciler(interceptor.NewClient(storage, initializationWriterRejectMutations(t)), reader, hc)
			result, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
			if err != nil || result.RequeueAfter <= 0 {
				t.Fatalf("unrelated finalizer must not restore failed initialization: %+v %v", result, err)
			}
			initializationWriterAssertUnchanged(t, reader, beforeAgent, beforeNamespace)
			initializationWriterAssertNoHelm(t, hc)
		}
	})
}

func initializationReviewAgent(name string, runtime api.AgentType) *api.Agent {
	return &api.Agent{
		ObjectMeta: metav1.ObjectMeta{Name: name, Finalizers: []string{api.Finalizer}},
		Spec: api.AgentSpec{
			Agent: api.HarnessSpec{Type: runtime},
			User:  api.UserSpec{Alias: name, DisplayName: "Synthetic User"},
			Helm:  api.HelmSpec{Version: "1.0.0"}, GatewayTokenSecretRef: "gateway-token",
		},
	}
}

func initializationReviewReconciler(c client.Client, reader client.Reader, hc *fakeHelmClient) *controller.AgentReconciler {
	return &controller.AgentReconciler{
		Client: c, APIReader: reader, Scheme: c.Scheme(), HelmClient: hc,
		OperatorNamespace: "cetirun-system",
		EventRecorder:     record.NewFakeRecorder(100),
		DomainSuffix:      "example.com", IstioRevision: "test", DefaultModel: "test-model",
		AgentIdentityEnabled: false, ConnectionsMCPBrokerNamespace: "", ConnectionsMCPBrokerServiceAccount: "",
	}
}

func initializationReviewLifecycleAPI(t *testing.T, ctx context.Context, storage client.WithWatch, reader client.Reader, runtime api.AgentType, transition string) {
	t.Helper()
	agent := initializationReviewAgent("review-orphan-"+string(runtime)+"-"+transition, runtime)
	agent.Annotations = map[string]string{
		api.AnnotationInitializationPending:       "true",
		api.AnnotationInitializationWritesDrained: "true",
	}
	if err := storage.Create(ctx, agent); err != nil {
		t.Fatal("create already-drained initializing Agent:", err)
	}
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
		Name:            "cetirun-" + agent.Name,
		OwnerReferences: []metav1.OwnerReference{registryauth.Owner(agent)},
		Finalizers:      []string{api.FinalizerInitializationWriter},
		Annotations:     map[string]string{"example.com/preserve": "namespace-metadata"},
	}}
	if err := storage.Create(ctx, namespace); err != nil {
		t.Fatal("create original writer-pinned namespace:", err)
	}
	originalAgentUID, originalNamespaceUID := agent.UID, namespace.UID
	if originalAgentUID == "" || originalNamespaceUID == "" {
		t.Fatal("real API server did not assign original lifetime identities")
	}
	agent.Annotations[api.AnnotationInitializationNamespaceUID] = string(originalNamespaceUID)
	if err := storage.Update(ctx, agent); err != nil {
		t.Fatal("persist original namespace CREATE receipt:", err)
	}
	secret := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: "gateway-token", Namespace: namespace.Name},
		Data:       map[string][]byte{"token": []byte("synthetic-original-credential")},
	}
	if err := storage.Create(ctx, secret); err != nil {
		t.Fatal("create preserved dummy credential:", err)
	}
	secret = initializationWriterRead(t, reader, secret).(*corev1.Secret)
	agentKey := client.ObjectKeyFromObject(agent)
	request := ctrl.Request{NamespacedName: agentKey}
	readAgent := func() *api.Agent {
		t.Helper()
		return initializationWriterRead(t, reader, agent).(*api.Agent)
	}
	readNamespace := func() *corev1.Namespace {
		t.Helper()
		return initializationWriterRead(t, reader, namespace).(*corev1.Namespace)
	}
	if err := storage.Delete(ctx, agent, client.PropagationPolicy(metav1.DeletePropagationOrphan),
		client.Preconditions{UID: &agent.UID, ResourceVersion: &agent.ResourceVersion}); err != nil {
		t.Fatal("request orphan deletion after writer drain:", err)
	}
	beforeAgent, beforeNamespace := readAgent(), readNamespace()
	if beforeAgent.DeletionTimestamp.IsZero() ||
		!slices.Contains(beforeAgent.Finalizers, metav1.FinalizerOrphanDependents) ||
		slices.Contains(beforeAgent.Finalizers, api.FinalizerInitializationWriter) ||
		beforeAgent.Annotations[api.AnnotationInitializationWritesDrained] != "true" ||
		len(beforeNamespace.OwnerReferences) != 1 || beforeNamespace.OwnerReferences[0].UID != originalAgentUID {
		t.Fatal("API did not retain the drained writer's owned namespace behind the orphan GC barrier")
	}
	hc := &fakeHelmClient{}
	r := initializationReviewReconciler(interceptor.NewClient(storage, initializationWriterRejectMutations(t)), reader, hc)
	for range 2 {
		result, err := r.Reconcile(ctx, request)
		if err != nil || result.RequeueAfter <= 0 {
			t.Fatalf("drained writer must wait for orphan GC before any mutation: %+v %v", result, err)
		}
		initializationWriterAssertUnchanged(t, reader, beforeAgent, beforeNamespace, secret)
		initializationWriterAssertNoHelm(t, hc)
	}

	// envtest has no kube-controller-manager. Perform only GC's detach and
	// removal of its own orphan finalizer, not the Operator's cleanup.
	currentNamespace := readNamespace()
	baseNamespace := currentNamespace.DeepCopy()
	baseNamespace.UID = ""
	currentNamespace.OwnerReferences = nil
	if err := storage.Patch(ctx, currentNamespace, client.MergeFromWithOptions(baseNamespace, client.MergeFromWithOptimisticLock{})); err != nil {
		t.Fatal("simulate GC detaching the namespace:", err)
	}
	currentAgent := readAgent()
	baseAgent := currentAgent.DeepCopy()
	baseAgent.UID = ""
	currentAgent.Finalizers = slices.DeleteFunc(currentAgent.Finalizers, func(f string) bool {
		return f == metav1.FinalizerOrphanDependents
	})
	if err := storage.Patch(ctx, currentAgent, client.MergeFromWithOptions(baseAgent, client.MergeFromWithOptimisticLock{})); err != nil {
		t.Fatal("simulate GC releasing only its orphan barrier:", err)
	}
	if !slices.Equal(readAgent().Finalizers, []string{api.Finalizer}) {
		t.Fatal("simulated GC changed the ordinary Agent finalizer")
	}
	expectedNamespace := readNamespace()
	unpins, finalizations := 0, 0
	cleanup := initializationWriterRejectMutations(t)
	cleanup.Patch = func(callCtx context.Context, c client.WithWatch, object client.Object, patch client.Patch, options ...client.PatchOption) error {
		switch current := object.(type) {
		case *corev1.Namespace:
			if unpins != 0 || current.UID != originalNamespaceUID || !current.DeletionTimestamp.IsZero() ||
				len(current.OwnerReferences) != 0 || slices.Contains(current.Finalizers, api.FinalizerInitializationWriter) ||
				current.Annotations[initializationReviewRetainedOwner] != string(originalAgentUID) {
				t.Fatal("unpin must atomically retain the original owner's UID on the active orphan")
			}
			initializationWriterAssertOptimisticPatch(t, current, patch, expectedNamespace.ResourceVersion)
			data, err := patch.Data(current)
			if err != nil {
				t.Fatal(err)
			}
			var document struct {
				Metadata struct {
					Annotations map[string]string `json:"annotations"`
					Finalizers  []string          `json:"finalizers"`
				} `json:"metadata"`
			}
			if err := json.Unmarshal(data, &document); err != nil {
				t.Fatal(err)
			}
			if document.Metadata.Annotations[initializationReviewRetainedOwner] != string(originalAgentUID) ||
				slices.Contains(document.Metadata.Finalizers, api.FinalizerInitializationWriter) {
				t.Fatal("retained-owner annotation and writer unpin must be in the same API patch")
			}
			if err := c.Patch(callCtx, object, patch, options...); err != nil {
				return err
			}
			unpins++
		case *api.Agent:
			if current.UID != originalAgentUID || slices.Contains(current.Finalizers, api.Finalizer) || unpins != 1 {
				t.Fatal("original Agent finalized before its namespace was durably retained")
			}
			initializationWriterAssertOptimisticPatch(t, current, patch, currentAgent.ResourceVersion)
			if err := c.Patch(callCtx, object, patch, options...); err != nil {
				return err
			}
			finalizations++
		default:
			t.Fatalf("unexpected orphan cleanup patch of %T", object)
		}
		return nil
	}
	r = initializationReviewReconciler(interceptor.NewClient(storage, cleanup), reader, hc)
	for range 5 {
		if _, err := r.Reconcile(ctx, request); err != nil {
			t.Fatal("reconcile acknowledged orphan cleanup:", err)
		}
		if err := reader.Get(ctx, agentKey, &api.Agent{}); apierrors.IsNotFound(err) {
			break
		} else if err != nil {
			t.Fatal(err)
		}
	}
	if err := reader.Get(ctx, agentKey, &api.Agent{}); !apierrors.IsNotFound(err) || unpins != 1 || finalizations != 1 {
		t.Fatalf("original Agent cleanup did not complete: unpins=%d finalizations=%d err=%v", unpins, finalizations, err)
	}
	retained := readNamespace()
	if retained.UID != originalNamespaceUID || !retained.DeletionTimestamp.IsZero() ||
		len(retained.OwnerReferences) != 0 || len(retained.Finalizers) != 0 ||
		retained.Annotations[initializationReviewRetainedOwner] != string(originalAgentUID) {
		t.Fatal("original namespace did not remain active, ownerless, unpinned and marked retained")
	}
	expectedNamespace.Finalizers = nil
	expectedNamespace.Annotations[initializationReviewRetainedOwner] = string(originalAgentUID)
	expectedNamespace.ResourceVersion, expectedNamespace.ManagedFields = retained.ResourceVersion, retained.ManagedFields
	initializationWriterAssertUnchanged(t, reader, expectedNamespace, secret)
	initializationWriterAssertNoHelm(t, hc)

	// The same name is a new lifetime, with no supplied credentials or
	// initialization markers. Broker checks must not mask ordinary provisioning.
	replacement := initializationReviewAgent(agent.Name, runtime)
	if err := storage.Create(ctx, replacement); err != nil {
		t.Fatal("create same-name ordinary built-in replacement:", err)
	}
	if replacement.UID == "" || replacement.UID == originalAgentUID || len(replacement.Annotations) != 0 ||
		replacement.Spec.Agent.RegistrySecretRef != nil || replacement.Spec.Tailscale != nil {
		t.Fatal("replacement must be a distinct ordinary lifetime without supplied credentials")
	}
	hc = &fakeHelmClient{useHarness: true}
	r = initializationReviewReconciler(storage, reader, hc)
	controller.ConfigureTestGateway(t, r)
	t.Cleanup(func() {
		service := &corev1.Service{}
		if err := reader.Get(ctx, client.ObjectKey{Namespace: "cetirun-system", Name: "cetirun-ai-gateway"}, service); err != nil {
			t.Error(err)
			return
		}
		if err := storage.Delete(ctx, service, client.Preconditions{UID: &service.UID}); err != nil {
			t.Error(err)
		}
	})
	guard := initializationWriterRejectMutations(t)
	rejectPatch, rejectStatusPatch := guard.Patch, guard.SubResourcePatch
	guard.Patch = func(callCtx context.Context, c client.WithWatch, object client.Object, patch client.Patch, options ...client.PatchOption) error {
		if current, ok := object.(*api.Agent); ok && current.UID == replacement.UID {
			if !current.DeletionTimestamp.IsZero() && !slices.Contains(current.Finalizers, api.Finalizer) {
				stored := readAgent()
				initializationWriterAssertOptimisticPatch(t, current, patch, stored.ResourceVersion)
			}
			return c.Patch(callCtx, object, patch, options...)
		}
		return rejectPatch(callCtx, c, object, patch, options...)
	}
	guard.SubResourcePatch = func(callCtx context.Context, c client.Client, name string, object client.Object, patch client.Patch, options ...client.SubResourcePatchOption) error {
		if current, ok := object.(*api.Agent); ok && current.UID == replacement.UID && name == "status" {
			return c.SubResource(name).Patch(callCtx, object, patch, options...)
		}
		return rejectStatusPatch(callCtx, c, name, object, patch, options...)
	}
	r.Client = interceptor.NewClient(storage, guard)
	assertRetained := func() {
		t.Helper()
		initializationWriterAssertUnchanged(t, reader, retained, secret)
		contents := &corev1.SecretList{}
		if err := reader.List(ctx, contents, client.InNamespace(namespace.Name)); err != nil || len(contents.Items) != 1 ||
			contents.Items[0].UID != secret.UID {
			t.Fatalf("retained original namespace contents changed: %v", err)
		}
		if hc.installCalled || hc.installCalls != 0 || hc.uninstallCalls != 0 {
			t.Fatalf("replacement reached Helm mutation: installs=%d uninstalls=%d", hc.installCalls, hc.uninstallCalls)
		}
	}
	var provisioningErr error
	for range 6 {
		_, provisioningErr = r.Reconcile(ctx, request)
		assertRetained()
		if provisioningErr != nil {
			break
		}
	}
	if provisioningErr == nil || !strings.Contains(provisioningErr.Error(), "ensure namespace") ||
		!strings.Contains(strings.ToLower(provisioningErr.Error()), "retained") {
		t.Fatalf("ordinary provisioning must specifically reject the retained namespace, not an unrelated dependency: %v", provisioningErr)
	}
	replacement = readAgent()
	if !slices.Contains(replacement.Finalizers, api.Finalizer) {
		t.Fatal("ordinary replacement lost its lifecycle finalizer")
	}
	if transition == "suspended" {
		replacement.Spec.Suspended = true
		if err := storage.Update(ctx, replacement); err != nil {
			t.Fatal("owner suspends before the replacement ever runs:", err)
		}
		for range 2 {
			if _, err := r.Reconcile(ctx, request); err != nil {
				t.Fatal("record actual pre-execution suspension:", err)
			}
			assertRetained()
		}
		replacement = readAgent()
		if replacement.Status.Phase != api.PhaseSuspended || replacement.Status.Namespace != "" ||
			replacement.Status.HelmReleaseName != "" || replacement.Status.ObservedGeneration != 0 {
			t.Fatalf("replacement did not reach pre-execution suspension: %+v", replacement.Status)
		}
	}
	deletionGuard := interceptor.Funcs{
		Get: func(callCtx context.Context, c client.WithWatch, key client.ObjectKey, object client.Object, options ...client.GetOption) error {
			if key.Namespace == namespace.Name {
				t.Fatalf("replacement cleanup read retained namespace contents: %T %s", object, key)
			}
			return c.Get(callCtx, key, object, options...)
		},
		List: func(callCtx context.Context, c client.WithWatch, list client.ObjectList, options ...client.ListOption) error {
			opts := &client.ListOptions{}
			opts.ApplyOptions(options)
			if opts.Namespace == namespace.Name {
				t.Fatalf("replacement cleanup listed retained namespace contents: %T", list)
			}
			return c.List(callCtx, list, options...)
		},
	}
	r.Client = interceptor.NewClient(r.Client.(client.WithWatch), deletionGuard)
	r.APIReader = interceptor.NewClient(storage, deletionGuard)
	if err := storage.Delete(ctx, replacement, client.Preconditions{UID: &replacement.UID, ResourceVersion: &replacement.ResourceVersion}); err != nil {
		t.Fatal("delete replacement Agent:", err)
	}
	for range 5 {
		_, err := r.Reconcile(ctx, request)
		if err != nil {
			t.Fatalf("replacement deletion must finish UID-scoped cleanup without touching the retained namespace: %v", err)
		}
		assertRetained()
		if err := reader.Get(ctx, agentKey, &api.Agent{}); apierrors.IsNotFound(err) {
			break
		} else if err != nil {
			t.Fatal(err)
		}
	}
	if err := reader.Get(ctx, agentKey, &api.Agent{}); !apierrors.IsNotFound(err) {
		t.Fatalf("replacement remains Terminating: %v", err)
	}
	agents := &api.AgentList{}
	if err := reader.List(ctx, agents); err != nil {
		t.Fatal(err)
	}
	for _, current := range agents.Items {
		if current.Name == replacement.Name || current.UID == replacement.UID {
			t.Fatal("deleted replacement still consumes an Agent list/quota slot")
		}
	}
	assertRetained()
}
