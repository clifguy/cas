param acrName string
param foundryName string
param servicePrincipalId string
param bootstrapPrincipalId string
resource acr 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = { name: acrName }
resource foundry 'Microsoft.CognitiveServices/accounts@2025-10-01-preview' existing = { name: foundryName }
resource pulls 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for principal in [servicePrincipalId,bootstrapPrincipalId]: {
  name: guid(acr.id,principal,'perf-pull')
  scope: acr
  properties: {
    principalId: principal
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions','7f951dda-4ed3-4680-a7ca-43fe172d538d') // gitleaks:allow public AcrPull role
  }
}]
resource invocation 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(foundry.id,servicePrincipalId,'perf-model')
  scope: foundry
  properties: {
    principalId: servicePrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions','a97b65f3-24c7-4388-baec-2e87135dc908') // gitleaks:allow public Cognitive Services User role
  }
}
var pullIds = [for (principal,i) in [servicePrincipalId,bootstrapPrincipalId]: pulls[i].id]
output roleIds array = concat(pullIds,[invocation.id])
