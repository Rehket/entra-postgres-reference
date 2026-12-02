// Azure Database for PostgreSQL flexible server with Microsoft Entra sign-in only, and everything
// that signs in to it without a password:
//
//   * People: their own Entra accounts, via psql / desktop tools (an az token) and via a web app
//     that exchanges their sign-in token on-behalf-of them for a Postgres token.
//   * A service: a container app that signs in as its user-assigned managed identity.
//   * CI: a GitHub Actions job that signs in as a second managed identity, through a federated
//     credential (no client secret), after opening a temporary firewall rule for its runner.
//
// Azure resources live in this resource group. Entra objects (two groups, the web app's
// registration) are tenant-level: deleting the resource group does NOT delete them;
// `deploy.py down` does.
//
// No secret is created anywhere: password sign-in is disabled on the server, the web app's
// Entra credential is the container app's managed identity (a federated identity credential),
// and the registry is pulled with the same identity.

extension microsoftGraphV1

@description('Short name used in every resource and Entra object name. Change it to deploy a second copy.')
param prefix string = 'pgdemo'

param location string = resourceGroup().location

@description('Public IPv4 address allowed through the server firewall and the container app ingress (your workstation).')
param clientIp string

@description('Object IDs of the people in the Entra admin group. The group is the server\'s only Entra administrator.')
param adminMemberIds array

@description('Object IDs of the people in the readers group (the group-role sign-in test).')
param readerMemberIds array = []

@description('GitHub OIDC subject the CI identity trusts, e.g. repo:owner@id/repo@id:environment:postgres-demo. Empty = no CI identity.')
param githubSubject string = ''

@description('Container image of the demo app (<registry>/<repo>:<tag>). Empty = skip the container app (first run: the image is built after the registry exists).')
param appImage string = ''

@description('PostgreSQL major version.')
param postgresVersion string = '18'

var tenantId = tenant().tenantId
var suffix = uniqueString(resourceGroup().id)
var serverName = 'pg-${prefix}-${suffix}'
var appName = 'ca-${prefix}-web'
var ossrdbmsAppId = '123cd850-d9df-40bd-94d5-c9f07b7fa203' // Azure OSSRDBMS Database (Microsoft first-party)
var ossrdbmsUserImpersonation = 'cef99a3a-4cd3-4408-8143-4375d1e38a17'
var graphAppId = '00000003-0000-0000-c000-000000000000'
var graphScopeIds = {
  openid: '37f7f235-527c-4136-accd-4a02d197296e'
  profile: '14dad69e-099b-42c9-810b-d002981feec1'
  offline_access: '7427e0e9-2fba-42fe-b0c0-848c9e6a8182'
}
var acrPullRoleId = '7f951dda-4ed3-4680-a7ca-43fe172d538d'
var webUri = 'api://${tenantId}/${prefix}-web'
var webScopeId = guid(tenantId, prefix, 'access_as_user')

// ------------------------------------------------------------------------- Entra groups

resource adminGroup 'Microsoft.Graph/groups@v1.0' = {
  uniqueName: '${prefix}-admins'
  displayName: '${prefix}-admins'
  description: 'Entra administrators of ${serverName}. Members sign in with the group name as the user name.'
  mailEnabled: false
  mailNickname: '${prefix}-admins'
  securityEnabled: true
  members: {
    relationshipSemantics: 'replace'
    relationships: adminMemberIds
  }
}

resource readerGroup 'Microsoft.Graph/groups@v1.0' = {
  uniqueName: '${prefix}-readers'
  displayName: '${prefix}-readers'
  description: 'Read access to the demo database on ${serverName}, granted to the group\'s role.'
  mailEnabled: false
  mailNickname: '${prefix}-readers'
  securityEnabled: true
  members: {
    relationshipSemantics: 'replace'
    relationships: readerMemberIds
  }
}

// ------------------------------------------------------------------------- identities

// The container app's identity: signs in to Postgres as a role of the same name, pulls the image,
// and is the web app registration's credential (federated identity credential below).
resource appIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${prefix}-app'
  location: location
}

