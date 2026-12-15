// prod's apps. The image, the sign-in client id and the session key come from scripts/azure-app.sh.
using '../app.bicep'

param envName = 'prod'
param image = readEnvironmentVariable('IMAGE')
param entraClientId = readEnvironmentVariable('ENTRA_CLIENT_ID', '')
param sessionSecret = readEnvironmentVariable('SESSION_SECRET', '')

param appReplicas = 1
param workerReplicas = 2
param appCpu = '0.5'
param appMemory = '1Gi'
param workerCpu = '0.5'
param workerMemory = '1Gi'
param demoMode = false
param maxActiveRuns = 6
param maxActiveRunsPerUser = 2
