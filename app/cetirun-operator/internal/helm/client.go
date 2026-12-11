// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package helm

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxworkload"
	"helm.sh/helm/v3/pkg/action"
	"helm.sh/helm/v3/pkg/chart"
	"helm.sh/helm/v3/pkg/registry"
	"helm.sh/helm/v3/pkg/release"
	"helm.sh/helm/v3/pkg/storage/driver"
	corev1 "k8s.io/api/core/v1"
	typedcore "k8s.io/client-go/kubernetes/typed/core/v1"
	"k8s.io/client-go/rest"
	"sigs.k8s.io/controller-runtime/pkg/log"
)

// ChartReference describes how to locate and load a Helm chart from an OCI registry.
type ChartReference struct {
	// RepoURL is the OCI registry URL (e.g., "oci://cetirun.azurecr.io/helm/cetirun").
	RepoURL string

	// Version is the semantic version of the chart (e.g., "0.1.0").
	Version string

	// Digest pins the OCI manifest for Version only. Other Agent versions keep
	// their own version selection instead of inheriting this release's archive.
	Digest string
}

// Validate checks whether the ChartReference configuration is valid.
func (ref *ChartReference) Validate() error {
	if ref.RepoURL == "" {
		return fmt.Errorf("RepoURL must be specified")
	}
	if !strings.HasPrefix(ref.RepoURL, "oci://") {
		return fmt.Errorf("OCI registry URL must start with oci://")
	}
	if ref.Version == "" {
		return fmt.Errorf("Version must be specified")
	}
	if ref.Digest != "" && !regexp.MustCompile(`^sha256:[0-9a-f]{64}$`).MatchString(ref.Digest) {
		return fmt.Errorf("Digest must be a lowercase sha256 OCI manifest digest")
	}
	return nil
}

// Client wraps the Helm action configuration and provides high-level install/upgrade/uninstall operations.
type Client struct {
	chartRef   ChartReference
	writesMu   sync.Mutex
	writes     map[string]*releaseWriteState
	writer     WriterIdentity
	pods       func(context.Context, string, string) (*corev1.Pod, error)
	secrets    func(*action.Configuration, string) (typedcore.SecretInterface, error)
	quotas     func(*action.Configuration, string) (typedcore.ResourceQuotaInterface, error)
	chartsMu   sync.Mutex
	charts     map[string]cachedChart
	inflight   map[chartLoadKey]*chartLoad
	chartBytes int64
	cacheClock uint64
}

// NewClient creates a new Helm client that loads the chart based on the provided ChartReference.
func NewClient(chartRef ChartReference) *Client {
	return &Client{chartRef: chartRef, charts: make(map[string]cachedChart), inflight: make(map[chartLoadKey]*chartLoad)}
}

// loadChart resolves the chart with the current registry client before reusing
// an immutable archive. cfg must have RegistryClient set (done by actionConfig).
// version overrides the default chart version; if empty, c.chartRef.Version is used.
func (c *Client) loadChart(cfg *action.Configuration, namespace, version string) (*chart.Chart, error) {
	if version == "" {
		version = c.chartRef.Version
	}
	logger := log.Log.WithName("helm").WithValues("namespace", namespace)
	chartURL := fmt.Sprintf("%s:%s", c.chartRef.RepoURL, version)
	pinned := version == c.chartRef.Version && c.chartRef.Digest != ""
	if pinned {
		chartURL = c.chartRef.RepoURL + "@" + c.chartRef.Digest
	}
	logger.V(1).Info("Resolving chart from OCI registry", "url", chartURL)
	if cfg == nil || cfg.RegistryClient == nil {
		return nil, fmt.Errorf("registry client is required")
	}
	ref := strings.TrimPrefix(chartURL, "oci://")
	if !pinned {
		// Preserve Helm's version selection (including semver constraints and
		// OCI tag normalization) without caching a mutable tag-to-digest map.
		parsed, err := url.Parse(chartURL)
		if err != nil {
			return nil, &ChartDownloadError{Chart: chartURL, Version: version, Err: err}
		}
		selected, err := cfg.RegistryClient.ValidateReference(chartURL, version, parsed)
		if err != nil {
			return nil, &ChartDownloadError{Chart: chartURL, Version: version, Err: err}
		}
		// ValidateReference returns repository:tag with SemVer build metadata
		// written as '+'. Resolve expects the OCI spelling ('_') in the tag.
		repository, tag, _ := strings.Cut(selected.Path, ":")
		selected.Path = repository + ":" + strings.ReplaceAll(tag, "+", "_")
		ref = strings.TrimPrefix(selected.String(), "oci://")
	}
	// Resolve every reference, including pinned digests. Besides turning a tag
	// into its immutable identity, this performs an authorization check for the
	// current registry client before an archive can be served from the cache.
	descriptor, resolveErr := cfg.RegistryClient.Resolve(ref)
	if resolveErr != nil {
		return nil, &ChartDownloadError{Chart: chartURL, Version: version, Err: resolveErr}
	}
	if err := descriptor.Digest.Validate(); err != nil {
		return nil, fmt.Errorf("invalid chart manifest digest: %w", err)
	}
	if pinned && descriptor.Digest.String() != c.chartRef.Digest {
		return nil, fmt.Errorf("pinned chart manifest digest mismatch: got %s, want %s", descriptor.Digest, c.chartRef.Digest)
	}
	resolvedRef := strings.TrimPrefix(c.chartRef.RepoURL, "oci://") + "@" + descriptor.Digest.String()
	archive, err := c.loadArchive(cfg.RegistryClient, resolvedRef, version, pinned)
	if err != nil {
		var download *ChartDownloadError
		if errors.As(err, &download) {
			// Preserve the caller's requested reference in diagnostics, even
			// though the archive was downloaded using its resolved digest.
			return nil, &ChartDownloadError{Chart: chartURL, Version: version, Err: download.Err}
		}
		return nil, err
	}
	chrt, err := validatedChartArchive(archive, version, pinned)
	if err != nil {
		return nil, err
	}

	logger.Info("Successfully loaded chart from OCI registry",
		"chartName", chrt.Name(),
		"chartVersion", chrt.Metadata.Version)

	return chrt, nil
}

