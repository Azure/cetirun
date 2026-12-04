// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package helm

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"helm.sh/helm/v3/pkg/action"
	"helm.sh/helm/v3/pkg/chart"
	"helm.sh/helm/v3/pkg/chartutil"
	"helm.sh/helm/v3/pkg/registry"
)

type cacheRegistry struct {
	server    *httptest.Server
	mu        sync.Mutex
	manifests map[string][]byte
	blobs     map[string][]byte
	pulls     atomic.Int64
	denied    atomic.Bool
	latest    string
}

func newCacheRegistry(t *testing.T, version string) (*cacheRegistry, string) {
	t.Helper()
	r := &cacheRegistry{manifests: map[string][]byte{}, blobs: map[string][]byte{}}
	r.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		if r.denied.Load() || req.Header.Get("X-Test-Registry-Principal") == "denied" {
			http.Error(w, "denied", http.StatusForbidden)
			return
		}
		prefix := "/v2/helm/cetirun/"
		if !strings.HasPrefix(req.URL.Path, prefix) {
			http.NotFound(w, req)
			return
		}
		name := strings.TrimPrefix(req.URL.Path, prefix)
		var body []byte
		if name == "tags/list" {
			r.mu.Lock()
			var tags []string
			for tag := range r.manifests {
				if !strings.HasPrefix(tag, "sha256:") {
					tags = append(tags, tag)
				}
			}
			r.mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"name": "helm/cetirun", "tags": tags})
			return
		}
		switch {
		case strings.HasPrefix(name, "manifests/"):
			ref := strings.TrimPrefix(name, "manifests/")
			r.mu.Lock()
			body = r.manifests[ref]
			r.mu.Unlock()
		case strings.HasPrefix(name, "blobs/"):
			ref := strings.TrimPrefix(name, "blobs/")
			r.mu.Lock()
			body = r.blobs[ref]
			r.mu.Unlock()
			if body != nil {
				r.pulls.Add(1)
			}
		}
		if body == nil {
			http.NotFound(w, req)
			return
		}
		if strings.HasPrefix(name, "manifests/") {
			w.Header().Set("Content-Type", "application/vnd.oci.image.manifest.v1+json")
		} else {
			w.Header().Set("Content-Type", "application/octet-stream")
		}
		w.Header().Set("Content-Length", fmt.Sprint(len(body)))
		w.Header().Set("Docker-Content-Digest", cacheDigest(body))
		if req.Method != http.MethodHead {
			_, _ = w.Write(body)
		}
	}))
	t.Cleanup(r.server.Close)
	archive := cacheChartArchive(t, version, "initial")
	r.addChart(version, archive)
	return r, strings.TrimPrefix(r.server.URL, "http://")
}

