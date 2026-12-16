// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package sandboxcatalog

import (
	"context"
	"encoding/json"
	"testing"

	corev1 "k8s.io/api/core/v1"
	storagev1 "k8s.io/api/storage/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	"github.com/Azure/CetiRun/app/cetirun-operator/internal/sandboxplatform"
)

func TestReaderStorageOptions(t *testing.T) {
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := storagev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	configuration := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{
		Namespace: "platform-system", Name: "sandbox-platform", UID: "configuration-uid", ResourceVersion: "1",
	}, Data: map[string]string{sandboxplatform.ConfigurationKey: `{"version":"v1","registrations":{},"platforms":{},"runtimeClasses":{},"storageClasses":{"example-csi":{"UID":"storage-uid","Provisioner":"csi.example.com"}}}`}}
	storageClass := &storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "example-csi", UID: "storage-uid", ResourceVersion: "1"}, Provisioner: "csi.example.com", AllowVolumeExpansion: ptr.To(true)}
	reader := Reader{APIReader: fake.NewClientBuilder().WithScheme(scheme).WithObjects(configuration, storageClass).Build(), Namespace: "platform-system", Name: "sandbox-platform"}
	options, err := reader.StorageOptions(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if len(options.StorageClasses) != 1 || options.StorageClasses[0].Name != "example-csi" || !options.StorageClasses[0].AllowVolumeExpansion {
		t.Fatalf("catalog options = %+v", options)
	}
	encoded, err := json.Marshal(options)
	if err != nil {
		t.Fatal(err)
	}
	if string(encoded) != `{"storageClasses":[{"name":"example-csi","provisioner":"csi.example.com","allowVolumeExpansion":true}],"homeAccessModes":{}}` {
		t.Fatalf("catalog JSON = %s", encoded)
	}
}