// actionConfig returns a Helm action.Configuration scoped to the given namespace.
// It initialises a registry client so that OCI chart references can be resolved.
func actionConfig(namespace string) (*action.Configuration, error) {
	cfg := new(action.Configuration)
	// Use the in-cluster REST config.
	restConfig, err := rest.InClusterConfig()
	if err != nil {
		return nil, fmt.Errorf("get in-cluster config: %w", err)
	}

	logger := log.Log.WithName("helm")
	logFn := func(format string, v ...interface{}) {
		logger.V(1).Info(fmt.Sprintf(format, v...))
	}

	if err := cfg.Init(restClientGetter(restConfig, namespace), namespace, "secret", logFn); err != nil {
		return nil, fmt.Errorf("init helm action config: %w", err)
	}

	// Initialise the OCI registry client.
	// Prefer the docker credentials file so that ACR access granted via the
	// node's managed identity (written to /root/.docker/config.json by kubelet)
	// is picked up automatically.
	registryClient, err := newRegistryClient()
	if err != nil {
		return nil, fmt.Errorf("init registry client: %w", err)
	}
	cfg.RegistryClient = registryClient

	return cfg, nil
}

// newRegistryClient creates a Helm registry client that reads credentials from
// the docker config file.  It checks the standard locations in order:
//  1. $DOCKER_CONFIG/config.json
//  2. /root/.docker/config.json (AKS kubelet default)
//  3. Helm's own registry config (~/.config/helm/registry/config.json)
func newRegistryClient(extra ...registry.ClientOption) (*registry.Client, error) {
	credentialsFile := dockerConfigFile()

	opts := []registry.ClientOption{
		registry.ClientOptEnableCache(true),
	}
	if credentialsFile != "" {
		opts = append(opts, registry.ClientOptCredentialsFile(credentialsFile))
	}

	return registry.NewClient(append(opts, extra...)...)
}

// dockerConfigFile returns the path to a docker config.json that should be
// used for registry credentials, or empty string to rely on Helm's default.
func dockerConfigFile() string {
	// Honour the standard DOCKER_CONFIG env override.
	if dir := os.Getenv("DOCKER_CONFIG"); dir != "" {
		cfgPath := filepath.Join(dir, "config.json")
		if fi, err := os.Stat(cfgPath); err == nil && !fi.IsDir() {
			return cfgPath
		}
	}
	// AKS writes the ACR token here when the node's managed identity has
	// AcrPull permissions.
	const aksDockerConfig = "/root/.docker/config.json"
	if fi, err := os.Stat(aksDockerConfig); err == nil && !fi.IsDir() {
		return aksDockerConfig
	}
	// Fall through: registry.NewClient will use Helm's own credentials file.
	return ""
}