// The CI identity: GitHub Actions signs in as it through a federated credential. Separate from the
// app's identity, so a workflow can't act as the web app and the app can't open firewall rules.
resource ciIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = if (!empty(githubSubject)) {
  name: 'id-${prefix}-ci'
  location: location
}

resource ciFederation 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = if (!empty(githubSubject)) {
  parent: ciIdentity
  name: 'github'
  properties: {
    issuer: 'https://token.actions.githubusercontent.com'
    subject: githubSubject
    audiences: ['api://AzureADTokenExchange']
  }
}

// ------------------------------------------------------------------------- network

resource vnet 'Microsoft.Network/virtualNetworks@2024-07-01' = {
  name: 'vnet-${prefix}'
  location: location
  properties: {
    addressSpace: { addressPrefixes: ['10.60.0.0/24'] }
    subnets: [
      {
        // Container Apps workload-profiles environments need a /27 or larger, delegated.
        name: 'apps'
        properties: {
          addressPrefix: '10.60.0.0/27'
          delegations: [{ name: 'apps', properties: { serviceName: 'Microsoft.App/environments' } }]
        }
      }
      {
        name: 'private-endpoints'
        properties: { addressPrefix: '10.60.0.32/28' }
      }
    ]
  }
}

resource pgDns 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: 'privatelink.postgres.database.azure.com'
  location: 'global'
}

resource pgDnsLink 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = {
  parent: pgDns
  name: vnet.name
  location: 'global'
  properties: {
    virtualNetwork: { id: vnet.id }
    registrationEnabled: false
  }
}

// ------------------------------------------------------------------------- PostgreSQL

resource pg 'Microsoft.DBforPostgreSQL/flexibleServers@2026-10-01' = {
  name: serverName
  location: location
  sku: { name: 'Standard_B1ms', tier: 'Burstable' }
  properties: {
    version: postgresVersion
    storage: { storageSizeGB: 32, autoGrow: 'Disabled' }
    backup: { backupRetentionDays: 7, geoRedundantBackup: 'Disabled' }
    highAvailability: { mode: 'Disabled' }
    // "Public access (allowed IP addresses) and private endpoint": the firewall admits only
    // clientIp; the container app reaches the server over the private endpoint.
    network: { publicNetworkAccess: 'Enabled' }
    // Entra only. No administratorLogin: there is no password role at all.
    authConfig: {
      activeDirectoryAuth: 'Enabled'
      passwordAuth: 'Disabled'
      tenantId: tenantId
    }
  }
}

// A group as the only Entra administrator: no single person's account is the admin, and access
// follows group membership. Members sign in with the group's name as the user name.
module pgAdmin 'modules/entra-admin.bicep' = {
  name: 'entra-admin'
  params: {
    serverName: pg.name
    objectId: adminGroup.id
    principalName: adminGroup.displayName
    principalType: 'Group'
  }
}

resource pgFirewallClient 'Microsoft.DBforPostgreSQL/flexibleServers/firewallRules@2026-10-01' = {
  parent: pg
  name: 'workstation'
  properties: { startIpAddress: clientIp, endIpAddress: clientIp }
  dependsOn: [pgAdmin] // the server accepts one change at a time
}

// Microsoft: make sure Entra authentication is on before creating user databases.
resource demoDb 'Microsoft.DBforPostgreSQL/flexibleServers/databases@2026-10-01' = {
  parent: pg
  name: 'demo'
  properties: { charset: 'UTF8', collation: 'en_US.utf8' }
  dependsOn: [pgAdmin, pgFirewallClient]
}

resource pgEndpoint 'Microsoft.Network/privateEndpoints@2024-07-01' = {
  name: 'pe-${serverName}'
  location: location
  properties: {
    subnet: { id: vnet.properties.subnets[1].id }
    privateLinkServiceConnections: [
      { name: 'postgres', properties: { privateLinkServiceId: pg.id, groupIds: ['postgresqlServer'] } }
    ]
  }
  dependsOn: [demoDb]
}

resource pgEndpointDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-07-01' = {
  parent: pgEndpoint
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [{ name: 'postgres', properties: { privateDnsZoneId: pgDns.id } }]
  }
}

// ------------------------------------------------------------------------- logs

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: 'log-${prefix}'
  location: location
  properties: { retentionInDays: 30, sku: { name: 'PerGB2018' } }
}

