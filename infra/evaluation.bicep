// Private evaluation of hosted vaults (CAS-ADR-042).
//
// An on-demand job that evaluates a hosted vault from inside the hosting network.
// It is a template of its own, deployed by hand into the resource group that holds
// the evidence, so an ordinary deployment creates none of it and deleting its
// resources leaves the hosting environment untouched. The one thing it borrows
// permanently is the foundation's private-endpoint subnet.
//
// See docs/process/hosted-evaluation.md.

@description('Short environment name of the hosting deployment, e.g. prod.')
param environmentName string

@description('Resource group of the hosting deployment.')
param hostingResourceGroup string

@description('Region of the hosting network. The private endpoint must share it.')
param location string

@description('Name of the registry the evaluation image is pulled from.')
param acrName string

@description('Digest of the evaluation image, sha256:...')
@minLength(71)
@maxLength(71)
param evaluationDigest string

@description('Existing storage account that holds inputs and evidence, in this resource group.')
param storageAccountName string

@description('Existing private container in that account.')
param containerName string

@description('Longest time one execution may take, in seconds. The evaluation itself is stopped ten minutes earlier, which leaves time to store its evidence.')
@minValue(1800)
@maxValue(86400)
param timeoutSeconds int = 21600

var tags = {
  purpose: 'private-evaluation'
  environment: environmentName
}
var blobZoneName = 'privatelink.blob.${environment().suffixes.storage}'
var blobContributorRoleId = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe' // gitleaks:allow public role id

resource network 'Microsoft.Network/virtualNetworks@2024-05-01' existing = {
  name: 'vnet-${environmentName}'
  scope: resourceGroup(hostingResourceGroup)

  resource endpoints 'subnets' existing = {
    name: 'private-endpoints'
  }
}

resource hostingEnvironment 'Microsoft.App/managedEnvironments@2024-03-01' existing = {
  name: 'cae-${environmentName}'
  scope: resourceGroup(hostingResourceGroup)
}

resource registry 'Microsoft.ContainerRegistry/registries@2025-11-01' existing = {
  name: acrName
  scope: resourceGroup(hostingResourceGroup)
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: storageAccountName

  resource blobs 'blobServices' existing = {
    name: 'default'

    resource evidence 'containers' existing = {
      name: containerName
    }
  }
}

// The job's own identity. Its name is also its database login. It receives the
// two grants below and, separately, read access to the vaults named for it.
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-sage-eval-${environmentName}'
  location: location
  tags: tags
}

module imagePull 'modules/evaluation-image-access.bicep' = {
  name: 'evaluation-image-access'
  scope: resourceGroup(hostingResourceGroup)
  params: {
    acrName: acrName
    principalId: identity.properties.principalId
  }
}

resource evidenceAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: storage::blobs::evidence
  name: guid(storage::blobs::evidence.id, identity.id, blobContributorRoleId)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobContributorRoleId)
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

// The account stays closed to the internet. The endpoint gives it an address
// inside the network, and the zone makes its public name resolve to that address.
resource endpoint 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: 'pe-sage-eval-${environmentName}'
  location: location
  tags: tags
  properties: {
    subnet: {
      id: network::endpoints.id
    }
    privateLinkServiceConnections: [
      {
        name: 'evidence'
        properties: {
          privateLinkServiceId: storage.id
          groupIds: [
            'blob'
          ]
        }
      }
    ]
  }

  resource names 'privateDnsZoneGroups' = {
    name: 'default'
    properties: {
      privateDnsZoneConfigs: [
        {
          name: 'blob'
          properties: {
            privateDnsZoneId: blobZone.id
          }
        }
      ]
    }
  }
}

resource blobZone 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: blobZoneName
  location: 'global'
  tags: tags

  resource link 'virtualNetworkLinks' = {
    name: 'link-${environmentName}'
    location: 'global'
    properties: {
      registrationEnabled: false
      // Every blob name with a private endpoint anywhere resolves through this
      // zone once it is linked. Without the fallback, a name that is not ours,
      // such as one an image layer is served from, would stop resolving for
      // everything in the hosting network.
      resolutionPolicy: 'NxDomainRedirect'
      virtualNetwork: {
        id: network.id
      }
    }
  }
}

// Declared here and started by hand. EVALUATION_INPUT names the inputs to run. It
// is set on the job before each start and is absent as deployed, so the job
// refuses to run until then.
resource job 'Microsoft.App/jobs@2024-03-01' = {
  name: 'job-sage-eval-${environmentName}'
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identity.id}': {}
    }
  }
  properties: {
    environmentId: hostingEnvironment.id
    configuration: {
      triggerType: 'Manual'
      replicaTimeout: timeoutSeconds
      replicaRetryLimit: 0
      manualTriggerConfig: {
        parallelism: 1
        replicaCompletionCount: 1
      }
      registries: [
        {
          server: registry.properties.loginServer
          identity: identity.id
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'evaluation'
          image: '${registry.properties.loginServer}/sage-evaluation@${evaluationDigest}'
          env: [
            {
              name: 'AZURE_CLIENT_ID'
              value: identity.properties.clientId
            }
            {
              name: 'EVALUATION_CONTAINER_URL'
              value: '${storage.properties.primaryEndpoints.blob}${containerName}'
            }
            {
              name: 'EVALUATION_SECONDS'
              value: string(timeoutSeconds - 600)
            }
          ]
          resources: {
            cpu: json('4.0')
            memory: '8Gi'
          }
        }
      ]
    }
  }
  dependsOn: [
    imagePull
    evidenceAccess
  ]
}

@description('Name of the evaluation job.')
output jobName string = job.name

@description('Name of the job identity, which is also its database login.')
output databaseLogin string = identity.name
