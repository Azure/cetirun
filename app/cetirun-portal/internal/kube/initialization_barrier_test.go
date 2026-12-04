// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package kube

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
	"testing"
	"time"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

func TestInitializationDrainRecordsCreatedNamespaceUIDAfterOrphaning(t *testing.T) {
	ctx := context.Background()
	storage := newFakeClient()
	var createdUID string
	creator := func(ctx context.Context, object client.Object, options ...client.CreateOption) error {
		if err := storage.Create(ctx, object, options...); err != nil {
			return err
		}
		if namespace, ok := object.(*corev1.Namespace); ok {
			createdUID = string(namespace.UID)
			agent := &api.Agent{}
			if err := storage.Get(ctx, client.ObjectKey{Name: "alice"}, agent); err != nil {
				return err
			}
			if err := storage.Delete(ctx, agent, client.PropagationPolicy(metav1.DeletePropagationOrphan)); err != nil {
				return err
			}
			orphan := namespace.DeepCopy()
			orphan.OwnerReferences = nil
			if err := storage.Update(ctx, orphan); err != nil {
				return err
			}
		}
		return nil
	}
	_, err := createBarrierAgent(ctx, NewClient(storage, creator))
	if !errors.Is(err, ErrInstanceInitializationFailed) || createdUID == "" {
		t.Fatalf("expected interrupted initialization with a created namespace: %v", err)
	}
	agent := requireWriterBarrier(t, storage, false)
	if agent.Annotations[api.AnnotationInitializationNamespaceUID] != createdUID || !IsInstanceInitializationPending(agent) {
		t.Fatal("drain acknowledgement lost the original namespace identity")
	}
	namespace := &corev1.Namespace{}
	if err := storage.Get(ctx, client.ObjectKey{Name: "cetirun-alice"}, namespace); err != nil ||
		len(namespace.OwnerReferences) != 0 || !slices.Contains(namespace.Finalizers, api.FinalizerInitializationWriter) {
		t.Fatalf("orphan fixture lost its protected namespace: %v", err)
	}
}

func TestInitializationDrainDoesNotBindExistingNamespace(t *testing.T) {
	ctx := context.Background()
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "cetirun-alice", UID: "unrelated-namespace"}}
	storage := newFakeClient(namespace)
	_, err := createBarrierAgent(ctx, NewClient(storage, storage.Create))
	if !errors.Is(err, ErrInstanceInitializationFailed) || !apierrors.IsAlreadyExists(err) {
		t.Fatalf("expected namespace creation conflict: %v", err)
	}
	agent := requireWriterBarrier(t, storage, false)
	if _, bound := agent.Annotations[api.AnnotationInitializationNamespaceUID]; bound {
		t.Fatal("failed CREATE bound an existing namespace to the Agent")
	}
}

func TestInitializationCompletionPersistsNamespaceIdentity(t *testing.T) {
	ctx := context.Background()
	storage := newFakeClient()
	agent, err := createBarrierAgent(ctx, NewClient(storage, storage.Create))
	if err != nil {
		t.Fatal(err)
	}
	namespace := &corev1.Namespace{}
	if err := storage.Get(ctx, client.ObjectKey{Name: "cetirun-alice"}, namespace); err != nil {
		t.Fatal(err)
	}
	if namespace.UID == "" || agent.Annotations[api.AnnotationInitializationNamespaceUID] != string(namespace.UID) {
		t.Fatal("completed initialization did not persist its namespace UID")
	}
}

func createBarrierAgent(ctx context.Context, c *Client) (*api.Agent, error) {
	return c.CreateInstance(ctx, "alice", "Alice", "", "alice@example.com", "", api.HarnessSpec{}, "dummy-gateway", "", "")
}