// Server logs carry "Microsoft Entra ID connection authorized" lines with the person behind each
// session, which is the only place a group-role sign-in shows who the person was.
resource pgDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  scope: pg
  name: 'logs'
  properties: {
    workspaceId: logs.id
    logs: [{ category: 'PostgreSQLLogs', enabled: true }]
  }
}

// ------------------------------------------------------------------------- CI: temporary firewall rules

// GitHub-hosted runners have no fixed address. The CI identity may add and delete firewall rules on
// this one server, and nothing else: it can't change the server's authentication or administrators.
resource firewallOperator 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (!empty(githubSubject)) {
  name: guid(resourceGroup().id, 'postgres-firewall-rule-operator')
  properties: {
    roleName: 'PostgreSQL firewall rule operator (${prefix}, ${resourceGroup().name})'
    description: 'Read a PostgreSQL flexible server and manage its firewall rules. Nothing else.'
    type: 'CustomRole'
    assignableScopes: [resourceGroup().id]
    permissions: [
      {
        actions: [
          'Microsoft.DBforPostgreSQL/flexibleServers/read'
          'Microsoft.DBforPostgreSQL/flexibleServers/firewallRules/read'
          'Microsoft.DBforPostgreSQL/flexibleServers/firewallRules/write'
          'Microsoft.DBforPostgreSQL/flexibleServers/firewallRules/delete'
        ]
      }
    ]
  }
}

resource ciFirewallAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(githubSubject)) {
  scope: pg
  name: guid(pg.id, 'id-${prefix}-ci', 'firewall-operator')
  properties: {
    roleDefinitionId: firewallOperator.id
    principalId: ciIdentity!.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

// ------------------------------------------------------------------------- container app

resource acr 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: 'cr${prefix}${suffix}'
  location: location
  sku: { name: 'Basic' }
  properties: { adminUserEnabled: false }
}

resource appAcrPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: acr
  name: guid(acr.id, appIdentity.id, acrPullRoleId)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', acrPullRoleId)
    principalId: appIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource appEnv 'Microsoft.App/managedEnvironments@2025-01-01' = {
  name: 'cae-${prefix}'
  location: location
  properties: {
    vnetConfiguration: { infrastructureSubnetId: vnet.properties.subnets[0].id, internal: false }
    workloadProfiles: [{ name: 'Consumption', workloadProfileType: 'Consumption' }]
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logs.properties.customerId
        sharedKey: logs.listKeys().primarySharedKey
      }
    }
  }
}

var appUrl = 'https://${appName}.${appEnv.properties.defaultDomain}'

resource app 'Microsoft.App/containerApps@2025-01-01' = if (!empty(appImage)) {
  name: appName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${appIdentity.id}': {} }
  }
  properties: {
    environmentId: appEnv.id
    workloadProfileName: 'Consumption'
    configuration: {
      ingress: {
        external: true
        targetPort: 8000
        ipSecurityRestrictions: [
          { name: 'workstation', action: 'Allow', ipAddressRange: '${clientIp}/32' }
        ]
      }
      registries: [{ server: acr.properties.loginServer, identity: appIdentity.id }]
    }
    template: {
      containers: [
        {
          name: 'web'
          image: appImage
          resources: { cpu: json('0.25'), memory: '0.5Gi' }
          env: [
            { name: 'AZURE_CLIENT_ID', value: appIdentity.properties.clientId }
            { name: 'TENANT_ID', value: tenantId }
            { name: 'PGHOST', value: pg.properties.fullyQualifiedDomainName }
            { name: 'PGDATABASE', value: 'demo' }
            { name: 'PGUSER', value: appIdentity.name }
            { name: 'WEB_CLIENT_ID', value: webApp.appId }
            { name: 'WEB_SCOPE', value: '${webUri}/access_as_user' }
            { name: 'PUBLIC_URL', value: appUrl }
          ]
        }
      ]
      // Sessions live in memory: one replica. Scales to zero when idle.
      scale: { minReplicas: 0, maxReplicas: 1 }
    }
  }
  dependsOn: [appAcrPull, pgEndpointDns, pgDnsLink]
}

