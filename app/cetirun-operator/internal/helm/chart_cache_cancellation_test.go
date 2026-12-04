// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package helm

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestChartCacheKeepsInspectionCancellationIndependent(t *testing.T) {
	r, _ := newCacheRegistry(t, "1.0.0")
	blocked := make(chan struct{})
	var blockFirst atomic.Bool
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		if req.Method == http.MethodGet && strings.Contains(req.URL.Path, "/blobs/") && blockFirst.CompareAndSwap(false, true) {
			close(blocked)
			<-req.Context().Done()
			return
		}
		r.server.Config.Handler.ServeHTTP(w, req)
	}))
	t.Cleanup(server.Close)
	client := NewClient(ChartReference{
		RepoURL: "oci://" + strings.TrimPrefix(server.URL, "http://") + "/helm/cetirun",
		Version: "1.0.0",
	})
	firstContext, cancelFirst := context.WithCancel(t.Context())
	t.Cleanup(cancelFirst)
	firstResult := make(chan error, 1)
	go func() {
		_, err := client.InspectChart(firstContext, "")
		firstResult <- err
	}()
	select {
	case <-blocked:
	case err := <-firstResult:
		t.Fatalf("first inspection did not reach blocked blob: %v", err)
	case <-time.After(5 * time.Second):
		t.Fatal("first inspection did not start its blob download")
	}

	// A second inspection creates a different registry client and must finish
	// even while the first client's transport is blocked. Sharing in-flight
	// work across clients would make this independent request time out.
	secondContext, cancelSecond := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancelSecond()
	if _, err := client.InspectChart(secondContext, ""); err != nil {
		t.Fatalf("independent inspection inherited blocked download: %v", err)
	}
	cancelFirst()
	select {
	case err := <-firstResult:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("canceled inspection error = %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("canceled inspection did not finish")
	}

	// An archive warmed by another request cannot bypass cancellation or the
	// current request's registry authorization check.
	canceled, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := client.InspectChart(canceled, ""); !errors.Is(err, context.Canceled) {
		t.Fatalf("warm cache ignored canceled inspection: %v", err)
	}
}