// ChartIdentity names a chart version, or the default one, by its repository
// and version.
func (c *Client) ChartIdentity(version string) string {
	if version == "" {
		version = c.chartRef.Version
	}
	if version == c.chartRef.Version && c.chartRef.Digest != "" {
		return c.chartRef.RepoURL + "@" + c.chartRef.Digest
	}
	return c.chartRef.RepoURL + ":" + version
}

// chartInspectionTimeout bounds reading a chart for InspectChart. Helm's
// registry client sets no timeout and pulls with a background context, so a
// registry that stalls after accepting a connection would otherwise hold the
// caller indefinitely.
var chartInspectionTimeout = 30 * time.Second

// InspectChart loads a chart version, or the default one, and returns the
// values it declares, without preparing a release. Loading needs only the
// registry, not the cluster. Every registry request ends when ctx is done or
// after chartInspectionTimeout, whichever comes first.
func (c *Client) InspectChart(ctx context.Context, version string) (*ChartValues, error) {
	ctx, cancel := context.WithTimeout(ctx, chartInspectionTimeout)
	defer cancel()
	registryClient, err := newRegistryClient(registry.ClientOptHTTPClient(&http.Client{
		Transport: contextTransport{ctx: ctx, base: &plainHTTPFallback{base: registry.NewTransport(false)}},
	}))
	if err != nil {
		return nil, fmt.Errorf("init registry client: %w", err)
	}
	chrt, err := c.loadChart(&action.Configuration{RegistryClient: registryClient}, "", version)
	if err != nil {
		if ctx.Err() != nil {
			return nil, fmt.Errorf("read chart %s: %w", c.ChartIdentity(version), ctx.Err())
		}
		return nil, err
	}
	return NewChartValues(chrt), nil
}

// Prepare loads the selected chart and builds its native Agent configuration.
func (c *Client) Prepare(namespace string, values map[string]any, chartVersion string) (*PreparedRelease, error) {
	return c.prepare(namespace, values, chartVersion, 0)
}

// PrepareHeld prepares the release that the restoration of a handoff applies
// once the held revision is no longer pending. The action preflight of a
// Custom release reads a pending held revision as the failed revision that its
// repair leaves.
func (c *Client) PrepareHeld(namespace string, values map[string]any, chartVersion string, heldRevision int) (*PreparedRelease, error) {
	if heldRevision < 1 {
		return nil, fmt.Errorf("a held preparation requires the held revision")
	}
	return c.prepare(namespace, values, chartVersion, heldRevision)
}

func (c *Client) prepare(namespace string, values map[string]any, chartVersion string, heldRevision int) (*PreparedRelease, error) {
	cfg, err := actionConfig(namespace)
	if err != nil {
		return nil, err
	}

	chrt, err := c.loadChart(cfg, namespace, chartVersion)
	if err != nil {
		return nil, err
	}
	prepared, err := prepareChart(chrt, values, false)
	if err != nil {
		return nil, configurationError(err)
	}
	prepared.namespace = namespace
	if prepared.custom {
		if heldRevision > 0 {
			cfg = heldRevisionView(cfg, heldRevision)
		}
		if err := prepared.prepareCustomAction(cfg, namespace, prepared.releaseName); err != nil {
			return nil, err
		}
		config, err := cfg.RESTClientGetter.ToRESTConfig()
		if err != nil {
			return nil, err
		}
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		if err := prepared.validateCustomAPI(ctx, config); err != nil {
			return nil, err
		}
	}
	return prepared, nil
}

// InstallOrUpgrade applies the already-prepared chart without waiting for Pod readiness.
func (c *Client) InstallOrUpgrade(namespace, releaseName string, prepared *PreparedRelease) (err error) {
	state, done, err := c.beginReleaseWrite(namespace, releaseName)
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, done()) }()
	return c.installOrUpgrade(namespace, releaseName, prepared, func(namespace string) (*action.Configuration, error) {
		cfg, err := actionConfig(namespace)
		if err != nil {
			return nil, err
		}
		trackReleaseWrites(cfg, state)
		return cfg, nil
	})
}

