// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxplatform

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	corev1 "k8s.io/api/core/v1"
	nodev1 "k8s.io/api/node/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	storagev1 "k8s.io/api/storage/v1"
	pathvalidation "k8s.io/apimachinery/pkg/api/validation/path"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation"
	"sigs.k8s.io/controller-runtime/pkg/client"
	strictjson "sigs.k8s.io/json"

	api "github.com/Azure/CetiRun/app/cetirun-operator/api/v1alpha1"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandbox"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxpolicy"
	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxworkload"
)

const (
	ConfigurationKey = "platform.json"
	// MaxConfigurationBytes bounds the UTF-8 JSON document before decoding.
	MaxConfigurationBytes = 512 * 1024

	maxSandboxPlatformObjects    = 128
	maxSandboxPlatformJSONTokens = 16 * 1024
	maxSandboxPlatformJSONDepth  = 12
)

// Configuration is the v1 or v2 document in ConfigMap data[platform.json].
// The four core maps are required and non-null; empty maps declare no support.
// Version v1 accepts only kata, gvisor and container entries under registrations
// and platforms. Version v2 additionally accepts optional named pools under
// pools, each binding a SandboxType, registration, platform, allowed HOME
// StorageClasses, and optional allowedTeams placement list.
// Unknown/duplicate fields, null values, excessive nesting and oversized input
// are rejected. At most 128 distinct API objects, including the ConfigMap, may
// participate in a snapshot.
type Configuration struct {
	Version        string                                     `json:"version"`
	Registrations  map[api.SandboxType]sandbox.Registration   `json:"registrations"`
	Platforms      map[api.SandboxType]sandboxpolicy.Platform `json:"platforms"`
	Pools          map[string]PoolConfiguration               `json:"pools,omitempty"`
	RuntimeClasses map[string]RuntimePrerequisite             `json:"runtimeClasses"`
	StorageClasses map[string]StoragePrerequisite             `json:"storageClasses"`
}

// KubernetesSource reads one explicitly selected ConfigMap.
// APIReader must be an authoritative reader, such as manager.GetAPIReader.
// Namespace and Name must come from trusted process configuration; namespace
// write protection is a deployment prerequisite, not inferred from object labels.
// This source never discovers or qualifies runtimes, topology, identities or
// enforcement. Those declarations remain the platform owner's responsibility.
// It verifies pinned RuntimeClasses and StorageClasses; consumers verify only
// their requested ClusterRole approvals. It performs no writes and supplies
// neither enforcement evidence nor start permits.
type KubernetesSource struct {
	APIReader client.Reader
	Namespace string
	Name      string
	Now       func() time.Time
}

var (
	_ Source       = (*KubernetesSource)(nil)
	_ TargetSource = (*KubernetesSource)(nil)
)

