// CAS cloud deployment — hosting foundation module.
//
// Provisions the shared, multi-app hosting foundation for the cloud
// deployment profile (CAS-ADR-042): a virtual network with the subnets the
// platform needs, a VNet-integrated Azure Container Apps environment, a Log
// Analytics workspace wired to that environment, and an Azure Container
// Registry. No application-specific resources live here — the foundation is
// reusable across every container app that later deploys into it, which
// compose against the outputs at the bottom of this file.
//
// Resource-group scoped (the Bicep default): the orchestrator deploys it with
// scope: rg. The VNet carries two delegated subnets — one for the ACA
// environment, one a managed Postgres Flexible Server integrates into for
// private connectivity — and one for private endpoints, so all address-space
// management stays in one place.

@description('Azure region for all foundation resources.')
param location string

@description('Short environment name, e.g. prod. Used in resource naming.')
param environmentName string

@description('Tags applied to every foundation resource.')
param tags object

@description('Resource id of the BFF user-assigned managed identity to register on the Container Apps environment, so environment-scoped resources (custom-domain certificates) can bind it at deploy time.')
param bffIdentityId string

@description('Address space of the hosting virtual network.')
param vnetAddressPrefix string = '10.20.0.0/16'

@description('Prefix of the ACA infrastructure subnet (delegated to Microsoft.App/environments).')
param acaInfraSubnetPrefix string = '10.20.0.0/23'

@description('Prefix of the delegated subnet a managed Postgres Flexible Server integrates into.')
param postgresSubnetPrefix string = '10.20.2.0/24'

@description('Prefix of the subnet that holds private endpoints to other services.')
param privateEndpointSubnetPrefix string = '10.20.3.0/27'

@description('Log Analytics workspace retention in days. The record of who calls each operation lives only here, so this has to outlast the notice given before a breaking change.')
param logAnalyticsRetentionDays int = 60

@description('SKU name of the Azure Container Registry.')
param acrSku string = 'Basic'

// The virtual network. Subnets are declared inline so they are created as part
// of the single VNet deployment — this avoids the concurrent-subnet-write
// conflict that nested child subnets hit on a shared network. Subnet 0 is the
// ACA infrastructure subnet; subnet 1 is the delegated Postgres subnet; subnet 2
// holds private endpoints. A subnet declared anywhere else would be missing from
// this list, and the next deployment of the network would try to remove it.
resource vnet 'Microsoft.Network/virtualNetworks@2024-05-01' = {
  name: 'vnet-${environmentName}'
  location: location
  tags: tags
  properties: {
    addressSpace: {
      addressPrefixes: [
        vnetAddressPrefix
      ]
    }
    subnets: [
      {
        name: 'aca-infra'
        properties: {
          addressPrefix: acaInfraSubnetPrefix
          delegations: [
            {
              name: 'aca-delegation'
              properties: {
                serviceName: 'Microsoft.App/environments'
              }
            }
          ]
        }
      }
      {
        name: 'postgres'
        properties: {
          addressPrefix: postgresSubnetPrefix
          delegations: [
            {
              name: 'postgres-delegation'
              properties: {
                serviceName: 'Microsoft.DBforPostgreSQL/flexibleServers'
              }
            }
          ]
        }
      }
      {
        name: 'private-endpoints'
        properties: {
          addressPrefix: privateEndpointSubnetPrefix
        }
      }
    ]
  }
}

// Log Analytics workspace that backs the ACA environment's application logs.
resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: 'log-${environmentName}'
  location: location
  tags: tags
  properties: {
    sku: {
      name: 'PerGB2018'
    }
    retentionInDays: logAnalyticsRetentionDays
  }
}

// The Azure Container Apps environment, VNet-integrated into the ACA subnet and
// streaming application logs to the workspace above. A single Consumption
// workload profile gives scale-to-zero today and leaves room for dedicated
// profiles later. Public ingress (internal: false); apps enforce their own auth.
resource acaEnvironment 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: 'cae-${environmentName}'
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${bffIdentityId}': {}
    }
  }
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logAnalytics.properties.customerId
        sharedKey: logAnalytics.listKeys().primarySharedKey
      }
    }
    vnetConfiguration: {
      infrastructureSubnetId: vnet.properties.subnets[0].id
      internal: false
    }
    workloadProfiles: [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
    ]
  }
}

module registry 'registry.bicep' = {
  name: 'tenant-registry'
  params: {
    location: location
    tags: tags
    acrSku: acrSku
  }
}

@description('Resource id of the hosting virtual network.')
output vnetId string = vnet.id

@description('Resource id of the Azure Container Apps environment.')
output acaEnvironmentId string = acaEnvironment.id

@description('Name of the Azure Container Apps environment (referenced as an existing parent by environment-level child resources such as custom-domain certificates).')
output acaEnvironmentName string = acaEnvironment.name

@description('Default domain of the Azure Container Apps environment.')
output acaEnvironmentDefaultDomain string = acaEnvironment.properties.defaultDomain

@description('Login server host of the Azure Container Registry.')
output acrLoginServer string = registry.outputs.acrLoginServer

@description('Name of the Azure Container Registry (referenced as an existing resource by the container-apps module to scope its AcrPull grants).')
output acrName string = registry.outputs.acrName

@description('Resource id of the ACA infrastructure subnet.')
output acaInfraSubnetId string = vnet.properties.subnets[0].id

@description('Resource id of the delegated Postgres subnet.')
output postgresSubnetId string = vnet.properties.subnets[1].id

@description('Resource id of the Log Analytics workspace. Downstream modules (e.g. the APIM facade diagnostic settings) route their own resource logs to the same workspace by composing through this output rather than re-deriving the id.')
output logAnalyticsWorkspaceId string = logAnalytics.id

@description('Customer (workspace) id of the Log Analytics workspace — the GUID the log query APIs address the workspace by, distinct from its ARM resource id. The maintenance workflow resolves it from the deployment outputs for failure diagnostics; composing through this output keeps the workspace naming convention single-sourced here.')
output logAnalyticsCustomerId string = logAnalytics.properties.customerId