func requireWriterBarrier(t *testing.T, storage client.Client, active bool) *api.Agent {
	t.Helper()
	agent := &api.Agent{}
	if err := storage.Get(context.Background(), client.ObjectKey{Name: "alice"}, agent); err != nil {
		t.Fatal(err)
	}
	if slices.Contains(agent.Finalizers, api.FinalizerInitializationWriter) != active {
		t.Fatalf("unexpected writer finalizers: %v", agent.Finalizers)
	}
	if (agent.Annotations[api.AnnotationInitializationWritesDrained] == "true") == active {
		t.Fatalf("unexpected writer acknowledgement: %v", agent.Annotations)
	}
	return agent
}

func TestInitializationBarrierRequiresExplicitSingleAttemptCreator(t *testing.T) {
	storage := newFakeClient()
	if _, err := createBarrierAgent(context.Background(), NewClient(storage)); err == nil {
		t.Fatal("initialization accepted an unconfigured mutation client")
	}
	for _, list := range []client.ObjectList{&api.AgentList{}, &corev1.NamespaceList{}, &corev1.SecretList{}} {
		if err := storage.List(context.Background(), list); err != nil {
			t.Fatal(err)
		}
		switch objects := list.(type) {
		case *api.AgentList:
			if len(objects.Items) != 0 {
				t.Fatal("unconfigured creation reserved an Agent")
			}
		case *corev1.NamespaceList:
			if len(objects.Items) != 0 {
				t.Fatal("unconfigured creation created a namespace")
			}
		case *corev1.SecretList:
			if len(objects.Items) != 0 {
				t.Fatal("unconfigured creation wrote credentials")
			}
		}
	}
}

func TestInitializationBarrierPinsNamespaceDuringOutstandingWrite(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	storage := newFakeClient()
	submitted, release := make(chan struct{}), make(chan struct{})
	creator := func(ctx context.Context, object client.Object, options ...client.CreateOption) error {
		if _, secret := object.(*corev1.Secret); secret {
			close(submitted)
			select {
			case <-release:
			case <-ctx.Done():
				return ctx.Err()
			}
		}
		return storage.Create(ctx, object, options...)
	}
	result := make(chan error, 1)
	go func() {
		_, err := createBarrierAgent(ctx, NewClient(storage, creator))
		result <- err
	}()
	select {
	case <-submitted:
	case <-ctx.Done():
		t.Fatal("credential request was not submitted")
	}
	agent := requireWriterBarrier(t, storage, true)
	namespace := &corev1.Namespace{}
	if err := storage.Get(ctx, client.ObjectKey{Name: "cetirun-alice"}, namespace); err != nil {
		t.Fatal(err)
	}
	uid := namespace.UID
	if !slices.Contains(namespace.Finalizers, api.FinalizerInitializationWriter) ||
		len(namespace.OwnerReferences) != 1 || namespace.OwnerReferences[0].UID != agent.UID {
		t.Fatal("credential request was submitted without a pinned, owned namespace")
	}
	if err := storage.Delete(ctx, namespace); err != nil {
		t.Fatal(err)
	}
	replacement := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace.Name, UID: "replacement-namespace"}}
	if err := storage.Create(ctx, replacement); !apierrors.IsAlreadyExists(err) {
		t.Fatalf("outstanding write did not prevent namespace reuse: %v", err)
	}
	close(release)
	if err := <-result; !errors.Is(err, ErrInstanceInitializationFailed) {
		t.Fatalf("terminating namespace was accepted as initialized: %v", err)
	}
	requireWriterBarrier(t, storage, false)
	if err := storage.Get(ctx, client.ObjectKeyFromObject(namespace), namespace); err != nil ||
		namespace.UID != uid || !slices.Contains(namespace.Finalizers, api.FinalizerInitializationWriter) {
		t.Fatalf("namespace protection was lost before owned cleanup: %v", err)
	}
	secret := &corev1.Secret{}
	if err := storage.Get(ctx, client.ObjectKey{Namespace: namespace.Name, Name: "gateway-token"}, secret); err != nil {
		t.Fatalf("delayed write did not finish in the pinned namespace: %v", err)
	}
}

