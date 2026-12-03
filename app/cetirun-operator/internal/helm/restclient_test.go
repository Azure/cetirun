// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package helm

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/rest"
)

func TestInClusterClientGetterMemoizesDiscoveryAndMapper(t *testing.T) {
	getter := restClientGetter(&rest.Config{Host: "https://cluster.example.test"}, "cetirun-system")

	firstDiscovery, err := getter.ToDiscoveryClient()
	if err != nil {
		t.Fatal(err)
	}
	secondDiscovery, err := getter.ToDiscoveryClient()
	if err != nil {
		t.Fatal(err)
	}
	if firstDiscovery != secondDiscovery {
		t.Fatal("ToDiscoveryClient returned a new cache for the same Helm action")
	}

	firstMapper, err := getter.ToRESTMapper()
	if err != nil {
		t.Fatal(err)
	}
	secondMapper, err := getter.ToRESTMapper()
	if err != nil {
		t.Fatal(err)
	}
	if firstMapper != secondMapper {
		t.Fatal("ToRESTMapper returned a new mapper for the same Helm action")
	}
	thirdDiscovery, err := getter.ToDiscoveryClient()
	if err != nil {
		t.Fatal(err)
	}
	if firstDiscovery != thirdDiscovery {
		t.Fatal("ToRESTMapper replaced the action's discovery cache")
	}

	// The getter must not make a client shared across actions. This also keeps
	// operation-specific rest.Config wrappers and cancellation boundaries local.
	other := restClientGetter(&rest.Config{Host: "https://cluster.example.test"}, "cetirun-system")
	otherDiscovery, err := other.ToDiscoveryClient()
	if err != nil {
		t.Fatal(err)
	}
	if firstDiscovery == otherDiscovery {
		t.Fatal("discovery cache was shared across Helm actions")
	}
}

func TestInClusterClientGetterMemoizationIsSafeForConcurrentCallers(t *testing.T) {
	getter := restClientGetter(&rest.Config{Host: "https://cluster.example.test"}, "cetirun-system")
	const callers = 32
	results := make([]any, callers)
	errs := make([]error, callers)
	var wg sync.WaitGroup
	for i := range callers {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			results[i], errs[i] = getter.ToDiscoveryClient()
		}(i)
	}
	wg.Wait()
	for i := range callers {
		if errs[i] != nil {
			t.Fatal(errs[i])
		}
		if results[i] != results[0] {
			t.Fatal("concurrent callers did not receive the memoized discovery cache")
		}
	}
}

func TestInClusterClientGetterMapperRefreshesAfterNoMatch(t *testing.T) {
	var available atomic.Bool
	var discoveryRequests atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		var value any
		switch r.URL.Path {
		case "/apis":
			value = metav1.APIGroupList{Groups: []metav1.APIGroup{{
				Name: "example.com", Versions: []metav1.GroupVersionForDiscovery{{
					GroupVersion: "example.com/v1", Version: "v1",
				}}, PreferredVersion: metav1.GroupVersionForDiscovery{GroupVersion: "example.com/v1", Version: "v1"},
			}}}
		case "/apis/example.com/v1":
			discoveryRequests.Add(1)
			resources := []metav1.APIResource{}
			if available.Load() {
				resources = append(resources, metav1.APIResource{Name: "widgets", Kind: "Widget", Verbs: []string{"get"}})
			}
			value = metav1.APIResourceList{GroupVersion: "example.com/v1", APIResources: resources}
		default:
			http.NotFound(w, r)
			return
		}
		if err := json.NewEncoder(w).Encode(value); err != nil {
			t.Error(err)
		}
	}))
	defer server.Close()

	getter := restClientGetter(&rest.Config{Host: server.URL}, "cetirun-system")
	mapper, err := getter.ToRESTMapper()
	if err != nil {
		t.Fatal(err)
	}
	groupKind := schema.GroupKind{Group: "example.com", Kind: "Widget"}
	if _, err := mapper.RESTMapping(groupKind, "v1"); err == nil {
		t.Fatal("RESTMapping unexpectedly found a resource before the API was published")
	}
	available.Store(true)
	if resetter, ok := mapper.(interface{ Reset() }); ok {
		resetter.Reset()
	} else {
		t.Fatal("cached mapper does not expose Reset")
	}
	mapping, err := mapper.RESTMapping(groupKind, "v1")
	if err != nil {
		t.Fatalf("RESTMapping after discovery reset: %v", err)
	}
	if mapping.Resource != (schema.GroupVersionResource{Group: "example.com", Version: "v1", Resource: "widgets"}) {
		t.Fatalf("resource = %v", mapping.Resource)
	}
	requestsAfterReset := discoveryRequests.Load()
	if requestsAfterReset != 2 {
		t.Fatalf("resource discovery requests = %d, want one before and one after reset", requestsAfterReset)
	}
	for range 200 {
		// Helm asks for the getter repeatedly while building a release. Each
		// request must reuse the discovery already populated by this action.
		sameMapper, err := getter.ToRESTMapper()
		if err != nil {
			t.Fatal(err)
		}
		if _, err := sameMapper.RESTMapping(groupKind, "v1"); err != nil {
			t.Fatal(err)
		}
	}
	if got := discoveryRequests.Load(); got != requestsAfterReset {
		t.Fatalf("repeated mappings performed discovery: requests = %d, want %d", got, requestsAfterReset)
	}
}

func TestInClusterClientGetterKeepsTransportWrappersPerAction(t *testing.T) {
	var seenHeadersMu sync.Mutex
	var seenHeaders []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got := r.Header.Get("X-CetiRun-Action")
		seenHeadersMu.Lock()
		seenHeaders = append(seenHeaders, got)
		seenHeadersMu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/api" {
			_, _ = w.Write([]byte(`{"kind":"APIVersions","apiVersion":"v1","versions":[]}`))
			return
		}
		_, _ = w.Write([]byte(`{"kind":"APIGroupList","apiVersion":"v1","groups":[]}`))
	}))
	defer server.Close()

	newConfig := func(action string) *rest.Config {
		return &rest.Config{Host: server.URL, WrapTransport: func(rt http.RoundTripper) http.RoundTripper {
			return roundTripperFunc(func(req *http.Request) (*http.Response, error) {
				clone := req.Clone(req.Context())
				clone.Header.Set("X-CetiRun-Action", action)
				return rt.RoundTrip(clone)
			})
		}}
	}
	first := restClientGetter(newConfig("one"), "cetirun-system")
	second := restClientGetter(newConfig("two"), "cetirun-system")
	if _, err := first.ToDiscoveryClient(); err != nil {
		t.Fatal(err)
	}
	if _, err := second.ToDiscoveryClient(); err != nil {
		t.Fatal(err)
	}
	if _, err := first.discovery.ServerGroups(); err != nil {
		t.Fatal(err)
	}
	if _, err := second.discovery.ServerGroups(); err != nil {
		t.Fatal(err)
	}
	seenHeadersMu.Lock()
	defer seenHeadersMu.Unlock()
	// Each action discovers core (/api) and named (/apis) API groups.
	want := []string{"one", "one", "two", "two"}
	if len(seenHeaders) != len(want) {
		t.Fatalf("transport headers = %v, want %v", seenHeaders, want)
	}
	for i := range want {
		if seenHeaders[i] != want[i] {
			t.Fatalf("transport headers = %v, want %v", seenHeaders, want)
		}
	}
}

type roundTripperFunc func(*http.Request) (*http.Response, error)

func (f roundTripperFunc) RoundTrip(req *http.Request) (*http.Response, error) { return f(req) }