func cacheChartArchive(t *testing.T, version, marker string) []byte {
	t.Helper()
	ch := &chart.Chart{
		Metadata:  &chart.Metadata{Name: "cetirun", Version: version, APIVersion: "v2", Description: marker},
		Raw:       []*chart.File{{Name: "values.yaml", Data: []byte("marker: " + marker + "\nnested:\n  value: original\n")}},
		Templates: []*chart.File{{Name: "templates/example.yaml", Data: []byte("kind: ConfigMap\n")}},
	}
	file, err := chartutil.Save(ch, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	b, err := os.ReadFile(file)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func cacheDigest(b []byte) string { return fmt.Sprintf("sha256:%x", sha256.Sum256(b)) }

func (r *cacheRegistry) addChart(tag string, archive []byte) string {
	digest := cacheDigest(archive)
	config := []byte(`{}`)
	configDigest := cacheDigest(config)
	r.mu.Lock()
	defer r.mu.Unlock()
	r.blobs[digest], r.blobs[configDigest] = archive, config
	manifest, _ := json.Marshal(map[string]any{"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json", "config": map[string]any{"mediaType": registry.ConfigMediaType, "digest": configDigest, "size": len(config)}, "layers": []any{map[string]any{"mediaType": registry.ChartLayerMediaType, "digest": digest, "size": len(archive)}}})
	manifestDigest := cacheDigest(manifest)
	r.latest = manifestDigest
	r.manifests[manifestDigest], r.manifests[tag] = manifest, manifest
	return manifestDigest
}

func cacheClient(t *testing.T, _ string) *registry.Client {
	t.Helper()
	c, err := registry.NewClient(registry.ClientOptPlainHTTP())
	if err != nil {
		t.Fatal(err)
	}
	return c
}

func TestChartCacheSingleflightAndIndependentCharts(t *testing.T) {
	r, host := newCacheRegistry(t, "1.0.0")
	c := NewClient(ChartReference{RepoURL: "oci://" + host + "/helm/cetirun", Version: "1.0.0", Digest: r.latest})
	reg := cacheClient(t, host)
	var wg sync.WaitGroup
	errs := make(chan error, 200)
	charts := make(chan *chart.Chart, 200)
	for i := 0; i < 200; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ch, err := c.loadChart(&action.Configuration{RegistryClient: reg}, "synthetic", "")
			errs <- err
			if ch != nil {
				charts <- ch
			}
		}()
	}
	wg.Wait()
	close(errs)
	close(charts)
	for err := range errs {
		if err != nil {
			t.Fatal(err)
		}
	}
	if got := r.pulls.Load(); got != 2 { // config and chart layer
		t.Fatalf("blob pulls = %d, want 2", got)
	}
	var first *chart.Chart
	var others []*chart.Chart
	for ch := range charts {
		if first == nil {
			first = ch
		} else if ch == first {
			t.Fatal("loadChart returned shared chart pointer")
		} else {
			others = append(others, ch)
		}
	}
	if first == nil || len(others) != 199 {
		t.Fatalf("independent charts = %d, want 200", len(others)+1)
	}
	first.Metadata.Description = "mutated"
	first.Values["nested"].(map[string]any)["value"] = "mutated"
	first.Templates[0].Data[0] = 'X'
	for _, other := range others {
		if other.Metadata.Description != "initial" ||
			other.Values["nested"].(map[string]any)["value"] != "original" ||
			string(other.Templates[0].Data) != "kind: ConfigMap\n" {
			t.Fatal("chart archive data was shared between callers")
		}
	}
}

func TestChartCacheReusesAcrossRegistryClientsAndRequiresResolve(t *testing.T) {
	r, host := newCacheRegistry(t, "1.0.0")
	c := NewClient(ChartReference{RepoURL: "oci://" + host + "/helm/cetirun", Version: "1.0.0", Digest: r.latest})
	for range 200 {
		reg := cacheClient(t, host)
		if _, err := c.loadChart(&action.Configuration{RegistryClient: reg}, "synthetic", ""); err != nil {
			t.Fatal(err)
		}
	}
	if got := r.pulls.Load(); got != 2 { // config and chart layer
		t.Fatalf("blob pulls = %d, want 2", got)
	}
	denied, err := registry.NewClient(registry.ClientOptPlainHTTP(), registry.ClientOptHTTPClient(&http.Client{
		Transport: roundTripperFunc(func(req *http.Request) (*http.Response, error) {
			clone := req.Clone(req.Context())
			clone.Header.Set("X-Test-Registry-Principal", "denied")
			return http.DefaultTransport.RoundTrip(clone)
		}),
	}))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := c.loadChart(&action.Configuration{RegistryClient: denied}, "synthetic", ""); err == nil {
		t.Fatal("warm cache bypassed a different client's authorization")
	}
	r.denied.Store(true)
	if _, err := c.loadChart(&action.Configuration{RegistryClient: cacheClient(t, host)}, "synthetic", ""); err == nil {
		t.Fatal("warm cache bypassed Resolve authorization failure")
	}
}

func TestChartCacheTagReplacementUsesNewDigest(t *testing.T) {
	r, host := newCacheRegistry(t, "1.0.0")
	c := NewClient(ChartReference{RepoURL: "oci://" + host + "/helm/cetirun", Version: "1.0.0"})
	reg := cacheClient(t, host)
	if _, err := c.loadChart(&action.Configuration{RegistryClient: reg}, "synthetic", ""); err != nil {
		t.Fatal(err)
	}
	replacement := cacheChartArchive(t, "1.0.0", "replacement")
	r.addChart("1.0.0", replacement)
	got, err := c.loadChart(&action.Configuration{RegistryClient: reg}, "synthetic", "")
	if err != nil {
		t.Fatal(err)
	}
	if got.Metadata.Description != "replacement" {
		t.Fatalf("tag replacement returned stale chart: %q", got.Metadata.Description)
	}
	if got := r.pulls.Load(); got != 4 {
		t.Fatalf("blob pulls after tag replacement = %d, want 4", got)
	}
}