// SandboxTarget reads platform.json and verifies only the selected registration's
// RuntimeClass pin (when registered) and the Sandbox's HOME StorageClass pin
// (when allowed and approved), without requiring unrelated live RuntimeClass or
// StorageClass pins. Consumers and execution paths must still use Snapshot.
func (s *KubernetesSource) SandboxTarget(ctx context.Context, spec api.SandboxSpec) (SandboxTarget, error) {
	empty := SandboxTarget{}
	if s == nil || s.APIReader == nil || len(validation.IsDNS1123Label(s.Namespace)) != 0 ||
		len(validation.IsDNS1123Subdomain(s.Name)) != 0 {
		return empty, sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "an authoritative reader and explicit valid configuration namespace/name are required")
	}
	observedAt := configurationNow(s.Now)
	if observedAt.IsZero() {
		return empty, sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "configuration observation time is required")
	}
	cm, err := s.readConfiguration(ctx)
	if err != nil {
		return empty, err
	}
	document, err := decodeSandboxPlatformConfiguration(cm.Data[ConfigurationKey])
	if err != nil {
		return empty, err
	}
	sources := map[string]sandboxworkload.SourceReference{}
	if err := addSandboxPlatformSource(sources, sandboxSource(cm, "v1", "ConfigMap")); err != nil {
		return empty, err
	}
	registry := document.Registry()
	scName := spec.Storage.Home.StorageClassName
	scPin, homeApproved := document.StorageClasses[scName]
	if len(sandbox.ValidateSandboxTarget(spec, registry)) == 0 && homeApproved {
		lookup := registry.Lookup(spec.Type, spec.Pool)
		if lookup.Found && !lookup.TypeMismatch {
			rcName := lookup.Registration.Capabilities.RuntimeClassName
			rcPin := document.RuntimeClasses[rcName]
			rc := &nodev1.RuntimeClass{}
			if err := readSandboxPlatformObject(ctx, s.APIReader, client.ObjectKey{Name: rcName}, rc); err != nil {
				return empty, err
			}
			if rc.UID != rcPin.UID || rc.Handler != rcPin.Handler {
				return empty, sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "RuntimeClass no longer matches its configured UID/handler")
			}
			if err := addSandboxPlatformSource(sources, sandboxSource(rc, nodev1.SchemeGroupVersion.String(), "RuntimeClass")); err != nil {
				return empty, err
			}
		}
		sc := &storagev1.StorageClass{}
		if err := readSandboxPlatformObject(ctx, s.APIReader, client.ObjectKey{Name: scName}, sc); err != nil {
			return empty, err
		}
		if sc.UID != scPin.UID || sc.Provisioner != scPin.Provisioner {
			return empty, sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "StorageClass no longer matches its configured UID/provisioner")
		}
		if err := addSandboxPlatformSource(sources, sandboxSource(sc, storagev1.SchemeGroupVersion.String(), "StorageClass")); err != nil {
			return empty, err
		}
	}
	references := make([]sandboxworkload.SourceReference, 0, len(sources))
	for _, key := range slices.Sorted(maps.Keys(sources)) {
		source := sources[key]
		references = append(references, source)
		if source.Kind == "ConfigMap" {
			continue
		}
		object := &metav1.PartialObjectMetadata{TypeMeta: metav1.TypeMeta{APIVersion: source.APIVersion, Kind: source.Kind}}
		if err := readSandboxPlatformObject(ctx, s.APIReader, client.ObjectKey{Namespace: source.Namespace, Name: source.Name}, object); err != nil {
			return empty, err
		}
		if sandboxSource(object, source.APIVersion, source.Kind) != source {
			return empty, sandboxpolicy.ControlFailure(ErrSourceChanged, "platform dependency changed during capture")
		}
	}
	current, err := s.readConfiguration(ctx)
	if err != nil {
		return empty, err
	}
	if current.UID != cm.UID || current.ResourceVersion != cm.ResourceVersion ||
		current.Data[ConfigurationKey] != cm.Data[ConfigurationKey] {
		return empty, sandboxpolicy.ControlFailure(ErrSourceChanged, "platform configuration changed during capture")
	}
	return SandboxTarget{
		ObservedAt:   observedAt,
		Registry:     registry,
		HomeApproved: homeApproved,
		Sources:      references,
	}, nil
}

