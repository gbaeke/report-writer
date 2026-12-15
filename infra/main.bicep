// The infrastructure of one environment (dev, prod): everything except the apps themselves, which are app.bicep,
// deployed on their own. Sizes and tiers come from infra/env/<env>.infra.bicepparam (the cheapest by default).
// Deployed by scripts/azure-infra.sh, from the deploy-infra workflow or by hand.
//
//   Log Analytics          container logs
//   Container Registry     the app's images
//   managed identity       what the apps run as: pulls images, signs in to PostgreSQL, the scheduler, the model
//                          and Entra ID (sign-in of users). No keys, passwords or client secrets exist.
//   PostgreSQL             Flexible Server, Entra sign-in only (no password exists)
//   Durable Task Scheduler the scheduler and its task hub
//   Azure OpenAI           one model deployment, Entra sign-in only (no key)
//   Container Apps env     where the app and the workers run

@description('Environment name: dev or prod. Part of the tags; the names come from the resource group.')
param envName string

@description('Region for everything except the model. Keep the apps, PostgreSQL and the scheduler together: every step of a run makes dozens of database round trips.')
param location string = resourceGroup().location

@description('Object id of the person who administers this environment: PostgreSQL admin (psql) and the scheduler dashboard.')
param adminObjectId string

@description('That person\'s user principal name (their sign-in name), for PostgreSQL.')
param adminName string

@description('Principal id of whoever deploys the apps (the GitHub Actions identity, or you): may push images.')
param deployerPrincipalId string = ''

@allowed(['User', 'ServicePrincipal'])
param deployerPrincipalType string = 'ServicePrincipal'

// -- sizes and tiers: the cheapest by default, set per environment in env/<env>.infra.bicepparam ----------------------
@description('PostgreSQL compute: Standard_B1ms (Burstable) is the cheapest; Standard_D2ds_v5 (GeneralPurpose) for real load.')
param postgresSku string = 'Standard_B1ms'

@allowed(['Burstable', 'GeneralPurpose', 'MemoryOptimized'])
param postgresTier string = 'Burstable'

@description('PostgreSQL storage in GB (32 is the smallest). It can grow later, never shrink.')
param postgresStorageGB int = 32

@description('PostgreSQL availability zone (1, 2 or 3), or empty to let Azure choose. Try another zone when a deploy fails with RegionalAllocationFailed (no capacity for the size).')
param postgresZone string = ''

@description('Days of PostgreSQL backups (7 to 35).')
param postgresBackupDays int = 7

@description('Durable Task Scheduler SKU: Consumption (pay per action) or Dedicated (capacity units, fixed price).')
@allowed(['Consumption', 'Dedicated'])
param schedulerSku string = 'Consumption'

@description('Capacity units for the Dedicated SKU (ignored for Consumption).')
param schedulerCapacity int = 1

@description('The model\'s region. It may differ from the apps\': a step makes one model call, so the distance hardly counts.')
param modelLocation string = location

@description('The model to deploy, and its version (az cognitiveservices model list -l <modelLocation>).')
param modelName string = 'gpt-6-luna'
param modelVersion string = '2026-09-22'

@description('Deployment type: DataZoneStandard keeps processing in the EU data zone; GlobalStandard has more quota.')
param modelSku string = 'DataZoneStandard'

@description('Quota for this deployment in thousands of tokens per minute: counts against the subscription\'s quota in the region.')
param modelCapacity int = 50

@description('Days Log Analytics keeps the container logs.')
param logRetentionDays int = 30

var tags = { app: 'report-writer', environment: envName }

// every name derives from the resource group, so app.bicep and the scripts find the same resources without parameters
var suffix = take(uniqueString(resourceGroup().id), 6)

var roles = {
  acrPull: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
  acrPush: '8311e382-0749-4cb8-b61a-304f252e45ec'
  durableTaskDataContributor: '0ad04412-c4d5-4796-b79c-f76d14c8d402'
  openAiUser: '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
}

resource logs 'Microsoft.OperationalInsights/workspaces@2025-02-01' = {
  name: 'log-${suffix}'
  location: location
  tags: tags
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: logRetentionDays
  }
}

// -- the identity the apps run as -------------------------------------------------------------------------------------
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' = {
  name: 'id-${suffix}'
  location: location
  tags: tags
}

// -- registry (no admin user, no registry password) -------------------------------------------------------------------
resource acr 'Microsoft.ContainerRegistry/registries@2025-04-01' = {
  name: 'acr${suffix}'
  location: location
  tags: tags
  sku: { name: 'Basic' }
  properties: { adminUserEnabled: false }
}

resource acrPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: acr
  name: guid(acr.id, identity.id, 'acrpull')
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.acrPull)
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource acrPush 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(deployerPrincipalId)) {
  scope: acr
  name: guid(acr.id, deployerPrincipalId, 'acrpush')
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.acrPush)
    principalId: deployerPrincipalId
    principalType: deployerPrincipalType
  }
}

