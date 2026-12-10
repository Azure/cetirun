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
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/controller"
	"github.com/Azure/CetiRun/app/internal/instanceinitialization"
	"github.com/Azure/CetiRun/app/internal/registryauth"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/discovery"
	"k8s.io/client-go/rest"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/envtest"
)

func TestInitializationWriterOrphanDeletionAPIServer(t *testing.T) {
	assets := os.Getenv("KUBEBUILDER_ASSETS")
	if assets == "" {
		t.Fatal("KUBEBUILDER_ASSETS must name the repository-pinned local envtest binaries")
	}
	if os.Getenv("USE_EXISTING_CLUSTER") == "true" {
		t.Fatal("initialization orphan tests refuse an existing cluster")
	}
	environment := &envtest.Environment{
		BinaryAssetsDirectory: assets, UseExistingCluster: ptr.To(false),
		CRDDirectoryPaths:     []string{filepath.Join("..", "..", "config", "crd", "bases")},
		ErrorIfCRDPathMissing: true, ControlPlaneStartTimeout: 60 * time.Second,
		ControlPlaneStopTimeout: 30 * time.Second,
	}
	config, err := environment.Start()
	if err != nil {
		_ = environment.Stop()
		t.Fatal("start isolated initialization orphan API server:", err)
	}
	t.Cleanup(func() {
		if err := environment.Stop(); err != nil {
			t.Error("stop isolated initialization orphan API server:", err)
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
	for _, name := range []string{"active-orphan", "replacement-uid", "new-owner"} {
		t.Run(name, func(t *testing.T) {
			initializationWriterOrphanDeletionAPI(t, config, name)
		})
	}
}

func initializationWriterOrphanDeletionAPI(t *testing.T, config *rest.Config, name string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	t.Cleanup(cancel)
	scheme := testScheme()
	storage, err := client.NewWithWatch(config, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	apiReader, err := client.New(config, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	agent := &api.Agent{
		ObjectMeta: metav1.ObjectMeta{
			Name:        "writer-orphan-" + name,
			Finalizers:  []string{api.Finalizer, api.FinalizerInitializationWriter},
			Annotations: map[string]string{api.AnnotationInitializationPending: "true"},
		},
		Spec: api.AgentSpec{
			Agent: api.HarnessSpec{Type: api.AgentTypeHermes},
			User:  api.UserSpec{Alias: "orphan-test", DisplayName: "Synthetic User"},
			Team:  "example-team", SandboxRef: "standard",
			Helm: api.HelmSpec{Version: "1.0.0"}, GatewayTokenSecretRef: "gateway-token",
		},
	}
	if err := storage.Create(ctx, agent); err != nil {
		t.Fatal("create initializing Agent without a namespace receipt:", err)
	}
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
		Name:            "cetirun-" + agent.Name,
		OwnerReferences: []metav1.OwnerReference{registryauth.Owner(agent)},
		Finalizers:      []string{api.FinalizerInitializationWriter},
		Annotations:     map[string]string{"tests.cetirun.microsoft.com/orphan": "preserve"},
	}}
	if err := storage.Create(ctx, namespace); err != nil {
		t.Fatal("create writer-pinned, Agent-owned namespace:", err)
	}
	// Keep the actual CREATE response UID independently of GC-owned references.
	originalNamespaceUID := namespace.UID
	if originalNamespaceUID == "" || agent.UID == "" {
		t.Fatal("API server did not assign initialization identities")
	}
	newSecret := func() *corev1.Secret {
		return &corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: "gateway-token", Namespace: namespace.Name},
			Data:       map[string][]byte{"value": []byte("synthetic-orphan-credential")},
		}
	}
	secret := newSecret()
	if err := storage.Create(ctx, secret); err != nil {
		t.Fatal("create synthetic initialization credential:", err)
	}
	agentKey, namespaceKey := client.ObjectKeyFromObject(agent), client.ObjectKeyFromObject(namespace)
	readAgent := func() *api.Agent {
		t.Helper()
		current := &api.Agent{}
		if err := apiReader.Get(ctx, agentKey, current); err != nil {
			t.Fatal("read initializing Agent:", err)
		}
		return current
	}
	readNamespace := func() *corev1.Namespace {
		t.Helper()
		current := &corev1.Namespace{}
		if err := apiReader.Get(ctx, namespaceKey, current); err != nil {
			t.Fatal("read orphaned namespace:", err)
		}
		return current
	}
	hc := &fakeHelmClient{}
	t.Cleanup(func() { initializationWriterAssertNoHelm(t, hc) })
	rejectingClient := interceptor.NewClient(storage, initializationWriterRejectMutations(t))
	newReconciler := func(c client.Client) *controller.AgentReconciler {
		return &controller.AgentReconciler{Client: c, APIReader: apiReader, Scheme: scheme, HelmClient: hc}
	}
	request := ctrl.Request{NamespacedName: agentKey}
	assertUnacknowledged := func(r *controller.AgentReconciler) {
		t.Helper()
		beforeAgent, beforeNamespace := readAgent(), readNamespace()
		if beforeAgent.DeletionTimestamp.IsZero() ||
			!slices.Contains(beforeAgent.Finalizers, api.Finalizer) ||
			!slices.Contains(beforeAgent.Finalizers, api.FinalizerInitializationWriter) ||
			beforeAgent.Annotations[api.AnnotationInitializationPending] != "true" ||
			beforeAgent.Annotations[api.AnnotationInitializationWritesDrained] != "" ||
			beforeAgent.Annotations[api.AnnotationInitializationNamespaceUID] != "" ||
			beforeNamespace.UID != originalNamespaceUID ||
			!beforeNamespace.DeletionTimestamp.IsZero() ||
			!slices.Contains(beforeNamespace.Finalizers, api.FinalizerInitializationWriter) {
			t.Fatal("unacknowledged initialization lost its deletion or writer barriers")
		}
		if result, err := r.Reconcile(ctx, request); err != nil || result.RequeueAfter <= 0 {
			t.Fatalf("active orphan writer must wait without mutations: %+v %v", result, err)
		}
		initializationWriterAssertUnchanged(t, apiReader, beforeAgent, beforeNamespace, secret)
		initializationWriterAssertNoHelm(t, hc)
	}
	if err := storage.Delete(ctx, agent, client.PropagationPolicy(metav1.DeletePropagationOrphan),
		client.Preconditions{UID: &agent.UID, ResourceVersion: &agent.ResourceVersion}); err != nil {
		t.Fatal("request Agent orphan deletion:", err)
	}
	if current := readAgent(); !slices.Contains(current.Finalizers, metav1.FinalizerOrphanDependents) {
		t.Fatal("API server did not add its orphan propagation finalizer")
	}
	r := newReconciler(rejectingClient)
	assertUnacknowledged(r)

	// envtest has no kube-controller-manager. Emulate only GC's orphaning
	// patches, preserving both Operator finalizers and real API preconditions.
	currentNamespace := readNamespace()
	beforeNamespace := currentNamespace.DeepCopy()
	beforeNamespace.UID = ""
	currentNamespace.OwnerReferences = nil
	if err := storage.Patch(ctx, currentNamespace, client.MergeFromWithOptions(beforeNamespace, client.MergeFromWithOptimisticLock{})); err != nil {
		t.Fatal("simulate GC removing the namespace owner reference:", err)
	}
	currentAgent := readAgent()
	beforeAgent := currentAgent.DeepCopy()
	beforeAgent.UID = ""
	currentAgent.Finalizers = slices.DeleteFunc(currentAgent.Finalizers, func(f string) bool {
		return f == metav1.FinalizerOrphanDependents
	})
	if err := storage.Patch(ctx, currentAgent, client.MergeFromWithOptions(beforeAgent, client.MergeFromWithOptimisticLock{})); err != nil {
		t.Fatal("simulate GC removing only its orphan finalizer:", err)
	}
	if current := readAgent(); !slices.Equal(current.Finalizers, []string{api.Finalizer, api.FinalizerInitializationWriter}) {
		t.Fatal("simulated GC changed an initialization finalizer")
	}
	if len(readNamespace().OwnerReferences) != 0 {
		t.Fatal("simulated GC did not orphan the original namespace")
	}
	assertUnacknowledged(r)
	assertUnacknowledged(newReconciler(rejectingClient))

	currentAgent = readAgent()
	beforeAgent = currentAgent.DeepCopy()
	beforeAgent.UID = ""
	currentAgent.Finalizers = slices.DeleteFunc(currentAgent.Finalizers, func(f string) bool {
		return f == api.FinalizerInitializationWriter
	})
	currentAgent.Annotations[api.AnnotationInitializationWritesDrained] = "true"
	currentAgent.Annotations[api.AnnotationInitializationNamespaceUID] = string(originalNamespaceUID)
	if err := storage.Patch(ctx, currentAgent, client.MergeFromWithOptions(beforeAgent, client.MergeFromWithOptimisticLock{})); err != nil {
		t.Fatal("atomically acknowledge writer drain with its namespace CREATE receipt:", err)
	}
	currentAgent = readAgent()
	if !slices.Equal(currentAgent.Finalizers, []string{api.Finalizer}) ||
		currentAgent.Annotations[api.AnnotationInitializationWritesDrained] != "true" ||
		currentAgent.Annotations[api.AnnotationInitializationNamespaceUID] != string(originalNamespaceUID) ||
		currentAgent.Annotations[api.AnnotationInitializationPending] != "true" {
		t.Fatal("writer acknowledgement did not persist atomically")
	}

	switch name {
	case "replacement-uid":
		// An independent actor completes the old lifetime after drain. The
		// replacement is genuinely recreated by the API, not assigned a fake UID.
		currentNamespace = readNamespace()
		beforeNamespace = currentNamespace.DeepCopy()
		beforeNamespace.UID = ""
		currentNamespace.Finalizers = nil
		if err := storage.Patch(ctx, currentNamespace, client.MergeFromWithOptions(beforeNamespace, client.MergeFromWithOptimisticLock{})); err != nil {
			t.Fatal("simulate external release of the original namespace pin:", err)
		}
		initializationOrphanDeleteNamespace(t, ctx, storage, apiReader, currentNamespace)
		namespace = &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
			Name: namespace.Name, Finalizers: []string{api.FinalizerInitializationWriter},
			Annotations: map[string]string{"tests.cetirun.microsoft.com/orphan": "replacement"},
		}}
		if err := storage.Create(ctx, namespace); err != nil {
			t.Fatal("create replacement namespace with the original name:", err)
		}
		if namespace.UID == originalNamespaceUID {
			t.Fatal("replacement namespace reused the original UID")
		}
		secret = newSecret()
		if err := storage.Create(ctx, secret); err != nil {
			t.Fatal("create replacement namespace credential:", err)
		}
	case "new-owner":
		owner := &api.Agent{
			ObjectMeta: metav1.ObjectMeta{Name: agent.Name + "-owner"},
			Spec:       agent.Spec,
		}
		if err := storage.Create(ctx, owner); err != nil {
			t.Fatal("create independent namespace owner:", err)
		}
		currentNamespace = readNamespace()
		beforeNamespace = currentNamespace.DeepCopy()
		beforeNamespace.UID = ""
		currentNamespace.OwnerReferences = []metav1.OwnerReference{registryauth.Owner(owner)}
		if err := storage.Patch(ctx, currentNamespace, client.MergeFromWithOptions(beforeNamespace, client.MergeFromWithOptimisticLock{})); err != nil {
			t.Fatal("simulate independent adoption of the orphan:", err)
		}
	}

	expectedNamespace := readNamespace()
	unpins, finalizations := 0, 0
	cleanup := initializationWriterRejectMutations(t)
	cleanup.Patch = func(callCtx context.Context, c client.WithWatch, object client.Object, patch client.Patch, options ...client.PatchOption) error {
		switch current := object.(type) {
		case *corev1.Namespace:
			if name != "active-orphan" || unpins != 0 || current.UID != originalNamespaceUID {
				t.Fatal("cleanup attempted to unpin an unrelated or newly-owned namespace")
			}
			initializationWriterAssertOptimisticPatch(t, current, patch, expectedNamespace.ResourceVersion)
			if !current.DeletionTimestamp.IsZero() || len(current.OwnerReferences) != 0 ||
				slices.Contains(current.Finalizers, api.FinalizerInitializationWriter) {
				t.Fatal("orphan cleanup must only release the active namespace metadata writer pin")
			}
			if err := c.Patch(callCtx, object, patch, options...); err != nil {
				return err
			}
			unpins++
			return nil
		case *api.Agent:
			if current.UID != agent.UID || slices.Contains(current.Finalizers, api.Finalizer) ||
				(name == "active-orphan" && (unpins != 1 || slices.Contains(readNamespace().Finalizers, api.FinalizerInitializationWriter))) {
				t.Fatal("Agent finalization preceded safe namespace unpin")
			}
			initializationWriterAssertOptimisticPatch(t, current, patch, currentAgent.ResourceVersion)
			if err := c.Patch(callCtx, object, patch, options...); err != nil {
				return err
			}
			finalizations++
			return nil
		default:
			t.Fatalf("unexpected orphan cleanup PATCH of %T", object)
			return nil
		}
	}
	r = newReconciler(interceptor.NewClient(storage, cleanup))
	for pass := 0; pass < 5; pass++ {
		if _, err := r.Reconcile(ctx, request); err != nil {
			t.Fatal("reconcile drained orphan initialization:", err)
		}
		err := apiReader.Get(ctx, agentKey, &api.Agent{})
		if apierrors.IsNotFound(err) {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
	}
	if err := apiReader.Get(ctx, agentKey, &api.Agent{}); !apierrors.IsNotFound(err) || finalizations != 1 {
		t.Fatalf("drained orphan Agent did not complete finalization: finalizations=%d, err=%v", finalizations, err)
	}
	initializationWriterAssertUnchanged(t, apiReader, secret)
	initializationWriterAssertNoHelm(t, hc)
	if name != "active-orphan" {
		if unpins != 0 {
			t.Fatal("receipt released a replacement or newly-owned namespace pin")
		}
		initializationWriterAssertUnchanged(t, apiReader, expectedNamespace)
		return
	}
	currentNamespace = readNamespace()
	if unpins != 1 || currentNamespace.UID != originalNamespaceUID || !currentNamespace.DeletionTimestamp.IsZero() ||
		len(currentNamespace.OwnerReferences) != 0 || len(currentNamespace.Finalizers) != 0 {
		t.Fatal("drained original namespace must remain active, orphaned, and unpinned")
	}
	expectedNamespace.Finalizers = nil
	expectedNamespace.Annotations[instanceinitialization.RetainedOwnerAnnotation] = string(agent.UID)
	expectedNamespace.ResourceVersion = currentNamespace.ResourceVersion
	expectedNamespace.ManagedFields = currentNamespace.ManagedFields
	if !reflect.DeepEqual(expectedNamespace, currentNamespace) {
		t.Fatal("orphan cleanup changed namespace state beyond the writer pin and retention receipt")
	}
	initializationOrphanDeleteNamespace(t, ctx, storage, apiReader, currentNamespace)
}