func (s *KubernetesSource) Snapshot(ctx context.Context) (Snapshot, error) {
	empty := Snapshot{}
	if s == nil || s.APIReader == nil || len(validation.IsDNS1123Label(s.Namespace)) != 0 ||
		len(validation.IsDNS1123Subdomain(s.Name)) != 0 {
		return empty, sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "an authoritative reader and explicit valid configuration namespace/name are required")
	}
	observedAt := configurationNow(s.Now)
	if observedAt.IsZero() {
		return empty, sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "configuration observation time is required")
	}
	cm, err := s.readConfiguration(ctx)
	if err != nil {
		return empty, err
	}
	document, err := decodeSandboxPlatformConfiguration(cm.Data[ConfigurationKey])
	if err != nil {
		return empty, err
	}
	sources := map[string]sandboxworkload.SourceReference{}
	if err := addSandboxPlatformSource(sources, sandboxSource(cm, "v1", "ConfigMap")); err != nil {
		return empty, err
	}
	for _, name := range slices.Sorted(maps.Keys(document.RuntimeClasses)) {
		pin := document.RuntimeClasses[name]
		object := &nodev1.RuntimeClass{}
		if err := readSandboxPlatformObject(ctx, s.APIReader, client.ObjectKey{Name: name}, object); err != nil {
			return empty, err
		}
		if object.UID != pin.UID || object.Handler != pin.Handler {
			return empty, sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "RuntimeClass no longer matches its configured UID/handler")
		}
		if err := addSandboxPlatformSource(sources, sandboxSource(object, nodev1.SchemeGroupVersion.String(), "RuntimeClass")); err != nil {
			return empty, err
		}
	}
	for _, name := range slices.Sorted(maps.Keys(document.StorageClasses)) {
		pin := document.StorageClasses[name]
		object := &storagev1.StorageClass{}
		if err := readSandboxPlatformObject(ctx, s.APIReader, client.ObjectKey{Name: name}, object); err != nil {
			return empty, err
		}
		if object.UID != pin.UID || object.Provisioner != pin.Provisioner {
			return empty, sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "StorageClass no longer matches its configured UID/provisioner")
		}
		if err := addSandboxPlatformSource(sources, sandboxSource(object, storagev1.SchemeGroupVersion.String(), "StorageClass")); err != nil {
			return empty, err
		}
	}
	// A second collect detects changes across the initial read interval. This is
	// optimistic snapshot validation, not a lock or evidence for future execution.
	references := make([]sandboxworkload.SourceReference, 0, len(sources))
	for _, key := range slices.Sorted(maps.Keys(sources)) {
		source := sources[key]
		references = append(references, source)
		if source.Kind == "ConfigMap" {
			continue
		}
		object := &metav1.PartialObjectMetadata{TypeMeta: metav1.TypeMeta{APIVersion: source.APIVersion, Kind: source.Kind}}
		if err := readSandboxPlatformObject(ctx, s.APIReader, client.ObjectKey{Namespace: source.Namespace, Name: source.Name}, object); err != nil {
			return empty, err
		}
		if sandboxSource(object, source.APIVersion, source.Kind) != source {
			return empty, sandboxpolicy.ControlFailure(ErrSourceChanged, "platform dependency changed during capture")
		}
	}
	current, err := s.readConfiguration(ctx)
	if err != nil {
		return empty, err
	}
	if current.UID != cm.UID || current.ResourceVersion != cm.ResourceVersion ||
		current.Data[ConfigurationKey] != cm.Data[ConfigurationKey] {
		return empty, sandboxpolicy.ControlFailure(ErrSourceChanged, "platform configuration changed during capture")
	}
	encoded, err := json.Marshal(struct {
		Version       string
		Configuration Configuration
		Sources       []sandboxworkload.SourceReference
	}{"sandbox-platform-snapshot-v1", document, references})
	if err != nil {
		return empty, fmt.Errorf("encode Sandbox platform snapshot revision: %w", err)
	}
	digest := sha256.Sum256(encoded)
	revision := hex.EncodeToString(digest[:])
	for kind, registration := range document.Registrations {
		registration.Capabilities.Revision = revision
		document.Registrations[kind] = registration
	}
	for name, pool := range document.Pools {
		pool.Registration.Capabilities.Revision = revision
		document.Pools[name] = pool
	}
	return Snapshot{
		ObservedAt: observedAt, Registrations: document.Registrations, Platforms: document.Platforms,
		Pools: document.Pools, RuntimeClasses: document.RuntimeClasses, StorageClasses: document.StorageClasses,
	}, nil
}

func (s *KubernetesSource) readConfiguration(ctx context.Context) (*corev1.ConfigMap, error) {
	cm := &corev1.ConfigMap{}
	if err := readSandboxPlatformObject(ctx, s.APIReader, client.ObjectKey{Namespace: s.Namespace, Name: s.Name}, cm); err != nil {
		return nil, err
	}
	for _, owner := range cm.OwnerReferences {
		if owner.Kind == "Agent" {
			return nil, sandboxpolicy.ControlFailure(sandboxpolicy.ErrOwnership, "Agent-owned platform configuration is not trusted")
		}
	}
	for _, key := range []string{
		sandboxworkload.AgentNameAnnotation, sandboxworkload.AgentUIDAnnotation,
		sandboxpolicy.AgentUIDLabel, sandboxpolicy.BindingAnnotation, sandboxworkload.KindAnnotation,
	} {
		_, label := cm.Labels[key]
		_, annotation := cm.Annotations[key]
		if label || annotation {
			return nil, sandboxpolicy.ControlFailure(sandboxpolicy.ErrOwnership, "Agent-derived platform configuration is not trusted")
		}
	}
	_, present := cm.Data[ConfigurationKey]
	_, binary := cm.BinaryData[ConfigurationKey]
	if !present || binary {
		return nil, sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "platform.json must be supplied as ConfigMap text data")
	}
	return cm, nil
}

