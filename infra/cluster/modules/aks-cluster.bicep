// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

// --- Cluster parameters ---

param clusterName string
param location string
param kubernetesVersion string
param dnsPrefix string

@allowed(['Free', 'Standard', 'Premium'])
param skuTier string

param tags object
param resourceGroupName string
param nodeResourceGroup string = '${resourceGroupName}-nodes'

// --- System node pool parameters ---

@allowed([
  'Standard_D4s_v5'
  'Standard_D4as_v5'
  'Standard_D4ds_v6'
  'Standard_D8s_v5'
  'Standard_D8as_v5'
  'Standard_D8ds_v6'
  'Standard_D8s_v6'
])
@description('VM size for system node pool')
param systemNodePoolVmSize string = aksFlex ? 'Standard_D8s_v6' : 'Standard_D4as_v5'

param systemNodePoolMinCount int
param systemNodePoolMaxCount int
param systemNodePoolOsDiskSizeGB int

@allowed(['Managed', 'Ephemeral'])
param systemNodePoolOsDiskType string

param systemNodePoolOsSku string
param systemNodePoolAvailabilityZones array

// --- Agent node pool parameters ---

@allowed([
  'Standard_D4s_v5'
  'Standard_D4as_v5'
  'Standard_D4ds_v6'
  'Standard_D8s_v5'
  'Standard_D8as_v5'
  'Standard_D8ds_v6'
  'Standard_D16s_v5'
  'Standard_D16as_v5'
  'Standard_D16s_v6'
])
@description('VM size for agent node pool')
param agentNodePoolVmSize string = 'Standard_D8as_v5'

param agentNodePoolMinCount int
param agentNodePoolMaxCount int
param agentNodePoolOsDiskSizeGB int
param agentNodePoolAvailabilityZones array

// --- Agent2 node pool parameters ---

@allowed([
  'Standard_D4s_v5'
  'Standard_D4as_v5'
  'Standard_D4ds_v6'
  'Standard_D8s_v5'
  'Standard_D8as_v5'
  'Standard_D8ds_v6'
  'Standard_D32s_v5'
  'Standard_D32as_v5'
  'Standard_D32s_v6'
])
@description('VM size for agent2 node pool')
param agent2NodePoolVmSize string = 'Standard_D32s_v6'

param agent2NodePoolMinCount int = 0
param agent2NodePoolMaxCount int = agent2NodePoolMinCount > 0 ? 10 : 0
param agent2NodePoolOsDiskSizeGB int = 128
param agent2NodePoolAvailabilityZones array = ['1', '2', '3']

// --- Networking parameters ---

@description('Create a new AKS Flex cluster with public gateways. Install Unbounded-Net and Cilium before enabling Istio.')
param aksFlex bool = false

param podCidr string
param serviceCidr string
param dnsServiceIP string

// --- Istio parameters ---

param istioIngressGatewayEnabled bool

@allowed(['External', 'Internal'])
param istioIngressGatewayType string

@description('Optional managed Istio revision. Leave empty to let AKS select its default revision.')
param istioRevision string = ''

var systemPool = {
  name: 'system'
  mode: 'System'
  // Network policies authorize CoreDNS Pods, not a node-local DNS proxy.
  localDNSProfile: { mode: 'Disabled' }
  vmSize: systemNodePoolVmSize
  enableAutoScaling: true
  minCount: systemNodePoolMinCount
  maxCount: systemNodePoolMaxCount
  count: systemNodePoolMinCount
  osDiskSizeGB: systemNodePoolOsDiskSizeGB
  osDiskType: systemNodePoolOsDiskType
  osType: 'Linux'
  osSKU: systemNodePoolOsSku
  type: 'VirtualMachineScaleSets'
  availabilityZones: systemNodePoolAvailabilityZones
  // Unbounded-Net taints gateways, so its controllers need untainted system nodes.
  nodeTaints: aksFlex ? [] : ['CriticalAddonsOnly=true:NoSchedule']
  nodeLabels: {
    'cetirun.microsoft.com/pool': 'system'
  }
  maxPods: 110
  upgradeSettings: {
    maxSurge: '33%'
  }
}

var kataPoolDefaults = {
  mode: 'User'
  localDNSProfile: { mode: 'Disabled' }
  enableAutoScaling: true
  osDiskType: 'Managed'
  osType: 'Linux'
  osSKU: 'AzureLinux'
  workloadRuntime: 'KataVmIsolation'
  type: 'VirtualMachineScaleSets'
  nodeTaints: []
  maxPods: 110
  upgradeSettings: { maxSurge: '33%' }
}