// ------------------------------------------------------------------------- web app registration

resource webApp 'Microsoft.Graph/applications@v1.0' = {
  uniqueName: '${prefix}-web'
  displayName: 'Postgres OBO Demo (${prefix})'
  signInAudience: 'AzureADMyOrg'
  identifierUris: [webUri]
  api: {
    requestedAccessTokenVersion: 2
    oauth2PermissionScopes: [
      {
        id: webScopeId
        value: 'access_as_user'
        type: 'User'
        isEnabled: true
        adminConsentDisplayName: 'Access the Postgres OBO demo'
        adminConsentDescription: 'Lets the demo app act on behalf of the signed-in user.'
        userConsentDisplayName: 'Access the Postgres OBO demo'
        userConsentDescription: 'Lets the demo app act on your behalf.'
      }
    ]
  }
  web: {
    redirectUris: ['${appUrl}/auth/callback']
  }
  requiredResourceAccess: [
    {
      resourceAppId: ossrdbmsAppId
      resourceAccess: [{ id: ossrdbmsUserImpersonation, type: 'Scope' }]
    }
    {
      resourceAppId: graphAppId
      resourceAccess: [
        { id: graphScopeIds.openid, type: 'Scope' }
        { id: graphScopeIds.profile, type: 'Scope' }
        { id: graphScopeIds.offline_access, type: 'Scope' }
      ]
    }
  ]
}

// The app's credential is the container app's managed identity: Entra trusts a token the identity
// gets for api://AzureADTokenExchange as the app's client assertion. No client secret exists.
resource webAppCredential 'Microsoft.Graph/applications/federatedIdentityCredentials@v1.0' = {
  name: '${webApp.uniqueName}/container-app'
  audiences: ['api://AzureADTokenExchange']
  issuer: '${environment().authentication.loginEndpoint}${tenantId}/v2.0'
  subject: appIdentity.properties.principalId
  description: 'The container app\'s user-assigned managed identity id-${prefix}-app'
}

resource webSp 'Microsoft.Graph/servicePrincipals@v1.0' = {
  appId: webApp.appId
}

resource ossrdbmsSp 'Microsoft.Graph/servicePrincipals@v1.0' existing = {
  appId: ossrdbmsAppId
}

resource graphSp 'Microsoft.Graph/servicePrincipals@v1.0' existing = {
  appId: graphAppId
}

// Admin consent for all users, so nobody is prompted.
resource grantWebToPostgres 'Microsoft.Graph/oauth2PermissionGrants@v1.0' = {
  clientId: webSp.id
  resourceId: ossrdbmsSp.id
  consentType: 'AllPrincipals'
  scope: 'user_impersonation'
}

resource grantWebToItself 'Microsoft.Graph/oauth2PermissionGrants@v1.0' = {
  clientId: webSp.id
  resourceId: webSp.id
  consentType: 'AllPrincipals'
  scope: 'access_as_user'
}

resource grantWebToGraph 'Microsoft.Graph/oauth2PermissionGrants@v1.0' = {
  clientId: webSp.id
  resourceId: graphSp.id
  consentType: 'AllPrincipals'
  scope: 'openid profile offline_access'
}

// ------------------------------------------------------------------------- outputs (no secrets)

output tenantId string = tenantId
output serverName string = pg.name
output serverFqdn string = pg.properties.fullyQualifiedDomainName
output database string = demoDb.name
output adminGroupName string = adminGroup.displayName
output adminGroupId string = adminGroup.id
output readerGroupName string = readerGroup.displayName
output readerGroupId string = readerGroup.id
output appIdentityName string = appIdentity.name
output appIdentityPrincipalId string = appIdentity.properties.principalId
output appIdentityClientId string = appIdentity.properties.clientId
output ciIdentityName string = empty(githubSubject) ? '' : ciIdentity!.name
output ciIdentityPrincipalId string = empty(githubSubject) ? '' : ciIdentity!.properties.principalId
output ciIdentityClientId string = empty(githubSubject) ? '' : ciIdentity!.properties.clientId
output registry string = acr.properties.loginServer
output registryName string = acr.name
output webAppClientId string = webApp.appId
output appUrl string = appUrl