func readSandboxPlatformObject(ctx context.Context, reader client.Reader, key client.ObjectKey, object client.Object) error {
	if err := reader.Get(ctx, key, object); err != nil {
		// API errors can name the configured objects. The AgentPolicy, Sandbox
		// and Team status show only the fixed reason; the error keeps its text
		// and class for the log.
		return sandboxpolicy.WithPublicDetail(fmt.Errorf("read Sandbox platform configuration dependency: %w", err),
			"a platform dependency could not be read")
	}
	if client.ObjectKeyFromObject(object) != key || object.GetUID() == "" || object.GetResourceVersion() == "" ||
		!object.GetDeletionTimestamp().IsZero() {
		return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "platform configuration requires persisted, non-terminating objects at the configured names")
	}
	return nil
}

func decodeSandboxPlatformConfiguration(raw string) (Configuration, error) {
	var document Configuration
	if len(raw) == 0 || len(raw) > MaxConfigurationBytes || !utf8.ValidString(raw) {
		return document, sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "platform.json must be nonempty UTF-8 JSON of at most 512 KiB")
	}
	decoder := json.NewDecoder(strings.NewReader(raw))
	depth, tokens := 0, 0
	for {
		token, err := decoder.Token()
		if err == io.EOF {
			break
		}
		if err != nil || token == nil {
			return document, sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "malformed or null platform JSON")
		}
		tokens++
		if delimiter, ok := token.(json.Delim); ok {
			switch delimiter {
			case '{', '[':
				depth++
			case '}', ']':
				depth--
			}
		}
		if depth > maxSandboxPlatformJSONDepth || tokens > maxSandboxPlatformJSONTokens {
			return document, sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "platform JSON nesting or token budget exceeded")
		}
	}
	// Decoder diagnostics can contain configuration payloads; do not return them.
	problems, err := strictjson.UnmarshalStrict([]byte(raw), &document, strictjson.DisallowDuplicateFields, strictjson.DisallowUnknownFields)
	if err != nil || len(problems) != 0 {
		return document, sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "malformed, unknown or duplicate platform JSON fields")
	}
	if err := validateSandboxPlatformConfiguration(document); err != nil {
		return document, err
	}
	return document, nil
}

func validateSandboxPlatformConfiguration(document Configuration) error {
	if (document.Version != "v1" && document.Version != "v2") || document.Registrations == nil || document.Platforms == nil ||
		document.RuntimeClasses == nil || document.StorageClasses == nil {
		return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "platform version v1 or v2 and all four inventory maps are required")
	}
	if document.Version == "v1" && document.Pools != nil {
		return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "named pools require platform version v2")
	}
	for name, pin := range document.RuntimeClasses {
		if len(validation.IsDNS1123Subdomain(name)) != 0 || !sandboxPlatformUID(pin.UID) ||
			len(validation.IsDNS1123Label(pin.Handler)) != 0 {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "RuntimeClass pins require a valid name, UID and handler")
		}
	}
	for name, pin := range document.StorageClasses {
		if len(validation.IsDNS1123Subdomain(name)) != 0 || !sandboxPlatformUID(pin.UID) || !sandboxPlatformValue(pin.Provisioner) {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "StorageClass pins require a valid name, UID and provisioner")
		}
	}
	roleNames := map[string]struct{}{}
	// A fixed order reports the same failure on every attempt.
	for _, kind := range slices.Sorted(maps.Keys(document.Registrations)) {
		registration := document.Registrations[kind]
		if document.Version == "v1" && registration.AllowedHomeStorageClasses != nil {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "default registration allowedHomeStorageClasses requires platform version v2")
		}
		if err := validateSandboxPlatformRegistration(kind, registration, document.RuntimeClasses); err != nil {
			return err
		}
		if registration.AllowedHomeStorageClasses != nil {
			if err := validateAllowedHomeStorageClasses(registration.AllowedHomeStorageClasses, document.StorageClasses, "registration"); err != nil {
				return err
			}
		}
		platform, exists := document.Platforms[kind]
		if !exists {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "registration requires a matching platform declaration")
		}
		if err := validateSandboxPlatformRuntime(platform, registration.Capabilities, roleNames); err != nil {
			return err
		}
	}
	for kind := range document.Platforms {
		if _, exists := document.Registrations[kind]; !exists {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "platform has no matching Sandbox registration")
		}
	}
	for _, poolName := range slices.Sorted(maps.Keys(document.Pools)) {
		if len(validation.IsDNS1123Label(poolName)) != 0 {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "pool names must be valid DNS labels")
		}
		pool := document.Pools[poolName]
		if pool.Registration.AllowedHomeStorageClasses != nil {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "pool registrations must use pool allowedHomeStorageClasses")
		}
		if err := validateSandboxPlatformRegistration(pool.Type, pool.Registration, document.RuntimeClasses); err != nil {
			return err
		}
		if err := validateSandboxPlatformRuntime(pool.Platform, pool.Registration.Capabilities, roleNames); err != nil {
			return err
		}
		if err := validateAllowedHomeStorageClasses(pool.AllowedHomeStorageClasses, document.StorageClasses, "pool"); err != nil {
			return err
		}
		seenTeams := make(map[string]struct{}, len(pool.AllowedTeams))
		for _, teamName := range pool.AllowedTeams {
			if len(validation.IsDNS1123Subdomain(teamName)) != 0 {
				return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "pool allowedTeams entries must be valid Team names")
			}
			if _, duplicate := seenTeams[teamName]; duplicate {
				return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "pool allowedTeams entries must not repeat")
			}
			seenTeams[teamName] = struct{}{}
		}
	}
	if len(document.RuntimeClasses)+len(document.StorageClasses)+len(roleNames)+1 > maxSandboxPlatformObjects {
		return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "platform object inventory exceeds 128 objects")
	}
	return nil
}