func TestInitializationBarrierRetainsUnknownWriteAfterLateCommit(t *testing.T) {
	for _, delayedKind := range []string{"namespace", "secret"} {
		t.Run(delayedKind, func(t *testing.T) {
			ctx := context.Background()
			storage := newFakeClient()
			var delayed client.Object
			creator := func(ctx context.Context, object client.Object, options ...client.CreateOption) error {
				_, namespace := object.(*corev1.Namespace)
				_, secret := object.(*corev1.Secret)
				if delayedKind == "namespace" && namespace || delayedKind == "secret" && secret {
					delayed = object.DeepCopyObject().(client.Object)
					return apierrors.NewTimeoutError("synthetic lost create response", 0)
				}
				return storage.Create(ctx, object, options...)
			}
			_, err := createBarrierAgent(ctx, NewClient(storage, creator))
			if !errors.Is(err, ErrInitializationWritesUnconfirmed) || delayed == nil {
				t.Fatalf("unknown result was not retained: %v", err)
			}
			agent := requireWriterBarrier(t, storage, true)
			if err := storage.Delete(ctx, agent); err != nil {
				t.Fatal(err)
			}
			// A fresh Portal cannot resume or replace the registered writer.
			if _, err := createBarrierAgent(ctx, NewClient(storage, storage.Create)); !apierrors.IsAlreadyExists(err) {
				t.Fatalf("restart reused an unacknowledged Agent name: %v", err)
			}
			if err := storage.Create(ctx, delayed); err != nil {
				t.Fatal(err)
			}
			// Observing a committed object is not an acknowledgement from the
			// original writer and must not automatically unlock cleanup.
			requireWriterBarrier(t, storage, true)
			namespace := &corev1.Namespace{}
			if err := storage.Get(ctx, client.ObjectKey{Name: "cetirun-alice"}, namespace); err != nil {
				t.Fatal(err)
			}
			if err := storage.Delete(ctx, namespace); err != nil {
				t.Fatal(err)
			}
			if err := storage.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace.Name}}); !apierrors.IsAlreadyExists(err) {
				t.Fatalf("late commit allowed namespace reuse without acknowledgement: %v", err)
			}
		})
	}
}

func TestInitializationBarrierAcknowledgesDefinitiveRejection(t *testing.T) {
	storage := newFakeClient()
	creator := func(ctx context.Context, object client.Object, options ...client.CreateOption) error {
		if _, secret := object.(*corev1.Secret); secret {
			return apierrors.NewForbidden(corev1.SchemeGroupVersion.WithResource("secrets").GroupResource(), object.GetName(), errors.New("synthetic denial"))
		}
		return storage.Create(ctx, object, options...)
	}
	if _, err := createBarrierAgent(context.Background(), NewClient(storage, creator)); !apierrors.IsForbidden(err) {
		t.Fatalf("definitive rejection was lost: %v", err)
	}
	agent := requireWriterBarrier(t, storage, false)
	if !IsInstanceInitializationPending(agent) || !slices.Contains(agent.Finalizers, api.Finalizer) {
		t.Fatal("failed initialization lost its recovery lifecycle")
	}
	namespace := &corev1.Namespace{}
	if err := storage.Get(context.Background(), client.ObjectKey{Name: "cetirun-alice"}, namespace); err != nil ||
		!slices.Contains(namespace.Finalizers, api.FinalizerInitializationWriter) {
		t.Fatalf("cleanup must own release of a failed namespace: %v", err)
	}
}

func TestInitializationBarrierAcknowledgesSettledWritesAfterCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	storage := newFakeClient()
	guarded := interceptor.NewClient(storage.(client.WithWatch), interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, object client.Object, options ...client.GetOption) error {
			if err := ctx.Err(); err != nil {
				return err
			}
			return c.Get(ctx, key, object, options...)
		},
	})
	creator := func(ctx context.Context, object client.Object, options ...client.CreateOption) error {
		if err := storage.Create(ctx, object, options...); err != nil {
			return err
		}
		if _, secret := object.(*corev1.Secret); secret {
			cancel()
		}
		return nil
	}
	if _, err := createBarrierAgent(ctx, NewClient(guarded, creator)); !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled initialization unexpectedly completed: %v", err)
	}
	requireWriterBarrier(t, storage, false)
}

