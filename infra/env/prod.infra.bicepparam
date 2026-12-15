// prod's infrastructure: the cheapest tiers for now. Every size main.bicep offers can be set here.
using '../main.bicep'

param envName = 'prod'
param adminObjectId = readEnvironmentVariable('ADMIN_OBJECT_ID')
param adminName = readEnvironmentVariable('ADMIN_NAME')
param deployerPrincipalId = readEnvironmentVariable('DEPLOYER_PRINCIPAL_ID', '')
param deployerPrincipalType = readEnvironmentVariable('DEPLOYER_PRINCIPAL_TYPE', 'ServicePrincipal')

param postgresSku = 'Standard_B1ms'
param postgresTier = 'Burstable'
param postgresStorageGB = 32
param postgresZone = ''
param postgresBackupDays = 7
param schedulerSku = 'Consumption'
param modelLocation = 'swedencentral' // most models and quota in the EU; the rest is in the resource group's region
param modelSku = 'DataZoneStandard'
param modelCapacity = 50
param logRetentionDays = 30
// For real use: postgresSku = 'Standard_D2ds_v5' with postgresTier = 'GeneralPurpose', postgresBackupDays = 35,
// schedulerSku = 'Dedicated', and a modelCapacity that carries MAX_ACTIVE_RUNS.