func validateAllowedHomeStorageClasses(classes []string, approved map[string]StoragePrerequisite, target string) error {
	if len(classes) == 0 {
		if target == "pool" {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "named pools require at least one approved HOME StorageClass")
		}
		return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "registration allowedHomeStorageClasses requires at least one approved HOME StorageClass")
	}
	seenStorage := make(map[string]struct{}, len(classes))
	for _, storageClass := range classes {
		if len(validation.IsDNS1123Subdomain(storageClass)) != 0 {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, target+" HOME StorageClass names must be valid DNS subdomains")
		}
		if _, duplicate := seenStorage[storageClass]; duplicate {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, target+" HOME StorageClass names must not repeat")
		}
		if _, ok := approved[storageClass]; !ok {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, target+" HOME StorageClasses must be pinned in storageClasses")
		}
		seenStorage[storageClass] = struct{}{}
	}
	return nil
}

func validateSandboxPlatformRegistration(kind api.SandboxType, registration sandbox.Registration, runtimeClasses map[string]RuntimePrerequisite) error {
	if kind != api.SandboxKata && kind != api.SandboxGVisor && kind != api.SandboxContainer {
		return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnsupportedControl, "unsupported Sandbox registration key")
	}
	capabilities := registration.Capabilities
	if len(sandbox.CheckRuntimeCapabilities(kind, capabilities)) != 0 {
		return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnsupportedControl, "unsupported Sandbox capability profile")
	}
	_, runtimeExists := runtimeClasses[capabilities.RuntimeClassName]
	if !runtimeExists || !sandboxPlatformValue(capabilities.Revision) ||
		(capabilities.RequirePerContainerResourceLimits && !capabilities.PerContainerResourceLimits) {
		return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "registration requires a revision, pinned RuntimeClass and consistent resource controls")
	}
	for _, mode := range capabilities.HomeAccessModes {
		if mode != corev1.ReadWriteOnce && mode != corev1.ReadWriteOncePod {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnsupportedControl, "unsupported registered HOME access mode")
		}
	}
	return nil
}

func validateSandboxPlatformRuntime(platform sandboxpolicy.Platform, capabilities sandbox.Capabilities, roleNames map[string]struct{}) error {
	if err := sandboxpolicy.ValidatePlatform(platform, capabilities); err != nil {
		// Validators can quote topology values. Preserve the error category
		// and only the fixed explanation that the policy compiler wrote in
		// code, not payload-bearing diagnostics that callers might log.
		cause := sandboxpolicy.ErrUnavailable
		for _, candidate := range []error{sandboxpolicy.ErrUnsupportedControl, sandboxpolicy.ErrConflict, sandboxpolicy.ErrUnapprovedGrant} {
			if errors.Is(err, candidate) {
				cause = candidate
				break
			}
		}
		detail := "invalid Sandbox platform declaration"
		if reason := sandboxpolicy.PublicDetail(err, cause); reason != "" {
			detail += ": " + reason
		}
		return sandboxpolicy.ControlFailure(cause, detail)
	}
	if err := validateSandboxPlatformIdentities(platform, capabilities); err != nil {
		return err
	}
	return validateSandboxPlatformGrants(platform.Grants, roleNames)
}

