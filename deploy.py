#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = ["psycopg[binary]>=3.2", "azure-identity>=1.25"]
# [tool.uv]
# exclude-newer = "3 days"
# ///
"""Deploy and check the Postgres + Entra reference.

    ./deploy.py up        Azure resources + Entra objects, the app image, then `sql`
    ./deploy.py sql       create the login roles and the demo schema (as an Entra administrator)
    ./deploy.py verify    sign in as you, as the readers group, and call the service
    ./deploy.py github    set the repository variables the CI workflow reads (not secrets)
    ./deploy.py status    server, administrators, firewall, roles
    ./deploy.py down      delete the resource group AND the tenant-level Entra objects

Every sign-in uses your Azure CLI session (`az login`). Nothing here creates or stores a secret.
Configuration: config.env (copy config.example.env), overridden by environment variables.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import psycopg
from azure.identity import AzureCliCredential
from psycopg import sql

ROOT = Path(__file__).resolve().parent
DEPLOYMENT = "postgres-entra"
POSTGRES_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"
WHO_SQL = ("select current_user, session_user, "
           "pg_has_role(current_user, 'azure_pg_admin', 'member') as is_admin")


def log(msg: str) -> None:
    print(f"==> {msg}", flush=True)


def load_config() -> dict[str, str]:
    cfg: dict[str, str] = {}
    path = ROOT / "config.env"
    for line in (path.read_text() if path.exists() else "").splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    cfg.update({k: v for k, v in os.environ.items() if k in cfg})
    cfg.setdefault("LOCATION", "centralus")
    cfg.setdefault("RESOURCE_GROUP", "rg-cus-postgres-entra")
    cfg.setdefault("PREFIX", "pgdemo")
    cfg.setdefault("GITHUB_ENVIRONMENT", "postgres-demo")
    return cfg


def run(args: list[str], *, capture: bool = True, check: bool = True) -> str:
    r = subprocess.run(args, capture_output=capture, text=True, check=False)
    if check and r.returncode != 0:
        sys.exit(f"command failed ({r.returncode}): {' '.join(args[:4])} ...\n{(r.stderr or '').strip()[-2000:]}")
    return (r.stdout or "").strip()


def az_json(args: list[str], check: bool = True):
    out = run(["az", *args, "-o", "json"], check=check)
    return json.loads(out) if out else None


def me() -> dict:
    return az_json(["ad", "signed-in-user", "show", "--query", "{id:id, upn:userPrincipalName}"])


def client_ip(cfg: dict[str, str]) -> str:
    if cfg.get("CLIENT_IP"):
        return cfg["CLIENT_IP"]
    with urllib.request.urlopen("https://api.ipify.org", timeout=10) as r:
        return r.read().decode().strip()


def github_subject(cfg: dict[str, str]) -> str:
    """The OIDC subject GitHub puts in this repository's tokens for the CI environment. Repositories
    can use a custom subject format, so ask GitHub instead of assuming repo:<owner>/<repo>:..."""
    repo = cfg.get("GITHUB_REPO", "")
    if not repo:
        return ""
    custom = json.loads(run(["gh", "api", f"repos/{repo}/actions/oidc/customization/sub"]))
    prefix = custom.get("sub_claim_prefix") or f"repo:{repo}"
    return f"{prefix}:environment:{cfg['GITHUB_ENVIRONMENT']}"


def outputs(cfg: dict[str, str]) -> dict[str, str]:
    o = az_json(["deployment", "group", "show", "-g", cfg["RESOURCE_GROUP"], "-n", DEPLOYMENT,
                 "--query", "properties.outputs"], check=False)
    if not o:
        sys.exit("no deployment found; run `./deploy.py up` first")
    return {k: v["value"] for k, v in o.items()}


def current_image(cfg: dict[str, str], prefix: str) -> str:
    return run(["az", "containerapp", "show", "-g", cfg["RESOURCE_GROUP"], "-n", f"ca-{prefix}-web",
                "--query", "properties.template.containers[0].image", "-o", "tsv"], check=False)


def deploy_bicep(cfg: dict[str, str], person: dict, image: str) -> dict[str, str]:
    members = json.dumps([person["id"]])
    params = [f"prefix={cfg['PREFIX']}", f"clientIp={client_ip(cfg)}", f"adminMemberIds={members}",
              f"readerMemberIds={members}", f"githubSubject={github_subject(cfg)}", f"appImage={image}"]
    log(f"deploying infra/main.bicep to {cfg['RESOURCE_GROUP']} ({'with' if image else 'without'} the container app)")
    run(["az", "deployment", "group", "create", "-g", cfg["RESOURCE_GROUP"], "-n", DEPLOYMENT,
         "-f", str(ROOT / "infra" / "main.bicep"), "-p", *params, "-o", "none"], capture=False)
    return outputs(cfg)


def build_image(o: dict[str, str]) -> str:
    tag = time.strftime("%Y%m%d%H%M%S")
    log(f"building the app image in {o['registryName']} (az acr build: no local Docker needed)")
    run(["az", "acr", "build", "-r", o["registryName"], "-t", f"web:{tag}", str(ROOT / "app"), "-o", "none"],
        capture=False)
    return f"{o['registry']}/web:{tag}"


def up(cfg: dict[str, str], rebuild: bool) -> None:
    person = me()
    run(["az", "group", "create", "-n", cfg["RESOURCE_GROUP"], "-l", cfg["LOCATION"], "-o", "none"])
    image = current_image(cfg, cfg["PREFIX"])
    o = deploy_bicep(cfg, person, image)
    if rebuild or not image:
        o = deploy_bicep(cfg, person, build_image(o))
    sql_step(cfg, o)
    log(f"done. App: {o['appUrl']}  (sign in; the service view is {o['appUrl']}/service)")


# --------------------------------------------------------------------------- Postgres


def token() -> str:
    """A Postgres token for the signed-in Azure CLI user. Never printed."""
    return AzureCliCredential().get_token(POSTGRES_SCOPE).token


def claims(tok: str) -> dict:
    p = tok.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))


def connect(o: dict[str, str], user: str, dbname: str, password: str | None = None) -> psycopg.Connection:
    return psycopg.connect(host=o["serverFqdn"], dbname=dbname, user=user, password=password or token(),
                           sslmode="require", connect_timeout=15, autocommit=True,
                           application_name="deploy.py")


def run_sql_file(conn: psycopg.Connection, name: str, values: dict[str, sql.Composable]) -> None:
    text = (ROOT / "sql" / name).read_text()
    log(f"running sql/{name} in {conn.info.dbname} as {conn.info.user}")
    conn.execute(sql.SQL(text).format(**values))


def sql_step(cfg: dict[str, str], o: dict[str, str] | None = None) -> None:
    o = o or outputs(cfg)
    person = me()
    readers_id = o["readerGroupId"]
    principals = {
        "app_name": sql.Literal(o["appIdentityName"]), "app_oid": sql.Literal(o["appIdentityPrincipalId"]),
        "ci_name": sql.Literal(o["ciIdentityName"]), "ci_oid": sql.Literal(o["ciIdentityPrincipalId"]),
        "person_name": sql.Literal(person["upn"]), "person_oid": sql.Literal(person["id"]),
        "readers_name": sql.Literal(o["readerGroupName"]), "readers_oid": sql.Literal(readers_id),
    }
    roles = {"app_role": sql.Identifier(o["appIdentityName"]), "person_role": sql.Identifier(person["upn"]),
             "readers_role": sql.Identifier(o["readerGroupName"]), "ci_role": sql.Identifier(o["ciIdentityName"] or "-")}
    # The admin is a group: members sign in with the GROUP's name and their own token. Entra group
    # membership can take a few minutes to reach a new group's first sign-in, so retry briefly.
    for attempt in range(10):
        try:
            with connect(o, o["adminGroupName"], "postgres") as conn:
                run_sql_file(conn, "01_principals.sql", principals)
            break
        except psycopg.OperationalError as e:
            if attempt == 9:
                raise
            log(f"admin sign-in failed ({str(e).strip().splitlines()[-1][:160]}); retrying in 30 s")
            time.sleep(30)
    with connect(o, o["adminGroupName"], o["database"]) as conn:
        run_sql_file(conn, "02_demo.sql", roles)
        if o["ciIdentityName"]:
            run_sql_file(conn, "03_ci.sql", roles)


def show(title: str, fn) -> None:
    try:
        print(f"  {title}: {fn()}")
    except psycopg.Error as e:
        print(f"  {title}: REJECTED - {str(e).strip().splitlines()[0][:200]}")


def verify(cfg: dict[str, str]) -> None:
    o = outputs(cfg)
    person = me()
    tok = token()
    c = claims(tok)
    log(f"token: aud={c['aud']} ver={c.get('ver')} upn={c.get('upn')} lifetime={c['exp'] - c['iat']} s")

    def who(user: str, password: str | None = None) -> str:
        with connect(o, user, o["database"], password) as conn:
            u, s, admin = conn.execute(WHO_SQL).fetchone()
            n = conn.execute("select count(*) from notes").fetchone()[0]
            return f"current_user={u} session_user={s} admin={admin} notes_visible={n}"

    log("signing in to Postgres")
    show(f"as yourself ({person['upn']})", lambda: who(person["upn"], tok))
    show(f"as the readers group ({o['readerGroupName']})", lambda: who(o["readerGroupName"], tok))
    show("as yourself, with a token for another resource (expect REJECTED)",
         lambda: who(person["upn"], AzureCliCredential().get_token("https://management.azure.com/.default").token))
    show("as yourself, with the managed identity's role name (expect REJECTED)",
         lambda: who(o["appIdentityName"], tok))

    log(f"calling the service ({o['appUrl']}/service), which signs in as {o['appIdentityName']}")
    try:
        with urllib.request.urlopen(o["appUrl"] + "/service", timeout=120) as r:
            print("  " + r.read().decode())
    except (urllib.error.URLError, TimeoutError) as e:  # first call after scale-to-zero is slow
        print(f"  service call failed: {e}")


def status(cfg: dict[str, str]) -> None:
    o = outputs(cfg)
    rg, name = cfg["RESOURCE_GROUP"], o["serverName"]
    print(json.dumps(az_json(["postgres", "flexible-server", "show", "-g", rg, "-n", name, "--query",
                              "{state:state, version:version, sku:sku.name, auth:authConfig, fqdn:fullyQualifiedDomainName}"]), indent=2))
    print("administrators:", [a["principalName"] for a in az_json(
        ["postgres", "flexible-server", "microsoft-entra-admin", "list", "-g", rg, "-s", name])])
    print("firewall:", [f"{r['name']} {r['startIpAddress']}" for r in az_json(
        ["postgres", "flexible-server", "firewall-rule", "list", "-g", rg, "-s", name])])
    with connect(o, o["adminGroupName"], "postgres") as conn:
        for r in conn.execute("select rolname, principaltype, isadmin, ismfa from pgaadauth_list_principals(false)"):
            print("role:", r)


def github(cfg: dict[str, str]) -> None:
    """Settings for .github/workflows/connect.yml.

    None of them is a credential. The tenant and subscription IDs are environment secrets only so
    that GitHub masks them: azure/login prints its inputs, and run logs are public on a public
    repository. Variables are never masked.
    """
    repo = cfg.get("GITHUB_REPO") or sys.exit("set GITHUB_REPO in config.env")
    env = cfg["GITHUB_ENVIRONMENT"]
    o = outputs(cfg)
    variables = {"AZURE_CLIENT_ID": o["ciIdentityClientId"],
                 "PG_RESOURCE_GROUP": cfg["RESOURCE_GROUP"], "PG_SERVER": o["serverName"],
                 "PG_HOST": o["serverFqdn"], "PG_DATABASE": o["database"], "PG_USER": o["ciIdentityName"]}
    masked = {"AZURE_TENANT_ID": o["tenantId"],
              "AZURE_SUBSCRIPTION_ID": run(["az", "account", "show", "--query", "id", "-o", "tsv"])}
    run(["gh", "api", "-X", "PUT", f"repos/{repo}/environments/{env}"])
    for k, v in variables.items():
        run(["gh", "variable", "set", k, "-R", repo, "-b", v])
        print(f"  {k}={v}")
    for k, v in masked.items():
        run(["gh", "secret", "set", k, "-R", repo, "--env", env, "-b", v])
        print(f"  {k} (secret in environment {env})")


def down(cfg: dict[str, str], yes: bool) -> None:
    prefix, rg = cfg["PREFIX"], cfg["RESOURCE_GROUP"]
    targets = [f"resource group {rg}", f"app registration {prefix}-web",
               f"groups {prefix}-admins, {prefix}-readers", f"custom role 'PostgreSQL firewall rule operator ({prefix}, {rg})'"]
    if not yes and input(f"Delete {'; '.join(targets)}? [y/N] ").lower() != "y":
        return
    for path in (f"applications(uniqueName='{prefix}-web')", f"groups(uniqueName='{prefix}-admins')",
                 f"groups(uniqueName='{prefix}-readers')"):
        log(f"deleting {path}")
        run(["az", "rest", "--method", "delete", "--url", f"https://graph.microsoft.com/v1.0/{path}"], check=False)
    scope = f"/subscriptions/{run(['az', 'account', 'show', '--query', 'id', '-o', 'tsv'])}/resourceGroups/{rg}"
    # The assignment is on the server, not the resource group, so `-g` alone wouldn't list it.
    # A role with an assignment left can't be deleted, and it outlives the resource group.
    for a in az_json(["role", "assignment", "list", "--all", "--query", "[?roleDefinitionName!=null]"], check=False) or []:
        if a["roleDefinitionName"].startswith("PostgreSQL firewall rule operator") and \
                a["scope"].lower().startswith(scope.lower()):
            log(f"deleting role assignment on {a['scope'].rsplit('/', 1)[-1]}")
            run(["az", "role", "assignment", "delete", "--ids", a["id"]])
    for d in az_json(["role", "definition", "list", "--custom-role-only", "true", "--scope", scope], check=False) or []:
        if d["roleName"].startswith("PostgreSQL firewall rule operator"):
            log(f"deleting custom role {d['roleName']}")
            run(["az", "role", "definition", "delete", "--name", d["name"], "--scope", scope])
    log(f"deleting resource group {rg} (runs in the background)")
    run(["az", "group", "delete", "-n", rg, "--yes", "--no-wait"])


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    cfg = load_config()
    match cmd:
        case "up":
            up(cfg, rebuild="--rebuild" in sys.argv)
        case "sql":
            sql_step(cfg)
        case "verify":
            verify(cfg)
        case "status":
            status(cfg)
        case "github":
            github(cfg)
        case "down":
            down(cfg, yes="--yes" in sys.argv)
        case _:
            print(__doc__)


if __name__ == "__main__":
    main()