func (c *Client) installOrUpgrade(namespace, releaseName string, prepared *PreparedRelease,
	configure func(string) (*action.Configuration, error),
) error {
	if prepared == nil || prepared.chart == nil {
		return fmt.Errorf("release must be prepared before installation")
	}
	ctx := context.Background()
	if prepared.maintenance != nil {
		ctx = prepared.maintenance.ctx
		if err := prepared.maintenance.check(); err != nil {
			return err
		}
	}
	if (prepared.sandboxBundle != nil || prepared.Values[sandboxworkload.ValuesKey] != nil) && prepared.sandboxReconcile == nil {
		return sandboxworkload.ErrExecutionHeld
	}
	if prepared.sandboxReconcile != nil {
		if prepared.sandboxBundle == nil || namespace != prepared.sandboxBundle.Identity().Namespace.Name ||
			releaseName != prepared.sandboxBundle.Identity().ReleaseName {
			return fmt.Errorf("Sandbox namespace or release mismatch")
		}
		if err := prepared.CheckSandboxApply(context.Background()); err != nil {
			return err
		}
	} else if err := prepared.ValidateCustom(namespace, releaseName); err != nil {
		return err
	}
	if prepared.custom && !prepared.apiValidated {
		return fmt.Errorf("Custom application requires successful API preflight")
	}
	cfg, err := configure(namespace)
	if err != nil {
		return err
	}
	if prepared.custom && prepared.maintenance == nil {
		return prepared.installOrUpgradeCustom(cfg, namespace, releaseName)
	}
	if prepared.maintenance != nil {
		cfg, err = prepared.maintenance.prepare(cfg, prepared)
		if err != nil {
			return err
		}
	}
	if prepared.sandboxReconcile != nil {
		guarded := *cfg
		guarded.KubeClient = &reconciledGrantKube{Interface: cfg.KubeClient, prepared: prepared}
		cfg = &guarded
	}
	chrt, values := prepared.chart, prepared.Values

	exists, err := releaseExists(cfg, releaseName)
	if err != nil {
		return err
	}

	if exists {
		// An Agent's ordinary upgrade starts again from a revision whose
		// writer ended while it was pending, which it reads as failed. After
		// revisions that failed, it first settles their objects, and it marks
		// an abandoned revision failed only afterwards.
		ordinary := prepared.maintenance == nil && prepared.sandboxReconcile == nil
		var abandoned *release.Release
		if ordinary {
			abandoned = c.abandonedRevision(ctx, cfg, releaseName)
		}
		view := cfg
		if abandoned != nil {
			view = heldRevisionView(cfg, abandoned.Version)
		}
		var unsettled []*release.Release
		var decided *release.Release
		if ordinary && c.writer.valid() {
			if unsettled, decided, err = unsettledRevisions(view, releaseName); err != nil {
				return fmt.Errorf("helm upgrade %s: %w", releaseName, err)
			}
			// The decision and the write rest on one latest revision: an
			// abandoned one must still be the latest revision of the history
			// that the decision read. Another Operator Pod can have recovered
			// it, and written the next revision, between the two reads.
			if abandoned != nil && (decided == nil || decided.Version != abandoned.Version) {
				return fmt.Errorf("helm upgrade %s: the latest Helm revision changed while the Operator decided on its settlement", releaseName)
			}
		}
		// A write that stops before Helm could write its revision gives its
		// claim up, so that another Operator Pod need not wait for work that
		// ended. Once Helm may have written, the claim stays until this Pod ends.
		var claimed *release.Release
		claims := cfg
		giveUp := func(err error) error {
			if claimed == nil {
				return err
			}
			return errors.Join(err, c.releaseSettlement(ctx, claims, namespace, claimed))
		}
		if len(unsettled) > 0 {
			latest := abandoned
			if latest == nil {
				latest = unsettled[len(unsettled)-1]
			}
			if err := c.claimSettlement(ctx, cfg, namespace, latest); err != nil {
				return fmt.Errorf("helm upgrade %s: %w", releaseName, err)
			}
			claimed = latest
		}
		// The intent of the write is checked again once the decision is made,
		// and once the write holds the claim of its settlement: another
		// Operator Pod can have deployed a newer intent of the Agent before the
		// history that the decision read, and a maintenance request that came
		// before the claim has its handoff hold the claim instead. A write whose
		// intent changed gives the claim up and stops.
		if ordinary {
			if err := prepared.CheckSettlement(ctx); err != nil {
				return giveUp(fmt.Errorf("helm upgrade %s: %w", releaseName, err))
			}
		}
		previous, err := view.Releases.Deployed(releaseName)
		if err != nil {
			previous, err = view.Releases.Last(releaseName)
		}
		if err != nil {
			return giveUp(fmt.Errorf("read previous release for registry rollout classification"))
		}
		last, err := view.Releases.Last(releaseName)
		if err != nil {
			return giveUp(fmt.Errorf("read latest release for registry rollout classification"))
		}
		pullOnly := prepared.maintenance == nil && registryBindingOnly(previous, chrt, values)
		noHooks := hooklessUpgrade(previous, last, chrt, values, pullOnly)
		// The common Sandbox renderer must apply its already-authorized
		// manifest, not a late mutation of the sealed input values.
		if pullOnly && prepared.sandboxReconcile == nil {
			ensureObject(values, "runtime")["preserveRunningPod"] = true
		}
		if len(unsettled) > 0 {
			if err := settleRevisions(ctx, view, namespace, releaseName, unsettled, chrt, values); err != nil {
				return giveUp(fmt.Errorf("helm upgrade %s: %w", releaseName, err))
			}
		}
		if abandoned != nil {
			if err := markRevisionFailed(cfg, abandoned, "The writer of this revision ended; the CetiRun Operator marked it failed"); err != nil {
				return err
			}
		}
		var bound *revisionBoundDriver
		if decided != nil && decided.Info != nil {
			// The view reads an abandoned revision as failed, as it is now.
			cfg, bound = revisionBound(cfg, releaseName, decided)
		}
		upgrade := action.NewUpgrade(cfg)
		upgrade.Namespace = namespace
		upgrade.ReuseValues = false
		upgrade.Wait = false
		upgrade.MaxHistory = 10
		upgrade.DisableHooks = noHooks
		if prepared.maintenance != nil {
			upgrade.DisableHooks = true
			upgrade.MaxHistory = 0
		}
		if prepared.sandboxReconcile != nil {
			upgrade.DisableHooks = true
			upgrade.PostRenderer = reconciledSandboxRenderer{prepared}
		}
		if _, err := upgrade.RunWithContext(ctx, releaseName, chrt, values); err != nil {
			err = fmt.Errorf("helm upgrade %s: %w", releaseName, err)
			if bound != nil && !bound.attempted {
				return giveUp(err)
			}
			return err
		}
	} else {
		install := action.NewInstall(cfg)
		install.Namespace = namespace
		install.ReleaseName = releaseName
		install.CreateNamespace = false
		install.Wait = false
		if prepared.maintenance != nil {
			// Maintenance requires an existing revision; never turn a lost read
			// or release deletion into a fresh installation.
			return fmt.Errorf("Helm maintenance release disappeared before apply")
		}
		if prepared.sandboxReconcile != nil {
			install.DisableHooks = true
			install.PostRenderer = reconciledSandboxRenderer{prepared}
		}
		_, err := install.RunWithContext(ctx, chrt, values)
		if err != nil {
			// Another reconcile loop may have raced us to the install.
			// Treat "already exists" as success — the release is there.
			if prepared.sandboxReconcile == nil && strings.Contains(err.Error(), "already exists") {
				return nil
			}
			return fmt.Errorf("helm install %s: %w", releaseName, err)
		}
	}
	if prepared.maintenance != nil {
		return prepared.maintenance.verify(cfg)
	}
	return nil
}