func initializationOrphanDeleteNamespace(t *testing.T, ctx context.Context, storage client.Client, reader client.Reader, namespace *corev1.Namespace) {
	t.Helper()
	if slices.Contains(namespace.Finalizers, api.FinalizerInitializationWriter) {
		t.Fatal("explicit namespace deletion remains blocked by the initialization writer pin")
	}
	key := client.ObjectKeyFromObject(namespace)
	if err := storage.Delete(ctx, namespace, client.Preconditions{UID: &namespace.UID, ResourceVersion: &namespace.ResourceVersion}); err != nil {
		t.Fatal("explicitly delete the unpinned namespace:", err)
	}
	current := &corev1.Namespace{}
	if err := reader.Get(ctx, key, current); err != nil {
		t.Fatal("read terminating namespace before content cleanup:", err)
	}
	if current.DeletionTimestamp.IsZero() || current.UID != namespace.UID || len(current.Finalizers) != 0 {
		t.Fatal("namespace DELETE did not preserve identity or remove its metadata barrier")
	}
	// Only emulate namespace-controller content cleanup and namespaces/finalize;
	// never repair a leaked metadata finalizer on behalf of the reconciler.
	contents := &corev1.SecretList{}
	if err := reader.List(ctx, contents, client.InNamespace(namespace.Name)); err != nil {
		t.Fatal("list namespace contents:", err)
	}
	for i := range contents.Items {
		secret := &contents.Items[i]
		if err := storage.Delete(ctx, secret, client.Preconditions{UID: &secret.UID, ResourceVersion: &secret.ResourceVersion}); err != nil {
			t.Fatal("simulate namespace-controller credential cleanup:", err)
		}
	}
	if err := reader.List(ctx, contents, client.InNamespace(namespace.Name)); err != nil || len(contents.Items) != 0 {
		t.Fatal("namespace content cleanup did not observe empty storage:", err)
	}
	current.Spec.Finalizers = nil
	if err := storage.SubResource("finalize").Update(ctx, current); err != nil {
		t.Fatal("simulate namespace-controller finalize:", err)
	}
	if err := reader.Get(ctx, key, &corev1.Namespace{}); !apierrors.IsNotFound(err) {
		t.Fatalf("namespace persisted after content cleanup and namespaces/finalize: %v", err)
	}
}
