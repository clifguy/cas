// CAS cloud deployment — Microsoft Foundry module.
//
// Provisions the Foundry resource and the Claude deployment the hosted
// abstraction provider calls when the deployment selects it (CAS-ADR-042). Usage
// is billed to this subscription through Azure Marketplace. Key sign-in is
// disabled, so a request is authorized only by an Entra identity holding a role
// on this resource, and the only one granted here is SAGE's.
//
// Creating the deployment accepts the model publisher's Marketplace offer on
// behalf of the organization named in the parameters.
//
// Resource-group scoped (the Bicep default): the orchestrator deploys it with
// scope: rg.

@description('Azure region for the Foundry resource. The model must be offered there.')
param location string

@description('Tags applied to the Foundry resource.')
param tags object

@description('Claude model identifier to deploy. The deployment carries the same name, which is what a request names.')
param abstractionModel string

@description('Model version. Version 2 of the current Haiku is the one hosted on Azure; version 1 is hosted by its publisher.')
param modelVersion string = '2'

@description('Tokens-per-minute allowance of the deployment, in thousands. Bounded by the subscription quota for the model.')
@minValue(1)
param capacity int

@description('Legal name of the organization accepting the model publisher\'s offer.')
@minLength(1)
param organizationName string

@description('Two-letter country code of that organization.')
@minLength(2)
@maxLength(2)
param countryCode string

@description('Industry of that organization, as the offer categorizes it.')
@allowed(['technology', 'finance', 'healthcare', 'education', 'retail', 'manufacturing', 'government', 'media', 'other'])
param industry string

@description('Principal id of the SAGE managed identity, granted model invocation.')
param sagePrincipalId string

// The name is also the endpoint's host label, so it must be globally unique;
// derive a stable one from the resource group id.
var accountName = 'ai-sage-${uniqueString(resourceGroup().id)}'

// Built-in Azure role: Cognitive Services User (model invocation). A public,
// fixed constant — not an identity coordinate.
var cognitiveServicesUserRoleId = 'a97b65f3-24c7-4388-baec-2e87135dc908' // gitleaks:allow public role id

resource foundry 'Microsoft.CognitiveServices/accounts@2025-10-01-preview' = {
  name: accountName
  location: location
  tags: tags
  kind: 'AIServices'
  sku: {
    name: 'S0'
  }
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    customSubDomainName: accountName
    allowProjectManagement: true
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
  }
}

resource model 'Microsoft.CognitiveServices/accounts/deployments@2025-10-01-preview' = {
  parent: foundry
  name: abstractionModel
  sku: {
    name: 'GlobalStandard'
    capacity: capacity
  }
  properties: {
    model: {
      format: 'Anthropic'
      name: abstractionModel
      version: modelVersion
    }
    // The version, and with it where the model is hosted, stays as declared
    // until Azure retires it.
    versionUpgradeOption: 'OnceCurrentVersionExpired'
    #disable-next-line BCP037 // Required by this publisher; absent from the published type.
    modelProviderData: {
      organizationName: organizationName
      countryCode: countryCode
      industry: industry
    }
  }
}

resource sageInvocation 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: foundry
  name: guid(foundry.id, sagePrincipalId, cognitiveServicesUserRoleId)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', cognitiveServicesUserRoleId)
    principalId: sagePrincipalId
    principalType: 'ServicePrincipal'
  }
}

@description('Name of the Foundry resource; the inference endpoint is derived from it.')
output foundryResourceName string = foundry.name

@description('Largest input one request may carry: no more than a minute\'s allowance, which could never admit a larger one, and within the standard-price band.')
output maxInputTokens int = min(capacity * 1000, 100000)
