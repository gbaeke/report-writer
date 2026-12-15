// dev's infrastructure: the cheapest tiers. Every size main.bicep offers can be set here.
using '../main.bicep'

param envName = 'dev'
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
