// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

//go:build envtest

package controller_test

import (
	"context"
	"encoding/json"
	"encoding/pem"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/controller"
	"github.com/Azure/CetiRun/app/internal/instanceinitialization"
	"github.com/Azure/CetiRun/app/internal/registryauth"
	admissionv1 "k8s.io/api/admission/v1"
	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/wait"
	"k8s.io/client-go/discovery"
	corescheme "k8s.io/client-go/kubernetes/scheme"
	coreclient "k8s.io/client-go/kubernetes/typed/core/v1"
	"k8s.io/client-go/rest"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/envtest"
)

func TestInitializationWriterNamespaceReuseAPIServer(t *testing.T) {
	assets := os.Getenv("KUBEBUILDER_ASSETS")
	if assets == "" {
		t.Fatal("KUBEBUILDER_ASSETS must name the repository-pinned local envtest binaries")
	}
	if os.Getenv("USE_EXISTING_CLUSTER") == "true" {
		t.Fatal("initialization fencing tests refuse an existing cluster")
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
		t.Fatal("start isolated initialization API server:", err)
	}
	t.Cleanup(func() {
		if err := environment.Stop(); err != nil {
			t.Error("stop isolated initialization API server:", err)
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
	for _, acknowledged := range []bool{true, false} {
		name := "acknowledged"
		if !acknowledged {
			name = "lost-result-unacknowledged"
		}
		t.Run(name, func(t *testing.T) {
			initializationWriterNamespaceReuseAPI(t, config, name, acknowledged)
		})
	}
}

func initializationWriterNamespaceReuseAPI(t *testing.T, config *rest.Config, name string, acknowledged bool) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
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
	newAgent := func() *api.Agent {
		return &api.Agent{
			ObjectMeta: metav1.ObjectMeta{
				Name:        "writer-" + name,
				Finalizers:  []string{api.Finalizer, api.FinalizerInitializationWriter},
				Annotations: map[string]string{api.AnnotationInitializationPending: "true"},
			},
			Spec: api.AgentSpec{
				Agent: api.HarnessSpec{Type: api.AgentTypeHermes},
				User:  api.UserSpec{Alias: "writer-test", DisplayName: "Synthetic User"},
				Team:  "example-team", SandboxRef: "standard",
				Helm: api.HelmSpec{Version: "1.0.0"}, GatewayTokenSecretRef: "gateway-token",
			},
		}
	}
	agent := newAgent()
	if err := storage.Create(ctx, agent); err != nil {
		t.Fatal("create initialization protocol Agent:", err)
	}
	newNamespace := func(owner *api.Agent) *corev1.Namespace {
		return &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
			Name:            "cetirun-" + owner.Name,
			OwnerReferences: []metav1.OwnerReference{registryauth.Owner(owner)},
			Finalizers:      []string{api.FinalizerInitializationWriter},
		}}
	}
	namespace := newNamespace(agent)
	if err := storage.Create(ctx, namespace); err != nil {
		t.Fatal("create initialization protocol namespace:", err)
	}
	agentUID, namespaceUID := agent.UID, namespace.UID
	agentKey, namespaceKey := client.ObjectKeyFromObject(agent), client.ObjectKeyFromObject(namespace)
	var credentialNames []string
	for _, credential := range instanceinitialization.Credentials("", "") {
		credentialNames = append(credentialNames, credential.Name)
	}
	newSecret := func(secretName string) *corev1.Secret {
		return &corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{
				Name: secretName, Namespace: namespace.Name,
				Labels: map[string]string{"tests.cetirun.microsoft.com/initialization-writer": name},
			},
			Data: map[string][]byte{"value": []byte("synthetic-initialization-value")},
		}
	}
	gate := newInitializationWriterAdmissionGate(t, storage, namespace.Name, name, credentialNames)
	var attempts, lostResponses atomic.Int32
	writerConfig := rest.CopyConfig(config)
	writerConfig.Timeout = 40 * time.Second
	writerConfig.Wrap(func(next http.RoundTripper) http.RoundTripper {
		return initializationWriterRoundTripper(func(request *http.Request) (*http.Response, error) {
			create := request.Method == http.MethodPost &&
				request.URL.Path == "/api/v1/namespaces/"+namespace.Name+"/secrets" &&
				request.URL.Query().Get("dryRun") == ""
			if create {
				attempts.Add(1)
			}
			response, err := next.RoundTrip(request)
			if create && !acknowledged && err == nil && response.StatusCode == http.StatusCreated {
				_, _ = io.Copy(io.Discard, response.Body)
				_ = response.Body.Close()
				lostResponses.Add(1)
				return nil, errors.New("synthetic lost initialization CREATE response")
			}
			return response, err
		})
	})
	writer, err := coreclient.NewForConfig(writerConfig)
	if err != nil {
		t.Fatal(err)
	}
	createSecret := func(callCtx context.Context, secret *corev1.Secret, dryRun bool) (*corev1.Secret, error) {
		options := metav1.CreateOptions{}
		if dryRun {
			options.DryRun = []string{metav1.DryRunAll}
		}
		created := &corev1.Secret{}
		err := writer.RESTClient().Post().Namespace(namespace.Name).Resource("secrets").
			VersionedParams(&options, corescheme.ParameterCodec).Body(secret).MaxRetries(0).
			Do(callCtx).Into(created)
		return created, err
	}
	if err := wait.PollUntilContextTimeout(ctx, 50*time.Millisecond, 10*time.Second, true, func(probeCtx context.Context) (bool, error) {
		_, err := createSecret(probeCtx, newSecret("gateway-token"), true)
		return err == nil && gate.dryRuns.Load() > 0, err
	}); err != nil {
		t.Fatal("Secret CREATE validating webhook did not serve a successful nonblocking dry run:", err)
	}
	assertSecretsAbsent := func() {
		t.Helper()
		for _, secretName := range credentialNames {
			if err := apiReader.Get(ctx, client.ObjectKey{Namespace: namespace.Name, Name: secretName}, &corev1.Secret{}); !apierrors.IsNotFound(err) {
				t.Fatalf("credential %s must be absent: %v", secretName, err)
			}
		}
	}
	assertSecretsAbsent()
	type createResult struct {
		name   string
		secret *corev1.Secret
		err    error
	}
	results := make(chan createResult, len(credentialNames))
	writeCtx, cancelWrites := context.WithTimeout(ctx, 40*time.Second)
	var writers sync.WaitGroup
	for _, secretName := range credentialNames {
		writers.Add(1)
		go func() {
			defer writers.Done()
			secret, err := createSecret(writeCtx, newSecret(secretName), false)
			results <- createResult{secretName, secret, err}
		}()
	}
	writersDone := make(chan struct{})
	go func() {
		writers.Wait()
		close(writersDone)
	}()
	t.Cleanup(func() {
		cancelWrites()
		gate.unblock()
		select {
		case <-writersDone:
		case <-time.After(5 * time.Second):
			t.Error("single-attempt initialization writers did not stop after cancellation")
		}
	})
	started := map[string]bool{}
	admissionDeadline := time.NewTimer(10 * time.Second)
	defer admissionDeadline.Stop()
	for len(started) != len(credentialNames) {
		select {
		case secretName := <-gate.entered:
			if started[secretName] {
				t.Fatal("Secret CREATE unexpectedly retried admission")
			}
			started[secretName] = true
		case result := <-results:
			t.Fatalf("Secret CREATE returned before entering the admission barrier (%s): %v", result.name, result.err)
		case <-admissionDeadline.C:
			t.Fatal("single-attempt Secret CREATE did not reach validating admission")
		}
	}
	assertSecretsAbsent()

	hc := &fakeHelmClient{}
	newReconciler := func() *controller.AgentReconciler {
		return &controller.AgentReconciler{Client: storage, APIReader: apiReader, Scheme: scheme, HelmClient: hc}
	}
	r := newReconciler()
	request := ctrl.Request{NamespacedName: agentKey}
	assertNoHelm := func() {
		t.Helper()
		if hc.installCalled || hc.installCalls != 0 || hc.prepareCalls != 0 || hc.uninstallCalls != 0 {
			t.Fatal("initialization fencing entered ordinary Helm provisioning or cleanup")
		}
	}
	t.Cleanup(assertNoHelm)
	readAgent := func() *api.Agent {
		t.Helper()
		current := &api.Agent{}
		if err := apiReader.Get(ctx, agentKey, current); err != nil {
			t.Fatal("read retained Agent:", err)
		}
		if current.UID != agentUID || current.Annotations[api.AnnotationInitializationPending] != "true" ||
			!reflect.DeepEqual(current.Status, api.AgentStatus{}) {
			t.Fatal("initialization lifetime or pending state changed")
		}
		return current
	}
	assertPinned := func(finalized bool) *corev1.Namespace {
		t.Helper()
		current := &corev1.Namespace{}
		if err := apiReader.Get(ctx, namespaceKey, current); err != nil {
			t.Fatal("metadata writer finalizer did not retain the namespace:", err)
		}
		if current.UID != namespaceUID || !slices.Contains(current.Finalizers, api.FinalizerInitializationWriter) ||
			!reflect.DeepEqual(current.OwnerReferences, []metav1.OwnerReference{registryauth.Owner(agent)}) {
			t.Fatal("writer pin or exact namespace ownership was lost")
		}
		if finalized && (len(current.Spec.Finalizers) != 0 || current.DeletionTimestamp.IsZero()) {
			t.Fatal("namespace GC scan was not completed independently of its metadata writer finalizer")
		}
		if err := storage.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace.Name}}); !apierrors.IsAlreadyExists(err) {
			t.Fatalf("pinned namespace name must be unavailable for reuse: %v", err)
		}
		return current
	}
	assertWaits := func(finalized bool) ctrl.Result {
		t.Helper()
		result, err := r.Reconcile(ctx, request)
		if err != nil || result.RequeueAfter <= 0 {
			t.Fatalf("unacknowledged initialization must requeue without cleanup: %+v %v", result, err)
		}
		current := readAgent()
		_, hasReceipt := current.Annotations[api.AnnotationInitializationWritesDrained]
		if !slices.Contains(current.Finalizers, api.FinalizerInitializationWriter) ||
			!slices.Contains(current.Finalizers, api.Finalizer) ||
			!slices.Contains(current.Finalizers, metav1.FinalizerDeleteDependents) || hasReceipt {
			t.Fatal("Operator acknowledged or finalized an active initialization writer")
		}
		assertPinned(finalized)
		assertNoHelm()
		return result
	}
	if err := storage.Delete(ctx, agent, client.PropagationPolicy(metav1.DeletePropagationForeground),
		client.Preconditions{UID: &agentUID, ResourceVersion: &agent.ResourceVersion}); err != nil {
		t.Fatal("request Agent foreground deletion:", err)
	}
	if current := readAgent(); current.DeletionTimestamp.IsZero() || !slices.Contains(current.Finalizers, metav1.FinalizerDeleteDependents) {
		t.Fatal("API server did not persist foreground deletion")
	}
	assertWaits(false)
	if current := assertPinned(false); !current.DeletionTimestamp.IsZero() {
		t.Fatal("Operator initiated namespace deletion while its writer was active")
	}
	// envtest has no garbage collector or namespace controller. Simulate only
	// their DELETE/finalize requests; all storage and admission remain real.
	if err := storage.Delete(ctx, namespace, client.Preconditions{UID: &namespaceUID, ResourceVersion: &namespace.ResourceVersion}); err != nil {
		t.Fatal("simulate garbage collector namespace DELETE:", err)
	}
	assertWaits(false)
	currentNamespace := assertPinned(false)
	if currentNamespace.DeletionTimestamp.IsZero() {
		t.Fatal("namespace DELETE was not persisted")
	}
	contents := &corev1.SecretList{}
	if err := apiReader.List(ctx, contents, client.InNamespace(namespace.Name)); err != nil || len(contents.Items) != 0 {
		t.Fatal("namespace scan before admitted CREATE commits must observe no Secrets:", err)
	}
	currentNamespace.Spec.Finalizers = nil
	if err := storage.SubResource("finalize").Update(ctx, currentNamespace); err != nil {
		t.Fatal("complete namespace GC scan through namespaces/finalize:", err)
	}
	assertPinned(true)
	assertWaits(true)
	if err := wait.PollUntilContextTimeout(ctx, 20*time.Millisecond, 2*time.Second, true, func(probeCtx context.Context) (bool, error) {
		_, err := createSecret(probeCtx, newSecret("post-termination-probe"), true)
		if apierrors.IsForbidden(err) {
			return true, nil
		}
		return false, err
	}); err != nil {
		t.Fatal("NamespaceLifecycle did not reject a fresh CREATE after termination:", err)
	}
	gate.unblock()
	committed := map[string]*corev1.Secret{}
	for range credentialNames {
		select {
		case result := <-results:
			if acknowledged && result.err != nil {
				t.Fatalf("API-server blocker: admitted %s CREATE failed instead of committing in the terminating pinned namespace: %v", result.name, result.err)
			}
			if !acknowledged && (result.err == nil || !strings.Contains(result.err.Error(), "synthetic lost initialization CREATE response")) {
				t.Fatalf("lost-result fixture must discard an actual successful %s CREATE response: %v", result.name, result.err)
			}
			current := &corev1.Secret{}
			if err := apiReader.Get(ctx, client.ObjectKey{Namespace: namespace.Name, Name: result.name}, current); err != nil {
				t.Fatalf("actual late %s CREATE was not committed: %v", result.name, err)
			}
			if current.UID == "" || current.ResourceVersion == "" || !reflect.DeepEqual(current.Data, newSecret(result.name).Data) {
				t.Fatal("late CREATE did not persist its synthetic content and API identity")
			}
			if acknowledged && current.UID != result.secret.UID {
				t.Fatal("CREATE result and persisted Secret have different identities")
			}
			committed[result.name] = current
		case <-writeCtx.Done():
			t.Fatal("admitted initialization CREATE did not finish:", writeCtx.Err())
		}
	}
	select {
	case <-writersDone:
	case <-writeCtx.Done():
		t.Fatal("initialization writers did not exit after returning their results:", writeCtx.Err())
	}
	cancelWrites()
	if attempts.Load() != int32(len(credentialNames)) || gate.creates.Load() != int32(len(credentialNames)) {
		t.Fatal("core Secret CREATE was not single-attempt")
	}
	assertPinned(true)
	result := assertWaits(true)
	if !acknowledged {
		if lostResponses.Load() != int32(len(credentialNames)) {
			t.Fatal("lost-result transport did not discard both committed responses")
		}
		// Let one real retry interval elapse rather than forging API-owned
		// timestamps. Mere age and visible objects are not a drain receipt.
		if result.RequeueAfter > 35*time.Second {
			t.Fatalf("unacknowledged retry interval exceeds bounded fixture: %s", result.RequeueAfter)
		}
		before := readAgent()
		timer := time.NewTimer(result.RequeueAfter)
		defer timer.Stop()
		select {
		case <-timer.C:
		case <-ctx.Done():
			t.Fatal(ctx.Err())
		}
		for range 3 {
			r = newReconciler()
			assertWaits(true)
		}
		if after := readAgent(); !reflect.DeepEqual(before, after) {
			t.Fatal("restarted reconciler mutated an unacknowledged Agent")
		}
		for secretName, original := range committed {
			current := &corev1.Secret{}
			if err := apiReader.Get(ctx, client.ObjectKeyFromObject(original), current); err != nil ||
				current.UID != original.UID || current.ResourceVersion != original.ResourceVersion {
				t.Fatalf("restart cleaned unacknowledged %s based on its existence or age: %v", secretName, err)
			}
		}
		if err := storage.Create(ctx, newAgent()); !apierrors.IsAlreadyExists(err) {
			t.Fatalf("unacknowledged Agent name became reusable: %v", err)
		}
		return
	}

	currentAgent := readAgent()
	beforeAcknowledgement := currentAgent.DeepCopy()
	currentAgent.Finalizers = slices.DeleteFunc(currentAgent.Finalizers, func(f string) bool { return f == api.FinalizerInitializationWriter })
	currentAgent.Annotations[api.AnnotationInitializationWritesDrained] = "true"
	if err := storage.Patch(ctx, currentAgent, client.MergeFromWithOptions(beforeAcknowledgement, client.MergeFromWithOptimisticLock{})); err != nil {
		t.Fatal("atomically acknowledge conclusively completed initialization writes:", err)
	}
	currentAgent = readAgent()
	if slices.Contains(currentAgent.Finalizers, api.FinalizerInitializationWriter) ||
		currentAgent.Annotations[api.AnnotationInitializationWritesDrained] != "true" {
		t.Fatal("atomic drain acknowledgement was not persisted with pending retained")
	}
	observed := &initializationWriterDrainReader{
		Reader: apiReader, namespace: namespace.Name, absent: map[string]bool{},
	}
	deleted := map[string]bool{}
	unpinned, finalized := false, false
	cleanupClient := interceptor.NewClient(storage, interceptor.Funcs{
		Delete: func(callCtx context.Context, c client.WithWatch, object client.Object, options ...client.DeleteOption) error {
			secret, ok := object.(*corev1.Secret)
			if !ok || secret.Namespace != namespace.Name || committed[secret.Name] == nil {
				t.Fatalf("initialization cleanup attempted an unrelated DELETE of %T", object)
			}
			original := committed[secret.Name]
			opts := (&client.DeleteOptions{}).ApplyOptions(options)
			if unpinned || opts.Preconditions == nil || opts.Preconditions.UID == nil ||
				*opts.Preconditions.UID != original.UID || opts.Preconditions.ResourceVersion == nil ||
				*opts.Preconditions.ResourceVersion != original.ResourceVersion {
				t.Fatal("late credential DELETE must precede unpinning and use its observed UID/resourceVersion")
			}
			if err := c.Delete(callCtx, object, options...); err != nil {
				return err
			}
			deleted[secret.Name] = true
			return nil
		},
		Patch: func(callCtx context.Context, c client.WithWatch, object client.Object, patch client.Patch, options ...client.PatchOption) error {
			switch current := object.(type) {
			case *corev1.Namespace:
				if current.UID != namespaceUID || slices.Contains(current.Finalizers, api.FinalizerInitializationWriter) {
					t.Fatal("cleanup changed a different namespace or failed to remove its pin")
				}
				for _, secretName := range credentialNames {
					if !deleted[secretName] || !observed.absent[secretName] {
						t.Fatalf("namespace unpin preceded DELETE and uncached absence observation of %s", secretName)
					}
				}
				unpinned = true
			case *api.Agent:
				if !unpinned || !observed.namespaceAbsent || current.UID != agentUID ||
					slices.Contains(current.Finalizers, api.Finalizer) {
					t.Fatal("ordinary Agent finalization preceded uncached namespace absence")
				}
				finalized = true
			default:
				t.Fatalf("unexpected initialization cleanup PATCH of %T", object)
			}
			return c.Patch(callCtx, object, patch, options...)
		},
	})
	r = &controller.AgentReconciler{Client: cleanupClient, APIReader: observed, Scheme: scheme, HelmClient: hc}
	if result, err := r.Reconcile(ctx, request); err != nil || result.RequeueAfter <= 0 {
		t.Fatalf("late credential deletion must requeue for an absence observation: %+v %v", result, err)
	}
	if len(deleted) != len(credentialNames) || unpinned || finalized {
		t.Fatal("first acknowledged cleanup must delete credentials without releasing either lifetime")
	}
	assertSecretsAbsent()
	assertPinned(true)
	if !slices.Contains(readAgent().Finalizers, api.Finalizer) {
		t.Fatal("ordinary Agent finalizer was released before namespace disappearance")
	}
	for pass := 0; pass < 5 && !finalized; pass++ {
		if _, err := r.Reconcile(ctx, request); err != nil {
			t.Fatal("acknowledged initialization cleanup:", err)
		}
	}
	if !unpinned || !finalized {
		t.Fatal("bounded acknowledged cleanup did not release namespace and then Agent")
	}
	if err := apiReader.Get(ctx, namespaceKey, &corev1.Namespace{}); !apierrors.IsNotFound(err) {
		t.Fatalf("namespace persisted after spec finalization and metadata unpin: %v", err)
	}
	assertSecretsAbsent()
	currentAgent = readAgent()
	if !slices.Equal(currentAgent.Finalizers, []string{metav1.FinalizerDeleteDependents}) {
		t.Fatal("Operator must remove only its own Agent finalizer after initialization cleanup")
	}
	// No GC controller runs in envtest; now, and only now, finish foreground GC.
	beforeGC := currentAgent.DeepCopy()
	currentAgent.Finalizers = slices.DeleteFunc(currentAgent.Finalizers, func(f string) bool { return f == metav1.FinalizerDeleteDependents })
	if err := storage.Patch(ctx, currentAgent, client.MergeFromWithOptions(beforeGC, client.MergeFromWithOptimisticLock{})); err != nil {
		t.Fatal("complete foreground GC after namespace cleanup:", err)
	}
	if err := apiReader.Get(ctx, agentKey, &api.Agent{}); !apierrors.IsNotFound(err) {
		t.Fatalf("Agent retained after cleanup and foreground GC: %v", err)
	}
	replacement := newAgent()
	if err := storage.Create(ctx, replacement); err != nil {
		t.Fatal("reuse Agent name after acknowledged cleanup:", err)
	}
	replacementNamespace := newNamespace(replacement)
	if err := storage.Create(ctx, replacementNamespace); err != nil {
		t.Fatal("reuse namespace name after acknowledged cleanup:", err)
	}
	if replacement.UID == agentUID || replacementNamespace.UID == namespaceUID ||
		!reflect.DeepEqual(replacementNamespace.OwnerReferences, []metav1.OwnerReference{registryauth.Owner(replacement)}) {
		t.Fatal("replacement lifetimes did not receive new UIDs and exact ownership")
	}
	assertSecretsAbsent()
	assertNoHelm()
}