func TestChartCacheInvalidMetadataIsNotRetained(t *testing.T) {
	r, host := newCacheRegistry(t, "0.9.0")
	c := NewClient(ChartReference{RepoURL: "oci://" + host + "/helm/cetirun", Version: "1.0.0", Digest: r.latest})
	reg := cacheClient(t, host)
	for i := 0; i < 2; i++ {
		if _, err := c.loadChart(&action.Configuration{RegistryClient: reg}, "synthetic", ""); err == nil {
			t.Fatal("accepted invalid metadata")
		}
	}
	if got := r.pulls.Load(); got != 4 {
		t.Fatalf("invalid chart was cached: blob pulls = %d, want 4", got)
	}
	if len(c.charts) != 0 {
		t.Fatalf("invalid chart remained cached: %d entries", len(c.charts))
	}
}

func TestChartCacheBoundsEntriesAndBytes(t *testing.T) {
	c := NewClient(ChartReference{})
	c.chartsMu.Lock()
	for i := 0; i < maxCachedCharts+1; i++ {
		c.cacheArchiveLocked(fmt.Sprintf("registry.example/chart@sha256:%064x", i), []byte{byte(i)})
	}
	if len(c.charts) != maxCachedCharts {
		t.Fatalf("cached charts = %d, want %d", len(c.charts), maxCachedCharts)
	}
	if c.chartBytes > maxCachedChartBytes {
		t.Fatalf("cached bytes = %d, exceeds %d", c.chartBytes, maxCachedChartBytes)
	}
	c.chartsMu.Unlock()

	c = NewClient(ChartReference{})
	c.chartsMu.Lock()
	c.cacheArchiveLocked("large-a", make([]byte, 32<<20))
	c.cacheArchiveLocked("large-b", make([]byte, 32<<20))
	c.cacheArchiveLocked("large-c", []byte{1})
	if _, ok := c.charts["large-a"]; ok {
		t.Fatal("byte capacity did not evict the oldest archive")
	}
	wantBytes := int64(32<<20) + 1
	if c.chartBytes != wantBytes || len(c.charts) != 2 {
		t.Fatalf("byte capacity accounting = %d bytes in %d entries", c.chartBytes, len(c.charts))
	}
	c.cacheArchiveLocked("large-c", []byte{1})
	c.cacheArchiveLocked("too-large", make([]byte, maxCachedChartBytes+1))
	if c.chartBytes != wantBytes || len(c.charts) != 2 {
		t.Fatal("duplicate or oversized archive changed cache accounting")
	}
	if c.chartBytes > maxCachedChartBytes {
		t.Fatalf("byte-bounded cache = %d, exceeds %d", c.chartBytes, maxCachedChartBytes)
	}
	c.chartsMu.Unlock()
}

func TestChartCachePreservesUnpinnedVersionSelection(t *testing.T) {
	r, host := newCacheRegistry(t, "1.0.0")
	r.addChart("v1.0.0", cacheChartArchive(t, "1.0.0", "alias"))
	r.addChart("1.2.0_build.7", cacheChartArchive(t, "1.2.0+build.7", "minor"))
	r.addChart("2.0.0", cacheChartArchive(t, "2.0.0", "major"))
	c := NewClient(ChartReference{RepoURL: "oci://" + host + "/helm/cetirun", Version: "1.0.0"})
	cfg := &action.Configuration{RegistryClient: cacheClient(t, host)}
	for _, tc := range []struct{ requested, selected string }{{"v1.0.0", "1.0.0"}, {"1.x", "1.2.0+build.7"}} {
		got, err := c.loadChart(cfg, "synthetic", tc.requested)
		if err != nil {
			t.Fatal(err)
		}
		if got.Metadata.Version != tc.selected {
			t.Fatalf("%s selected %s, want %s", tc.requested, got.Metadata.Version, tc.selected)
		}
	}
	r.addChart("1.3.0", cacheChartArchive(t, "1.3.0", "new-minor"))
	got, err := c.loadChart(cfg, "synthetic", "1.x")
	if err != nil || got.Metadata.Version != "1.3.0" {
		t.Fatalf("constraint did not refresh its selection: chart=%v err=%v", got, err)
	}
}

