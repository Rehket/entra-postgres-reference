# entra-postgres-reference

Azure Database for PostgreSQL flexible server with Microsoft Entra sign-in only. Nobody has a
database password:

* **Services** sign in as their Azure managed identity. A container app's connection pool gets a
  fresh token for each new connection.
* **People** sign in as their own Entra account: from psql with an Azure CLI token, or through a
  web app that signs in to Postgres on their behalf.
* **CI** signs in as a second managed identity through GitHub's OIDC token and a federated
  credential.

No secret is created anywhere: password sign-in is off, the web app's Entra credential is the
container app's managed identity, and the registry is pulled with that identity too.

The guide, with what we tested and what each option actually did:
<https://rehket.github.io/guides/postgres-entra/>

## Layout

| Path | Contents |
|---|---|
| `infra/main.bicep` | Server (Entra-only, Burstable), virtual network and private endpoint, Container Apps environment and app, registry, the app and CI identities, Log Analytics, the Entra groups and the web app's registration |
| `sql/01_principals.sql` | Login roles for the Entra principals, bound to their object IDs (runs in `postgres`) |
| `sql/02_demo.sql`, `sql/03_ci.sql` | The demo schema, row-level security on `current_user`, and grants through `NOLOGIN` roles |
| `app/` | The container app: the service's pool (`/service`) and the on-behalf-of web app (`/`) |
| `.github/workflows/connect.yml` | GitHub Actions signing in as a managed identity, with a temporary firewall rule |
| `deploy.py` | `up`, `sql`, `verify`, `github`, `status`, `down` |

## Use it

You need the Azure CLI (signed in), [uv](https://docs.astral.sh/uv/), and rights to create a
resource group, a custom role in it, two Entra groups and an app registration with admin consent.

```bash
cp config.example.env config.env   # set GITHUB_REPO for the CI identity, or leave it blank
./deploy.py up                     # infra, image (built in the registry), SQL
./deploy.py verify                 # sign in as you, as the readers group, and call the service
./deploy.py github                 # settings for the CI workflow (IDs; two stored as secrets so logs mask them)
./deploy.py down                   # resource group AND the tenant-level Entra objects
```

`up` makes you the only member of the admin group (the server's only Entra administrator) and of
the readers group, and creates a role for you. The web app's address is printed at the end; its
ingress, like the server's firewall, admits only your current IP.

The server, private endpoint and registry bill while they exist; the container app scales to
zero. `down` removes everything, including the Entra groups and app registration, which
deleting the resource group alone would leave behind.

## License

MIT