func TestInitializationBarrierDoesNotAcknowledgePanickingWriter(t *testing.T) {
	storage := newFakeClient()
	creator := func(ctx context.Context, object client.Object, options ...client.CreateOption) error {
		if _, secret := object.(*corev1.Secret); secret {
			panic("synthetic in-flight writer panic")
		}
		return storage.Create(ctx, object, options...)
	}
	func() {
		defer func() {
			if recover() == nil {
				t.Error("writer did not panic")
			}
		}()
		_, _ = createBarrierAgent(context.Background(), NewClient(storage, creator))
	}()
	requireWriterBarrier(t, storage, true)
}

func TestInitializationBarrierUnconfirmedAcknowledgementDoesNotReplayWrites(t *testing.T) {
	for _, committed := range []bool{false, true} {
		t.Run(map[bool]string{false: "not-committed", true: "committed-response-lost"}[committed], func(t *testing.T) {
			storage := newFakeClient()
			creates, acknowledgements := 0, 0
			guarded := interceptor.NewClient(storage.(client.WithWatch), interceptor.Funcs{
				Patch: func(ctx context.Context, c client.WithWatch, object client.Object, patch client.Patch, options ...client.PatchOption) error {
					if _, ok := object.(*api.Agent); !ok {
						return c.Patch(ctx, object, patch, options...)
					}

					acknowledgements++
					if committed {
						if err := c.Patch(ctx, object, patch, options...); err != nil {
							return err
						}
					}
					return apierrors.NewTimeoutError("synthetic acknowledgement response loss", 0)
				},
			})
			creator := func(ctx context.Context, object client.Object, options ...client.CreateOption) error {
				creates++
				return storage.Create(ctx, object, options...)
			}
			result, err := createBarrierAgent(context.Background(), NewClient(guarded, creator))
			if !errors.Is(err, ErrInitializationWritesUnconfirmed) || result == nil || creates != 3 || acknowledgements != 1 {
				t.Fatalf("uncertain acknowledgement replayed writes or lost the persisted Agent: %v creates=%d acknowledgements=%d", err, creates, acknowledgements)
			}
			requireWriterBarrier(t, storage, !committed)
			secret := &corev1.Secret{}
			if err := storage.Get(context.Background(), client.ObjectKey{Namespace: "cetirun-alice", Name: "gateway-token"}, secret); err != nil {
				t.Fatal("acknowledgement failure rolled back a completed write:", err)
			}
		})
	}
}

func TestInitializationBarrierMetadataPinsUIDAndResourceVersion(t *testing.T) {
	storage := newFakeClient()
	patches := 0
	guarded := interceptor.NewClient(storage.(client.WithWatch), interceptor.Funcs{
		Patch: func(ctx context.Context, c client.WithWatch, object client.Object, patch client.Patch, options ...client.PatchOption) error {
			data, err := patch.Data(object)
			if err != nil {
				t.Fatal(err)
			}
			var document struct {
				Metadata metav1.ObjectMeta `json:"metadata"`
			}
			if err := json.Unmarshal(data, &document); err != nil {
				t.Fatal(err)
			}
			if document.Metadata.UID == "" || document.Metadata.UID != object.GetUID() ||
				document.Metadata.ResourceVersion == "" || document.Metadata.ResourceVersion != object.GetResourceVersion() {
				t.Fatalf("initialization metadata patch lost its UID/resourceVersion: %s", data)
			}
			patches++
			return c.Patch(ctx, object, patch, options...)
		},
	})
	if _, err := createBarrierAgent(context.Background(), NewClient(guarded, guarded.Create)); err != nil {
		t.Fatal(err)
	}
	if patches != 2 {
		t.Fatalf("expected namespace release followed by Agent acknowledgement, got %d patches", patches)
	}
}