func (c *Client) Refresh(prepared *PreparedRelease, values map[string]any) (*PreparedRelease, error) {
	return prepared.Rebuild(values)
}

// Uninstall removes a Helm release.
func (c *Client) Uninstall(namespace, releaseName string) error {
	_, done, err := c.beginReleaseWrite(namespace, releaseName)
	if err != nil {
		return err
	}
	defer done()
	cfg, err := actionConfig(namespace)
	if err != nil {
		return err
	}

	exists, err := c.ReleaseExists(namespace, releaseName)
	if err != nil {
		return err
	}
	if !exists {
		return nil
	}

	uninstall := action.NewUninstall(cfg)
	if _, err := uninstall.Run(releaseName); err != nil {
		return fmt.Errorf("helm uninstall %s: %w", releaseName, err)
	}
	return nil
}

// ReleaseExists reports whether a Helm release with releaseName exists in namespace.
// A failed release is considered to exist (it will be upgraded, not re-installed).
func (c *Client) ReleaseExists(namespace, releaseName string) (bool, error) {
	cfg, err := actionConfig(namespace)
	if err != nil {
		return false, err
	}
	return releaseExists(cfg, releaseName)
}

func releaseExists(cfg *action.Configuration, releaseName string) (bool, error) {
	histClient := action.NewHistory(cfg)
	histClient.Max = 1
	releases, err := histClient.Run(releaseName)
	if err != nil {
		if err == driver.ErrReleaseNotFound {
			return false, nil
		}
		return false, fmt.Errorf("helm history %s: %w", releaseName, err)
	}
	if len(releases) == 0 {
		return false, nil
	}
	status := releases[len(releases)-1].Info.Status
	// Treat uninstalled as not existing; everything else (deployed, failed, pending) as existing.
	return status != release.StatusUninstalled, nil
}