// -- PostgreSQL: Entra sign-in only (no password exists) ----------------------------------------------------------------
resource pg 'Microsoft.DBforPostgreSQL/flexibleServers@2025-08-01' = {
  name: 'pg-${suffix}'
  location: location
  tags: tags
  sku: { name: postgresSku, tier: postgresTier }
  properties: {
    version: '18' // the same major as compose.yaml and CI
    availabilityZone: empty(postgresZone) ? null : postgresZone
    storage: { storageSizeGB: postgresStorageGB, autoGrow: 'Disabled' }
    backup: { backupRetentionDays: postgresBackupDays, geoRedundantBackup: 'Disabled' }
    highAvailability: { mode: 'Disabled' }
    network: { publicNetworkAccess: 'Enabled' }
    authConfig: { passwordAuth: 'Disabled', activeDirectoryAuth: 'Enabled', tenantId: tenant().tenantId }
  }
}

// the apps sign in as the managed identity (DATABASE_ENTRA_AUTH); they run the migrations, so it is an admin
module pgAdminApp 'modules/pg-admin.bicep' = {
  name: 'pg-admin-app'
  // The server takes one management operation at a time: an administrator added while the database or the firewall rule
  // is being created fails with AadAuthOperationCannotBePerformedWhenServerIsNotAccessible. So: rule, database, admins.
  dependsOn: [pgDb]
  params: {
    serverName: pg.name
    objectId: identity.properties.principalId
    principalName: identity.name
    principalType: 'ServicePrincipal'
  }
}

module pgAdminPerson 'modules/pg-admin.bicep' = {
  name: 'pg-admin-person'
  dependsOn: [pgAdminApp] // one administrator change at a time
  params: { serverName: pg.name, objectId: adminObjectId, principalName: adminName, principalType: 'User' }
}

// No private endpoints for now. 0.0.0.0 lets Azure services of any tenant reach the server; they still need an Entra
// token for it. A VNet for the Container Apps environment and private access for the server close that.
resource pgAllowAzure 'Microsoft.DBforPostgreSQL/flexibleServers/firewallRules@2025-08-01' = {
  parent: pg
  name: 'AllowAzureServices'
  properties: { startIpAddress: '0.0.0.0', endIpAddress: '0.0.0.0' }
}

resource pgDb 'Microsoft.DBforPostgreSQL/flexibleServers/databases@2025-08-01' = {
  parent: pg
  dependsOn: [pgAllowAzure]
  name: 'report_writer'
  properties: { charset: 'UTF8', collation: 'en_US.utf8' }
}

// -- Durable Task Scheduler ------------------------------------------------------------------------------------------
resource scheduler 'Microsoft.DurableTask/schedulers@2026-02-01' = {
  name: 'dts-${suffix}'
  location: location
  tags: tags
  properties: {
    sku: schedulerSku == 'Dedicated' ? { name: 'Dedicated', capacity: schedulerCapacity } : { name: 'Consumption' }
    ipAllowlist: ['0.0.0.0/0'] // no private endpoints for now: access needs a role (below) and an Entra token
  }
}

resource taskHub 'Microsoft.DurableTask/schedulers/taskHubs@2026-02-01' = {
  parent: scheduler
  name: 'report-writer'
}

resource schedulerApp 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: taskHub
  name: guid(taskHub.id, identity.id, 'dts-data-contributor')
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.durableTaskDataContributor)
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

// the dashboard (https://dashboard.durabletask.io) needs the same role for the person who opens it
resource schedulerAdmin 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: taskHub
  name: guid(taskHub.id, adminObjectId, 'dts-data-contributor')
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.durableTaskDataContributor)
    principalId: adminObjectId
    principalType: 'User'
  }
}

// -- Azure OpenAI: one deployment, Entra sign-in only -------------------------------------------------------------------
resource openai 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: 'oai-report-writer-${suffix}'
  location: modelLocation
  tags: tags
  kind: 'OpenAI'
  sku: { name: 'S0' }
  properties: {
    customSubDomainName: 'oai-report-writer-${suffix}'
    disableLocalAuth: true // no keys: the apps use their managed identity
    publicNetworkAccess: 'Enabled'
  }
}

resource model 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: openai
  name: modelName // the deployment's name is what the app asks for (MODEL_NAME)
  sku: { name: modelSku, capacity: modelCapacity }
  properties: {
    model: { format: 'OpenAI', name: modelName, version: modelVersion }
    versionUpgradeOption: 'NoAutoUpgrade' // a new model version changes the agent's behaviour: upgrade on purpose
  }
}

resource openaiApp 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: openai
  name: guid(openai.id, identity.id, 'openai-user')
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.openAiUser)
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

// -- Container Apps environment (Consumption) ---------------------------------------------------------------------------
resource env 'Microsoft.App/managedEnvironments@2025-01-01' = {
  name: 'cae-${suffix}'
  location: location
  tags: tags
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logs.properties.customerId
        sharedKey: logs.listKeys().primarySharedKey
      }
    }
    workloadProfiles: [{ name: 'Consumption', workloadProfileType: 'Consumption' }]
  }
}

output acrName string = acr.name
output acrLoginServer string = acr.properties.loginServer
output identityPrincipalId string = identity.properties.principalId
output envDomain string = env.properties.defaultDomain
output appUrl string = 'https://report-writer.${env.properties.defaultDomain}'
output schedulerEndpoint string = scheduler.properties.endpoint
output postgresHost string = pg.properties.fullyQualifiedDomainName
