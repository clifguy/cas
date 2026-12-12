// Also deployable alone before the first tenant build. No app or job resources.
@description('Region of the tenant registry.')
param location string

@description('Resource tags.')
param tags object = {}

@description('Registry SKU.')
param acrSku string = 'Basic'

// ACR names are globally unique and alphanumeric; derive a stable one from the
// resource group id rather than taking it as a parameter.
var acrName = toLower('acr${uniqueString(resourceGroup().id)}')

// The container registry the platform pulls app images from. The admin user is
// disabled — pulls authenticate via managed identity / RBAC, never a stored
// admin credential — keeping the no-stored-secret posture of the deploy path.
resource registry 'Microsoft.ContainerRegistry/registries@2025-11-01' = {
  name: acrName
  location: location
  tags: tags
  sku: {
    name: acrSku
  }
  properties: {
    adminUserEnabled: false
    anonymousPullEnabled: false
  }
}

@description('Login server host of the Azure Container Registry.')
output acrLoginServer string = registry.properties.loginServer

@description('Name of the Azure Container Registry (referenced as an existing resource by the container-apps module to scope its AcrPull grants).')
output acrName string = registry.name
