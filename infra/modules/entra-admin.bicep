// An Entra administrator of a PostgreSQL flexible server. A module only because the resource's
// name must be the principal's object ID, which (for a group created in the same deployment) is
// known only at run time.
param serverName string
param objectId string
param principalName string
@allowed(['User', 'Group', 'ServicePrincipal'])
param principalType string

resource pg 'Microsoft.DBforPostgreSQL/flexibleServers@2026-10-01' existing = {
  name: serverName
}

resource admin 'Microsoft.DBforPostgreSQL/flexibleServers/administrators@2026-10-01' = {
  parent: pg
  name: objectId
  properties: {
    principalName: principalName
    principalType: principalType
    tenantId: tenant().tenantId
  }
}