func TestChartCacheRejectsInvalidArchivesAndCorruptContent(t *testing.T) {
	for _, corrupt := range []bool{false, true} {
		t.Run(fmt.Sprintf("corrupt-digest-%t", corrupt), func(t *testing.T) {
			r, host := newCacheRegistry(t, "1.0.0")
			if corrupt {
				r.mu.Lock()
				for digest, blob := range r.blobs {
					if string(blob) != "{}" {
						// MTIME is outside the gzip payload checksum. Alter it
						// without changing length or making the chart unreadable,
						// so only content-digest verification rejects these bytes.
						changed := append([]byte(nil), blob...)
						changed[4] ^= 1
						if _, err := validatedChartArchive(changed, "1.0.0", false); err != nil {
							t.Fatalf("corruption fixture is not a readable chart: %v", err)
						}
						r.blobs[digest] = changed
					}
				}
				r.mu.Unlock()
			} else {
				r.addChart("1.0.0", []byte("not a chart archive"))
			}
			c := NewClient(ChartReference{RepoURL: "oci://" + host + "/helm/cetirun", Version: "1.0.0"})
			cfg := &action.Configuration{RegistryClient: cacheClient(t, host)}
			for range 2 {
				if _, err := c.loadChart(cfg, "synthetic", ""); err == nil {
					t.Fatal("accepted an invalid archive")
				}
			}
			if len(c.charts) != 0 || c.chartBytes != 0 {
				t.Fatal("retained failed download in cache")
			}
		})
	}
}

func TestChartCacheEvictsLeastRecentlyReadArchive(t *testing.T) {
	r, host := newCacheRegistry(t, "1.0.0")
	c := NewClient(ChartReference{RepoURL: "oci://" + host + "/helm/cetirun", Version: "1.0.0"})
	cfg := &action.Configuration{RegistryClient: cacheClient(t, host)}
	keys := make([]string, maxCachedCharts+1)
	for i := range keys {
		version := fmt.Sprintf("1.0.%d", i)
		digest := r.addChart(version, cacheChartArchive(t, version, "lru"))
		keys[i] = host + "/helm/cetirun@" + digest
		if i == maxCachedCharts {
			// Reading the oldest entry must protect it from eviction.
			if _, err := c.loadChart(cfg, "synthetic", "1.0.0"); err != nil {
				t.Fatal(err)
			}
		}
		if _, err := c.loadChart(cfg, "synthetic", version); err != nil {
			t.Fatal(err)
		}
	}
	if _, ok := c.charts[keys[0]]; !ok {
		t.Fatal("evicted the recently read archive")
	}
	if _, ok := c.charts[keys[1]]; ok {
		t.Fatal("retained the least recently used archive")
	}
	var bytes int64
	for _, entry := range c.charts {
		bytes += int64(len(entry.archive))
	}
	if bytes != c.chartBytes || len(c.charts) != maxCachedCharts {
		t.Fatalf("cache accounting: %d bytes, recorded %d, entries %d", bytes, c.chartBytes, len(c.charts))
	}
}

func TestChartCacheRechecksPinnedMetadataAfterUnpinnedLoad(t *testing.T) {
	r, host := newCacheRegistry(t, "0.9.0")
	c := NewClient(ChartReference{RepoURL: "oci://" + host + "/helm/cetirun", Version: "1.0.0", Digest: r.latest})
	cfg := &action.Configuration{RegistryClient: cacheClient(t, host)}
	if _, err := c.loadChart(cfg, "synthetic", "0.9.0"); err != nil {
		t.Fatal(err)
	}
	if len(c.charts) != 1 {
		t.Fatal("unpinned load did not warm the archive cache")
	}
	if _, err := c.loadChart(cfg, "synthetic", ""); err == nil || !strings.Contains(err.Error(), "pinned runtime chart metadata") {
		t.Fatalf("cached archive bypassed pinned version validation: %v", err)
	}
	if r.pulls.Load() != 2 {
		t.Fatal("pinned metadata test did not use the already cached archive")
	}
}
