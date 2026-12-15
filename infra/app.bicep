// The apps of one environment, on its infrastructure (main.bicep): the web app (API + UI) and the workers. Only these
// two Container Apps change on a deploy. Their configuration (env, secrets, probes, scale) lives here, never in portal
// edits or `az containerapp update` flags, which the next deploy would undo.
// Deployed by scripts/azure-app.sh, from the deploy-app workflow or by hand; sizes come from env/<env>.app.bicepparam.

@description('Region (the infrastructure\'s).')
param location string = resourceGroup().location

@description('Environment name: dev or prod.')
param envName string

@description('Image to run, for the app and the workers alike: <registry>.azurecr.io/report-writer:<tag>.')
param image string

@description('Entra app registration of this environment (scripts/azure-entra.sh). Empty: no sign-in, anyone with the URL gets in.')
param entraClientId string = ''

@secure()
@description('Encrypts the session cookie: the only secret. scripts/azure-app.sh keeps the current one; a new one signs everyone out.')
param sessionSecret string = ''

@description('Replicas of the web app. It also runs the background sweep (status, admission, watchdog), so keep at least 1.')
param appReplicas int = 1

@description('Worker replicas: any of them continues any run. Two or more, so a crash or a deploy never stops the work.')
param workerReplicas int = 2

@description('CPU and memory per replica (Consumption: 0.25 vCPU steps, memory 2 GiB per vCPU).')
param appCpu string = '0.5'
param appMemory string = '1Gi'
param workerCpu string = '0.5'
param workerMemory string = '1Gi'

@description('Shows the "kill worker" button (a demo of crash recovery).')
param demoMode bool = false

@description('Runs in flight at once, in total and per user: keep the total below what the model quota carries.')
param maxActiveRuns int = 6
param maxActiveRunsPerUser int = 2

var tags = { app: 'report-writer', environment: envName }

// the same names main.bicep gives its resources
var suffix = take(uniqueString(resourceGroup().id), 6)

resource env 'Microsoft.App/managedEnvironments@2025-01-01' existing = {
  name: 'cae-${suffix}'
}

resource acr 'Microsoft.ContainerRegistry/registries@2025-04-01' existing = {
  name: 'acr${suffix}'
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' existing = {
  name: 'id-${suffix}'
}

resource pg 'Microsoft.DBforPostgreSQL/flexibleServers@2025-08-01' existing = {
  name: 'pg-${suffix}'
}

resource scheduler 'Microsoft.DurableTask/schedulers@2026-02-01' existing = {
  name: 'dts-${suffix}'
}

resource openai 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: 'oai-report-writer-${suffix}'
}

var appName = 'report-writer'
var publicUrl = 'https://${appName}.${env.properties.defaultDomain}'
var withSignIn = !empty(entraClientId)

// Settings shared by the app and the workers. No secret among them: PostgreSQL, the scheduler and the model all take
// an Entra token for the managed identity (AZURE_CLIENT_ID tells DefaultAzureCredential which identity).
var sharedEnv = [
  { name: 'LOG_JSON', value: 'true' }
  { name: 'AZURE_CLIENT_ID', value: identity.properties.clientId }
  {
    name: 'DATABASE_URL'
    value: 'postgresql://${identity.name}@${pg.properties.fullyQualifiedDomainName}:5432/report_writer?sslmode=require'
  }
  { name: 'DATABASE_ENTRA_AUTH', value: 'true' }
  { name: 'DTS_ENDPOINT', value: scheduler.properties.endpoint }
  { name: 'DTS_TASKHUB', value: 'report-writer' }
  { name: 'MODEL_BASE_URL', value: '${openai.properties.endpoint}openai/v1/' }
  { name: 'MODEL_NAME', value: 'gpt-6-luna' } // the deployment's name in main.bicep (modelName)
  { name: 'MODEL_ENTRA_AUTH', value: 'true' }
  // the API fixes the step limits into each run it starts, so it needs the same values as the workers
  { name: 'MAX_ACTIVE_RUNS', value: string(maxActiveRuns) }
  { name: 'MAX_ACTIVE_RUNS_PER_USER', value: string(maxActiveRunsPerUser) }
  { name: 'DEMO_MODE', value: string(demoMode) }
]

// sign-in: the managed identity proves the app's identity to Entra (a federated credential on the app registration,
// scripts/azure-entra.sh), so there is no client secret. The session key is a Container Apps secret.
var signInSecrets = withSignIn ? [{ name: 'session-secret', value: sessionSecret }] : []
var signInEnv = withSignIn
  ? [
      { name: 'ENTRA_TENANT_ID', value: tenant().tenantId }
      { name: 'ENTRA_CLIENT_ID', value: entraClientId }
      { name: 'ENTRA_MANAGED_IDENTITY', value: 'true' }
      { name: 'SESSION_SECRET', secretRef: 'session-secret' }
    ]
  : []

resource app 'Microsoft.App/containerApps@2025-01-01' = {
  name: appName
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identity.id}': {} }
  }
  properties: {
    environmentId: env.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: 8000
        transport: 'auto'
        allowInsecure: false
      }
      registries: [{ server: acr.properties.loginServer, identity: identity.id }]
      secrets: signInSecrets
    }
    template: {
      containers: [
        {
          name: 'app'
          image: image
          resources: { cpu: json(appCpu), memory: appMemory }
          // PUBLIC_URL: behind the ingress the app sees http, and builds the sign-in callback URL from this instead
          env: concat(sharedEnv, signInEnv, [{ name: 'PUBLIC_URL', value: publicUrl }])
          // traffic only once the app answers: startup runs the migrations
          probes: [
            {
              type: 'Startup'
              httpGet: { path: '/api/health', port: 8000 }
              initialDelaySeconds: 3
              periodSeconds: 5
              failureThreshold: 24
            }
            {
              type: 'Readiness'
              httpGet: { path: '/api/health', port: 8000 }
              periodSeconds: 15
              failureThreshold: 3
            }
          ]
        }
      ]
      // never 0: the app's background sweep refreshes run status, admits queued runs and runs the watchdog
      scale: { minReplicas: appReplicas, maxReplicas: appReplicas }
    }
  }
}

resource workers 'Microsoft.App/containerApps@2025-01-01' = {
  name: '${appName}-worker'
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identity.id}': {} }
  }
  properties: {
    environmentId: env.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      registries: [{ server: acr.properties.loginServer, identity: identity.id }]
    }
    template: {
      containers: [
        {
          name: 'worker'
          image: image
          command: ['report-writer-worker']
          resources: { cpu: json(workerCpu), memory: workerMemory }
          // WORKER_NAME stays empty: the timeline shows the replica's host name, so you see which one took a step
          env: sharedEnv
        }
      ]
      // a fixed number: workers hold a stream open to the scheduler and must be there when work arrives
      scale: { minReplicas: workerReplicas, maxReplicas: workerReplicas }
    }
  }
}

output url string = 'https://${app.properties.configuration.ingress.fqdn}'