var kataPools = [
  systemPool
  {
    ...kataPoolDefaults
    name: 'agent'
    vmSize: agentNodePoolVmSize
    minCount: agentNodePoolMinCount
    maxCount: agentNodePoolMaxCount
    count: agentNodePoolMinCount
    osDiskSizeGB: agentNodePoolOsDiskSizeGB
    availabilityZones: agentNodePoolAvailabilityZones
    nodeLabels: { 'cetirun.microsoft.com/pool': 'agent' }
  }
  ...(agent2NodePoolMinCount == 0 && agent2NodePoolMaxCount == 0 ? [] : [
    {
      ...kataPoolDefaults
      name: 'agent2'
      vmSize: agent2NodePoolVmSize
      minCount: agent2NodePoolMinCount
      maxCount: agent2NodePoolMaxCount
      count: agent2NodePoolMinCount
      osDiskSizeGB: agent2NodePoolOsDiskSizeGB
      availabilityZones: agent2NodePoolAvailabilityZones
      nodeLabels: { 'cetirun.microsoft.com/pool': 'agent2' }
    }
  ])
]

var flexPools = [
  systemPool
  {
    name: 'extgw1'
    mode: 'User'
    type: 'VirtualMachineScaleSets'
    count: 2
    vmSize: 'Standard_D4ds_v6'
    osType: 'Linux'
    osSKU: 'Ubuntu'
    localDNSProfile: { mode: 'Disabled' }
    enableNodePublicIP: true
    nodeLabels: {
      'net.unbounded-cloud.io/gateway': 'aks-public'
    }
    networkProfile: {
      allowedHostPorts: [
        {
          protocol: 'UDP'
          portStart: 51820
          portEnd: 51899
        }
      ]
    }
  }
]

// --- AKS Cluster ---

resource aksCluster 'Microsoft.ContainerService/managedClusters@2026-01-01' = {
  name: clusterName
  location: location
  tags: tags
  identity: {
    type: 'SystemAssigned'
  }
  sku: {
    name: 'Base'
    tier: skuTier
  }
  properties: {
    kubernetesVersion: kubernetesVersion
    dnsPrefix: dnsPrefix
    nodeResourceGroup: nodeResourceGroup
    disableLocalAccounts: false

    agentPoolProfiles: aksFlex ? flexPools : kataPools

    networkProfile: {
      ...(aksFlex ? { networkPlugin: 'none' } : {
        networkPlugin: 'azure'
        networkPluginMode: 'overlay'
        networkDataplane: 'cilium'
        networkPolicy: 'cilium'
      })
      podCidr: podCidr
      serviceCidr: serviceCidr
      dnsServiceIP: dnsServiceIP
      loadBalancerSku: 'standard'
      outboundType: 'loadBalancer'
    }

    aadProfile: {
      managed: true
      enableAzureRBAC: true
    }

    oidcIssuerProfile: {
      enabled: true
    }

    securityProfile: {
      workloadIdentity: {
        enabled: true
      }
    }

    // Flex nodes need the CNI before the Istio control plane can start.
    serviceMeshProfile: aksFlex ? { mode: 'Disabled' } : {
      istio: union({
        components: {
          ingressGateways: [
            {
              enabled: istioIngressGatewayEnabled
              mode: istioIngressGatewayType
            }
          ]
          // Agents run in Kata VM-isolated pods. With CNIChaining, the
          // istio-validation init container in those pods keeps failing and
          // the agent never starts; InitContainers redirects traffic from
          // inside the pod instead. Set explicitly so a new cluster does not
          // depend on the service default.
          proxyRedirectionMechanism: 'InitContainers'
        }
      }, empty(istioRevision) ? {} : {
        revisions: [istioRevision]
      })
      mode: 'Istio'
    }

    storageProfile: {
      diskCSIDriver: { enabled: true }
      blobCSIDriver: { enabled: true }
      fileCSIDriver: { enabled: true }
      snapshotController: { enabled: true }
    }

    // Container Insights (the omsagent add-on) and managed Prometheus are off.
    // On Kata node pools with recent AzureLinux node images, their pods restart
    // in a loop and collect nothing from those nodes, where the platform and
    // the Agents run; ADX-Mon collects the logs and metrics instead. Both are
    // off explicitly, so that a deployment over a cluster from an earlier
    // template turns them off too.
    addonProfiles: {
      azureKeyvaultSecretsProvider: {
        enabled: true
        config: {
          enableSecretRotation: 'true'
          rotationPollInterval: '2m'
        }
      }
      omsagent: {
        enabled: false
      }
    }

    azureMonitorProfile: {
      metrics: { enabled: false }
    }

    autoUpgradeProfile: {
      upgradeChannel: aksFlex ? 'none' : 'patch'
      nodeOSUpgradeChannel: aksFlex ? 'None' : 'NodeImage'
    }

    apiServerAccessProfile: {
      authorizedIPRanges: [] // Open during M0 dev; lock down in M2
    }
  }
}

// --- Outputs ---

output clusterName string = aksCluster.name
output clusterId string = aksCluster.id
output oidcIssuerUrl string = aksCluster.properties.oidcIssuerProfile.issuerURL
output nodeResourceGroup string = aksCluster.properties.nodeResourceGroup
output kubeletIdentityObjectId string = any(aksCluster.properties.identityProfile).kubeletidentity.objectId
output keyvaultSecretsProviderClientId string = aksCluster.properties.addonProfiles.azureKeyvaultSecretsProvider.identity.clientId
output keyvaultSecretsProviderObjectId string = aksCluster.properties.addonProfiles.azureKeyvaultSecretsProvider.identity.objectId