type initializationWriterAdmissionGate struct {
	entered chan string
	release chan struct{}
	once    sync.Once
	dryRuns atomic.Int32
	creates atomic.Int32
}

func (g *initializationWriterAdmissionGate) unblock() {
	g.once.Do(func() { close(g.release) })
}

func newInitializationWriterAdmissionGate(t *testing.T, storage client.Client, namespace, label string, names []string) *initializationWriterAdmissionGate {
	t.Helper()
	gate := &initializationWriterAdmissionGate{entered: make(chan string, len(names)+1), release: make(chan struct{})}
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var review admissionv1.AdmissionReview
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20)).Decode(&review); err != nil || review.Request == nil {
			http.Error(w, "invalid synthetic admission request", http.StatusBadRequest)
			return
		}
		request := review.Request
		response := &admissionv1.AdmissionResponse{UID: request.UID, Allowed: true}
		if request.Namespace == namespace && request.Operation == admissionv1.Create &&
			request.Resource.Group == "" && request.Resource.Resource == "secrets" {
			if request.DryRun != nil && *request.DryRun {
				gate.dryRuns.Add(1)
			} else if slices.Contains(names, request.Name) {
				gate.creates.Add(1)
				select {
				case gate.entered <- request.Name:
				default:
					response.Allowed = false
				}
				timer := time.NewTimer(25 * time.Second)
				defer timer.Stop()
				select {
				case <-gate.release:
				case <-r.Context().Done():
					return
				case <-timer.C:
					response.Allowed = false
					response.Result = &metav1.Status{Message: "synthetic initialization admission barrier timed out"}
				}
			}
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(admissionv1.AdmissionReview{
			TypeMeta: metav1.TypeMeta{APIVersion: admissionv1.SchemeGroupVersion.String(), Kind: "AdmissionReview"},
			Response: response,
		})
	}))
	server.Config.ReadHeaderTimeout = 5 * time.Second
	server.Config.WriteTimeout = 35 * time.Second
	server.StartTLS()
	t.Cleanup(func() {
		gate.unblock()
		server.CloseClientConnections()
		server.Close()
	})
	url := server.URL
	webhook := &admissionregistrationv1.ValidatingWebhookConfiguration{
		ObjectMeta: metav1.ObjectMeta{Name: "initialization-writer-" + label},
		Webhooks: []admissionregistrationv1.ValidatingWebhook{{
			Name: "initialization-writer.tests.cetirun.microsoft.com",
			ClientConfig: admissionregistrationv1.WebhookClientConfig{
				URL: &url, CABundle: pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}),
			},
			AdmissionReviewVersions: []string{"v1"},
			SideEffects:             ptr.To(admissionregistrationv1.SideEffectClassNone),
			FailurePolicy:           ptr.To(admissionregistrationv1.Fail), TimeoutSeconds: ptr.To[int32](30),
			NamespaceSelector: &metav1.LabelSelector{MatchLabels: map[string]string{"kubernetes.io/metadata.name": namespace}},
			ObjectSelector:    &metav1.LabelSelector{MatchLabels: map[string]string{"tests.cetirun.microsoft.com/initialization-writer": label}},
			Rules: []admissionregistrationv1.RuleWithOperations{{
				Operations: []admissionregistrationv1.OperationType{admissionregistrationv1.Create},
				Rule: admissionregistrationv1.Rule{
					APIGroups: []string{""}, APIVersions: []string{"v1"}, Resources: []string{"secrets"},
					Scope: ptr.To(admissionregistrationv1.NamespacedScope),
				},
			}},
		}},
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := storage.Create(ctx, webhook); err != nil {
		t.Fatal("register local Secret CREATE admission barrier:", err)
	}
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := storage.Delete(ctx, webhook); client.IgnoreNotFound(err) != nil {
			t.Error("remove local Secret CREATE admission barrier:", err)
		}
	})
	return gate
}

type initializationWriterRoundTripper func(*http.Request) (*http.Response, error)

func (f initializationWriterRoundTripper) RoundTrip(r *http.Request) (*http.Response, error) {
	return f(r)
}

type initializationWriterDrainReader struct {
	client.Reader
	namespace       string
	absent          map[string]bool
	namespaceAbsent bool
}

func (r *initializationWriterDrainReader) Get(ctx context.Context, key types.NamespacedName, object client.Object, options ...client.GetOption) error {
	err := r.Reader.Get(ctx, key, object, options...)
	switch object.(type) {
	case *corev1.Secret:
		if key.Namespace == r.namespace {
			r.absent[key.Name] = apierrors.IsNotFound(err)
		}
	case *corev1.Namespace:
		if key.Name == r.namespace {
			r.namespaceAbsent = apierrors.IsNotFound(err)
		}
	}
	return err
}