func validateSandboxPlatformIdentities(platform sandboxpolicy.Platform, capabilities sandbox.Capabilities) error {
	if err := sandboxpolicy.ValidateIdentityApprovals(platform.Identities); err != nil {
		return err
	}
	if len(platform.Grants) != 0 && !capabilities.KubernetesAccess {
		return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnapprovedGrant, "grants require declared Kubernetes access support")
	}
	for _, identity := range platform.Identities {
		if identity.Kubernetes && !capabilities.KubernetesAccess {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnapprovedGrant, "identity approval requires declared Kubernetes access support")
		}
		if identity.Entra != nil && !capabilities.EntraID {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnapprovedGrant, "Entra identity approval requires declared support")
		}
	}
	if platform.TokenExpirationSeconds != 0 && (platform.TokenExpirationSeconds < 600 || platform.TokenExpirationSeconds > 3600) {
		return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnapprovedGrant, "token lifetime must be between 600 and 3600 seconds")
	}
	if platform.KubernetesAudience != "" || len(platform.Grants) != 0 || len(platform.Identities) != 0 {
		if !sandboxPlatformValue(platform.KubernetesAudience) || platform.KubernetesAudience == sandboxpolicy.EntraAudience {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnapprovedGrant, "a distinct approved Kubernetes API audience is required")
		}
	}
	return nil
}

func validateSandboxPlatformGrants(grants []sandboxpolicy.ApprovedGrant, roleNames map[string]struct{}) error {
	for _, grant := range grants {
		if !sandboxPlatformUID(grant.PolicyUID) || !sandboxPlatformUID(grant.RoleUID) ||
			!sandboxPlatformValue(grant.RoleResourceVersion) || !sandboxPlatformValue(grant.Revision) || len(grant.Rules) == 0 ||
			grant.RoleRef.APIGroup != rbacv1.GroupName || grant.RoleRef.Kind != "ClusterRole" ||
			grant.RoleRef.Name == "" || len(pathvalidation.IsValidPathSegmentName(grant.RoleRef.Name)) != 0 ||
			(grant.Namespace != "" && len(validation.IsDNS1123Label(grant.Namespace)) != 0) {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnapprovedGrant, "grants require complete policy, ClusterRole UID/version/rules and scope pins")
		}
		roleNames[grant.RoleRef.Name] = struct{}{}
	}
	return nil
}

func addSandboxPlatformSource(sources map[string]sandboxworkload.SourceReference, source sandboxworkload.SourceReference) error {
	key := sandboxSourceKey(source)
	if !source.ValidIdentity() {
		return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "platform dependency identity is incomplete")
	}
	if previous, exists := sources[key]; exists {
		if previous != source {
			return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "platform dependency pins disagree")
		}
		return nil
	}
	if len(sources) == maxSandboxPlatformObjects {
		return sandboxpolicy.ControlFailure(sandboxpolicy.ErrUnavailable, "platform object inventory exceeds 128 objects")
	}
	sources[key] = source
	return nil
}

func sandboxPlatformUID(uid types.UID) bool {
	return uid != "" && len(validation.IsValidLabelValue(string(uid))) == 0
}

func sandboxPlatformValue(value string) bool {
	return value != "" && strings.TrimSpace(value) == value
}

func sandboxSource(object client.Object, version, kind string) sandboxworkload.SourceReference {
	return sandboxworkload.SourceReference{
		APIVersion: version, Kind: kind, Namespace: object.GetNamespace(), Name: object.GetName(),
		UID: object.GetUID(), ResourceVersion: object.GetResourceVersion(),
	}
}

func sandboxSourceKey(source sandboxworkload.SourceReference) string {
	return source.APIVersion + "/" + source.Kind + "/" + source.Namespace + "/" + source.Name
}

func configurationNow(clock func() time.Time) time.Time {
	if clock != nil {
		return clock()
	}
	return time.Now()
}