func TestReaderStorageOptionsNamedPools(t *testing.T) {
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := storagev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	raw := `{"version":"v2","registrations":{},"platforms":{},"pools":{"flex-a":{"type":"container","registration":{"Capabilities":{"profile":"native-single-start","runtimeClassName":"flex-a","revision":"rev","hostResourceLimits":true,"perContainerResourceLimits":true,"requirePerContainerResourceLimits":true,"readOnlyRootFilesystem":true,"homeAccessModes":["ReadWriteOncePod"],"ipFamilies":["IPv4"],"protocols":["TCP","UDP"],"guestExternalNetwork":true,"denyPrecedence":true,"nodeTraffic":true,"dnsIPRestrictions":true,"authenticatedIngress":true,"disabledIngress":true,"skillsStorage":false},"Available":true},"platform":{"adapter":{"name":"cilium","revision":"1.20.5","available":true},"topology":{"revision":"t","managedPeersComplete":true,"podCIDRs":["10.83.0.0/16"],"serviceCIDRs":["10.84.0.0/16"],"nodeCIDRs":["10.81.0.0/16"],"managementCIDRs":["10.90.0.0/24"],"metadataCIDRs":["169.254.169.254/32"],"dnsResolverIPs":["10.84.0.10"],"dns":[{"name":"dns","namespace":"kube-system","uid":"d","ips":["10.84.0.10"]}],"gateway":[{"peer":{"name":"gw","namespace":"ns","uid":"g","ips":["10.84.1.10"]},"ports":[{"port":4000,"protocol":"TCP"}]}],"ingress":[{"peer":{"name":"ing","namespace":"ns","uid":"i","ips":["10.84.1.20"]},"ports":[{"port":8080,"protocol":"TCP"}]}]}},"allowedHomeStorageClasses":["nfs-a"],"allowedTeams":["team-a"]}},"runtimeClasses":{"flex-a":{"UID":"rc-uid","Handler":"runc"}},"storageClasses":{"nfs-a":{"UID":"sc-uid","Provisioner":"nfs.csi.k8s.io"}}}`
	configuration := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{
		Namespace: "platform-system", Name: "sandbox-platform", UID: "configuration-uid", ResourceVersion: "1",
	}, Data: map[string]string{sandboxplatform.ConfigurationKey: raw}}
	storageClass := &storagev1.StorageClass{ObjectMeta: metav1.ObjectMeta{Name: "nfs-a", UID: "sc-uid", ResourceVersion: "1"}, Provisioner: "nfs.csi.k8s.io"}
	reader := Reader{APIReader: fake.NewClientBuilder().WithScheme(scheme).WithObjects(configuration, storageClass).Build(), Namespace: "platform-system", Name: "sandbox-platform"}
	options, err := reader.StorageOptions(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if len(options.Pools) != 1 || options.Pools[0].Name != "flex-a" || options.Pools[0].SkillsStorage ||
		len(options.Pools[0].AllowedHomeStorageClasses) != 1 || options.Pools[0].AllowedHomeStorageClasses[0] != "nfs-a" {
		t.Fatalf("unexpected pool catalog options: %+v", options.Pools)
	}
	if len(options.AllowedHomeStorageClasses) != 0 {
		t.Fatalf("unexpected default allowlist when omitted: %+v", options.AllowedHomeStorageClasses)
	}

	// Verify default registration allowedHomeStorageClasses projects into JSON (including empty fail-closed slice).
	kataRaw := `{"version":"v2","registrations":{"kata":{"Capabilities":{"runtimeClassName":"kata-vm","revision":"rev","hostResourceLimits":true,"readOnlyRootFilesystem":true,"homeAccessModes":["ReadWriteOncePod"],"ipFamilies":["IPv4"],"protocols":["TCP","UDP"],"guestExternalNetwork":true,"denyPrecedence":true,"nodeTraffic":true,"dnsIPRestrictions":true,"authenticatedIngress":true,"disabledIngress":true,"enforcementObservation":true,"restrictiveFailure":true},"Available":true,"allowedHomeStorageClasses":["missing-disk"]}},"platforms":{"kata":{"adapter":{"name":"azure-cni-overlay-cilium","revision":"v1","qualified":true,"available":true},"topology":{"revision":"t","managedPeersComplete":true,"podCIDRs":["10.244.0.0/16"],"serviceCIDRs":["10.96.0.0/16"],"nodeCIDRs":["10.240.0.0/16"],"managementCIDRs":["10.1.0.0/24"],"metadataCIDRs":["169.254.169.254/32"],"dnsResolverIPs":["10.96.0.10"],"dns":[{"name":"dns","namespace":"kube-system","uid":"d","ips":["10.96.0.10"]}],"gateway":[{"peer":{"name":"gw","namespace":"ns","uid":"g","ips":["10.96.1.10"]},"ports":[{"port":4000,"protocol":"TCP"}]}],"ingress":[{"peer":{"name":"ing","namespace":"ns","uid":"i","ips":["10.96.1.20"]},"ports":[{"port":8080,"protocol":"TCP"}]}]}}},"runtimeClasses":{"kata-vm":{"UID":"rc-kata","Handler":"kata"}},"storageClasses":{"missing-disk":{"UID":"sc-miss","Provisioner":"disk.csi.azure.com"},"nfs-a":{"UID":"sc-uid","Provisioner":"nfs.csi.k8s.io"}}}`
	kataCM := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{
		Namespace: "platform-system", Name: "sandbox-platform", UID: "configuration-uid-2", ResourceVersion: "1",
	}, Data: map[string]string{sandboxplatform.ConfigurationKey: kataRaw}}
	kataReader := Reader{APIReader: fake.NewClientBuilder().WithScheme(scheme).WithObjects(kataCM, storageClass).Build(), Namespace: "platform-system", Name: "sandbox-platform"}
	kataOpts, err := kataReader.StorageOptions(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	encoded, err := json.Marshal(kataOpts)
	if err != nil {
		t.Fatal(err)
	}
	if string(encoded) != `{"storageClasses":[{"name":"nfs-a","provisioner":"nfs.csi.k8s.io","allowVolumeExpansion":false}],"homeAccessModes":{"kata":["ReadWriteOncePod"]},"allowedHomeStorageClasses":{"kata":[]}}` {
		t.Fatalf("kata fail-closed catalog JSON = %s", encoded)
	}
}
