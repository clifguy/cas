# SAGE REST API

Notes for building a client against a SAGE deployment. This file carries only
what a schema document cannot state: facts about the deployment you are
targeting and about how access to it is provisioned, rather than facts about
the API.

**Start with the schema document.** Every deployment publishes its own,
unauthenticated:

```
GET https://sage.<base-domain>/openapi.json
```

It is generated from the routes that deployment is actually running, so it is
accurate for that deployment specifically. It carries the operation inventory,
the request and response schemas, the error codes each operation returns, the
architectural invariants, the two-phase file-transfer handshake, and the bearer
scheme the deployment accepts. Point a code generator at it. Nothing in this
file repeats it, and nothing here is needed in order to read it.

- **Base URL:** `https://sage.<base-domain>` — supplied by the deployment's
  operator. The first deployment is `https://sage.resurrection.church`, used as the worked
  example throughout.
- The rendered explorers (`/docs`, `/redoc`) do require a token. The schema
  document itself does not.

## Choosing an edge type

Before offering a relationship, call `GET /sage_vaults/{vault_id}/edge-types`
(operation `list_edge_types`) on the deployment and vault that will receive
the write. The schema tells you how to make the call. Only that vault can
tell you which names it accepts. For example, a workflow may use `covers`
in one vault and have no such relationship in another. Refresh discovery
when the vault changes. Offer only entries with `writable: true` for new
writes. Use `resolution_policy` to determine the required anchors. For
`retracts`, supply `source_valid_from_version` and `retracted_edge_id`
even though the policy is `none`.
See [Edge vocabulary](edge-vocabulary.md) for refusals and replacement.

## There is more than one deployment

The schema document tells you to resolve the tenant, endpoints, and scope
string from the deployment's own discovery documents at runtime. The reason it
matters is not in there: SAGE is deployed more than once, each deployment owns
its own domain, Entra tenant, and audience, and the scope string is derived
from the domain — `https://sage.resurrection.church/Sage.Access` on the first one,
something else on the next.

So a client that hardcodes the scope, tenant id, or token endpoint does not
fail visibly. It works against the deployment it was written for and fails
against the second with an opaque `invalid_token`.

---

## 1. Getting access

The schema document states what credential a deployment accepts. It cannot
state whether *you* have been granted one — that is per-principal,
per-deployment provisioning, and it is where integrations actually stall.

### 1.1 Read this before you build

**Headless service-to-service authentication is supported, but it is a
per-deployment capability — check the deployment you are targeting.**

`Sage.ReadWrite` is declared with `allowedMemberTypes: ["User", "Application"]`, so
the role can be assigned to a service principal and the OAuth
**client-credentials grant can produce an accepted token**. Ask the deployment's
own authorization-server metadata rather than assuming:

```
GET https://sage.<base-domain>/.well-known/oauth-authorization-server
```

A deployment that offers the machine path advertises it:

```
grant_types_supported: ["authorization_code", "client_credentials"]
```

| You are building | Supported |
|---|---|
| A tool a developer runs, signing in once interactively | Yes |
| A daemon, cron job, CI step, or backend service | Yes, once granted (below) |

Two things gate the second row, and neither is a code change on your side:

1. **The deployment must be bootstrapped at a version whose registration script
   declares the `Application` member type.** Every deployment is provisioned
   from the same script, but an older deployment keeps whatever its last
   bootstrap wrote until it is re-run. If `grant_types_supported` omits
   `client_credentials`, this deployment is not there yet — ask its operator.
2. **Your service principal must be granted the `Sage.ReadWrite` app role.**
   The role admits reads and writes in every vault, maintenance operations
   included; there is no read-only role to ask for instead.
   Admitting application principals to the role does not assign it to anyone.
   This is a per-principal, per-deployment grant, exactly like the group
   membership an interactive user needs (§1.3). Without it, the
   client-credentials token request itself is refused.

Design against the advertised metadata, not against this paragraph: a client
that reads `grant_types_supported` and falls back to the interactive flow when
the machine grant is absent works against every deployment, at any bootstrap
version.

### 1.2 Two things the metadata will not warn you about

The authorization server is Entra, and the discovery documents the schema
document points you at describe the flow completely. Two details are easy to
get wrong anyway:

- **Use the advertised scope string verbatim.** The resource advertises
  `scopes_supported` in the resource-qualified form — on the first deployment,
  `["https://sage.resurrection.church/Sage.Access", "offline_access"]`. That form is
  required; a bare `Sage.Access` leaves Entra unable to bind the scope.
- **Dynamic client registration is open at `POST /register`**, so a public
  client can self-register rather than waiting on the operator. Authorization
  code + PKCE (S256) is the interactive path.

### 1.3 Registration succeeds and access still fails

Access is provisioned by membership in a single group per deployment
(`cas-sage-users` by default). The SAGE application sets
`appRoleAssignmentRequired: true`, and the group is assigned to its `Sage.ReadWrite`
role. So Entra issues a token for the SAGE audience only to a member,
whichever client asks for it: the CAS web client, the MCP connector, Azure CLI
(`az account get-access-token`), or your own application. Because each
deployment lives in its own Entra tenant, **access to one deployment grants
nothing on another** — you need a separate assignment for each.

Registration, and even the start of sign-in, will therefore appear to work for a
principal that has no access: you get a client and you see a login page. The
refusal comes at token issuance, as `AADSTS50105` (the signed-in user is not
assigned to the application). **That error means you need a group assignment,
not a code fix.** Ask the SAGE operator.

The same holds for the machine path in §1.1. An application acting as itself
gets a token only once its service principal holds the `Sage.ReadWrite` app role;
without that, the client-credentials request is refused.

`Sage.ReadWrite` was formerly named `Sage.Reader`. A deployment that has not
finished the rename may still issue the old name. Your client does not need to
care: request `/.default` and present the token you are given, and do not test
its `roles` claim. The deployment's `/openapi.json` lists the names it accepts.

The `Sage.Access` scope is admin-consent-only. Use the deployment's own
registered clients (the web client, the MCP connector via `POST /register`, or
Azure CLI). A third-party application cannot be granted delegated access by a
user's own consent; it needs the operator to consent it for the tenant.

---

### 1.4 When a vault cannot be served

`GET /sage_vaults` lists the vaults being served in `vaults`, and those that
exist but cannot be served in `unavailable_vaults`, each with a `reason` code.
`inventory_complete` is false when the server could not read which vaults exist.
A request naming a vault that was skipped when the server started is refused as
`vault_unavailable` (503), with the same code in `detail.reason`.

Such a vault needs repair by the SAGE operator. Do not create a replacement.
A vault in neither list, with `inventory_complete` true, is one this server does
not know of. One that another process added after the server started, or removed
and put back while it was being served, stays unlisted until the server restarts.

---

## 2. Maturity

Be aware of where this surface is proven before you depend on it. Coverage is
uneven for structural reasons rather than by accident:

- **SAGE's own agent tooling does not exercise it.** The MCP surface calls the
  internal service layer in process rather than over HTTP, so routine daily
  traffic never reaches the REST adapter at all.
- **The web client exercises the subset it needs** — the read and ingest
  surface behind the browser UI, not the maintenance, migration, or
  access-control operations.
- **Deployment preflight exercises a named set** against the live edge after
  every deploy: vault-scoped reads, document-scoped reads, the filename parser,
  and the unauthenticated schema fetch. Those are proven against a running
  deployment, and the deployment's own preflight report is the current answer
  for which — measured there rather than asserted here.

Everything else is covered by the maintainer's CI suite and expected to work,
but has not been proven against a live deployment. Exercise what you need
before building on it, and report what you find.
