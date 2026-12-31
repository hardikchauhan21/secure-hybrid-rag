# Single sign-on (OpenID Connect)

Employees can sign in with the company's identity provider (IdP) instead of a copilot password. **Their groups at
the IdP decide what they can read.** Each mapped group grants departments, a role or a clearance, and the grants are
applied again at every sign-in. Someone in no mapped group gets no account.

**Tested live against Keycloak 26.4**, in the Docker stack (`make up-sso`, then `make sso-test`: 33 / 33 checks) and
in Chromium. CI repeats the Docker check on every push. The flow is standard OpenID Connect, so Okta, Microsoft Entra ID and other providers should work, but
they have **not been tested**; see [other identity providers](#other-identity-providers).

<img src="screenshots/sso_login.png" alt="Login page with a Sign in with Keycloak button" width="480">

## Try it with Keycloak

```bash
make up-sso      # the Docker stack plus Keycloak with a demo realm (docker-compose.sso.yml)
make sso-test    # signs each demo user in through Keycloak's real login form and checks what they can read
```

Open http://localhost:8080, choose **Sign in with Keycloak** and sign in as one of these users (password
`demo1234`). The Keycloak admin console is at http://localhost:8180 (`admin` / `admin`).

| Keycloak user | groups at the IdP | access in the copilot | "What was Q3 2026 revenue?" |
|---|---|---|---|
| `alice` | finance, managers, clearance-confidential | manager · finance · confidential | answered |
| `carol` | engineering | employee · engineering · internal | not found (RBAC) |
| `frank` | legal, clearance-confidential | employee · legal · confidential | not found (RBAC) |
| `ada` | copilot-admins | admin · all departments · restricted | answered |
| `mallory` | contractors (not mapped) | sign-in refused | – |

Move a user to another group in the Keycloak console and sign in again: the copilot follows. `make sso-test` also
signs out at both ends, checks that the next sign-in asks for the password again, and checks the audit trail
([latest results](../backend/eval/results/sso_live/sso_live_test.md)).

The demo realm (`deploy/keycloak/helix-realm.json`) and `docker-compose.sso.yml` contain demo passwords and a demo
client secret, and they run Keycloak in development mode over plain http. They are for trying SSO out, not for
deployment.

## How a sign-in works

```mermaid
sequenceDiagram
    autonumber
    actor B as Browser
    participant A as Copilot API
    participant I as Identity provider
    B->>A: GET /api/auth/oidc/login
    A-->>B: 302 to the IdP (state, nonce, PKCE challenge)<br/>+ signed transaction cookie (10 min, SameSite=Lax)
    B->>I: sign in
    I-->>B: 302 /api/auth/oidc/callback?code&state&iss
    B->>A: callback + transaction cookie
    A->>A: check state and iss against the transaction
    A->>I: exchange the code (client secret + PKCE verifier)
    I-->>A: ID token (+ access token)
    A->>I: JWKS (cached), userinfo if the ID token has no groups
    A->>A: verify the ID token, map groups to access,<br/>find or create the account (issuer + subject)
    A-->>B: 303 / + session cookie (httpOnly, SameSite=Strict)
```

1. **Sign in with …** opens `GET /api/auth/oidc/login`. The API creates a random `state`, `nonce` and PKCE verifier,
   keeps them in a short-lived signed cookie and redirects to the IdP (authorization code flow with PKCE S256). That
   cookie is `SameSite=Lax`, because the IdP's redirect back is a cross-site navigation; the session cookie stays
   `Strict`.
2. The user signs in at the IdP, which redirects to `/api/auth/oidc/callback`.
3. The API checks `state` and the IdP's `iss` parameter, exchanges the code, and verifies the ID token
   ([what is checked](#what-is-checked)).
4. Groups are read from the ID token, or from the userinfo endpoint if the token has none. They are mapped to access,
   the account is found or created, and the normal session cookie is issued.
5. A failure redirects to `/?sso_error=<code>`. The login page shows a fixed message for each code. The IdP's own
   error text is never shown to the user; it goes to the audit log (`sso_login_failed`).

## Configuration

SSO is off unless `OIDC_ISSUER` is set. All settings are environment variables (or `.env`):

| Variable | Default | Meaning |
|---|---|---|
| `OIDC_ISSUER` | – | The issuer exactly as it appears in ID tokens, e.g. `https://idp.example.com/realms/helix` |
| `OIDC_CLIENT_ID` | – | The client registered for the copilot at the IdP |
| `OIDC_CLIENT_SECRET` | – | Its secret. Unset means a public client (PKCE only) |
| `OIDC_REDIRECT_URI` | – | `https://<copilot host>/api/auth/oidc/callback`, registered at the IdP |
| `OIDC_GROUP_MAPPING` | – | JSON object, IdP group → grant ([below](#group-mapping)). Required |
| `OIDC_GROUPS_CLAIM` | `groups` | The claim with the groups. A dotted path also works: `realm_access.roles` |
| `OIDC_DEFAULT_CLEARANCE` | `internal` | Clearance when no mapped group grants one |
| `OIDC_SCOPES` | `openid email profile` | Must include `openid`. Some IdPs also need `groups` |
| `OIDC_DISCOVERY_URL` | `<issuer>/.well-known/openid-configuration` | Set it when the API reaches the IdP at another address than browsers do (as in Docker Compose) |
| `OIDC_PROVIDER_NAME` | `SSO` | The button reads "Sign in with *name*" |
| `OIDC_LINK_BY_EMAIL` | `false` | Link to an existing password account with the same email ([accounts](#accounts)) |
| `OIDC_REQUIRE_VERIFIED_EMAIL` | `true` | Create accounts only for emails the IdP marks as verified |
| `OIDC_ALLOWED_EMAIL_DOMAINS` | `[]` | JSON list. When set, only these domains can get a new or linked account |
| `OIDC_POST_LOGOUT_REDIRECT_URI` | the redirect URI's origin + `/` | Where the IdP sends users after sign-out. Register it at the IdP |
| `OIDC_ALLOW_HTTP` | `false` | Development only: an IdP or redirect URI without TLS (localhost never needs it) |
| `PASSWORD_LOGIN` | `enabled` | `enabled`, `admins_only` or `disabled` ([password sign-in](#password-sign-in)) |
| `SSO_RATE_LIMIT_PER_MINUTE` | `300` | Callbacks per client IP and minute (an office behind one NAT address signs in together) |

The app refuses to start with an incomplete or unsafe configuration and says why: a missing client ID or redirect
URI, an empty mapping, a mapping to an unknown department, scopes without `openid`, an http URL for a host other than
localhost without `OIDC_ALLOW_HTTP`, `OIDC_ALLOW_HTTP` with `APP_ENV=production`, or `PASSWORD_LOGIN` other than
`enabled` while SSO is off.

## Group mapping

```json
{
  "finance":                {"departments": ["finance"]},
  "managers":               {"role": "manager"},
  "clearance-confidential": {"clearance": "confidential"},
  "copilot-admins":         {"role": "admin", "clearance": "restricted"}
}
```

- **Fail closed.** A user in no mapped group can't sign in. No account is created, and if they already have one, its
  access drops to employee · no departments · public and all of their sessions are revoked.
- **Grants add up.** Departments from all mapped groups are combined, and the highest role (employee < manager <
  dpo < admin) and highest clearance win.
  With no clearance granted, `OIDC_DEFAULT_CLEARANCE` applies. As with password accounts, everyone can also read
  company-wide documents, and admins can read every department.
- **Names match exactly.** `finance` doesn't match `/finance` or `Finance`. Keycloak sends group paths (`/finance`)
  unless the mapper's *Full group path* is off, as it is in the demo realm. Entra ID sends group object IDs, so the
  mapping keys are GUIDs there.
- **The IdP is the source of truth.** Access is applied again at every sign-in, so a change made by hand in the
  copilot is overwritten at the user's next sign-in. An `sso_access_changed` audit event records the before and
  after.

## Accounts

- **An account is tied to the IdP's issuer and subject (`sub`), never to an email address.** If the IdP later gives
  an address to someone else, that person gets a new account, not the old one (the "nOAuth" kind of account
  takeover).
- **The first sign-in creates the account** from the IdP's email and name. SSO accounts have no password.
- **Existing password accounts are not taken over.** A first sign-in with the email of an existing account is
  refused, unless `OIDC_LINK_BY_EMAIL=true`. Even then, linking needs an email the IdP marks as verified (always,
  whatever `OIDC_REQUIRE_VERIFIED_EMAIL` says), an active account, and no other identity from the same IdP already on
  it. After linking, the account's access comes from the IdP's groups.
- `OIDC_ALLOWED_EMAIL_DOMAINS` limits who can get a new or linked account. Use it with any IdP where people outside
  the company can have accounts.
- Name and email are refreshed at every sign-in. The email changes only if it is verified and no other account uses
  it.
- An account disabled in the copilot stays disabled, whatever the IdP says.

Admins see all of this in **Security & Audit → People and access**: each person's access, whether they sign in with
SSO, their groups at their last sign-in, and its date.

![People and access table](screenshots/sso_people.png)

## Password sign-in

`PASSWORD_LOGIN` decides what happens to the password form once SSO is on:

- `enabled` (default): both ways work, as in the demo.
- `admins_only`: SSO for everyone. The password form is folded under *Administrator sign-in with a password* and
  accepts admins only, as break-glass access when the IdP is down. A non-admin's correct password is refused and
  audited (`login_denied`).
- `disabled`: SSO only.

## Signing out

Signing out ends the copilot session and revokes all of the user's tokens. For an SSO session, the browser is then
sent to the IdP's `end_session_endpoint` with `client_id` and `post_logout_redirect_uri`, so the IdP session ends
too and the next sign-in asks for the password again. Keycloak asks the user to confirm, because the copilot doesn't
keep the ID token to send as `id_token_hint`.

## What is checked

- **The ID token's signature** against the IdP's published keys (JWKS), with an asymmetric algorithm (RS, PS, ES or
  EdDSA) that the IdP lists. `none` and HMAC algorithms are refused, so a token "signed" with the public key as an
  HMAC secret fails.
- **Its claims:** `iss`, `aud`, `azp` (when present or when there are several audiences), `exp` and `iat` (with 60 s
  of clock leeway), `nonce` and `sub`.
- **The flow:** `state` (login CSRF), the PKCE verifier (a stolen code is useless), a transaction cookie that is
  signed, expires after 10 minutes and is deleted after use, plus codes the IdP accepts once (replay), and the `iss`
  parameter (RFC 9207) and the discovery document's issuer (IdP mix-up). The userinfo response must name the same `sub` as the ID token.
- **The IdP's responses:** at most 1 MB, a 10 s timeout, and https endpoints only (unless `OIDC_ALLOW_HTTP`).
  Discovery and keys are cached for an hour. A token with an unknown key ID refetches the keys at most once a
  minute, so key rotation works and forged key IDs can't trigger a fetch storm.
- **A hung IdP can't tie up the API.** After a connection failure or timeout, calls to the IdP fail at once for
  15 s instead of each waiting out the timeout on one of the API's worker threads. Password sign-in (for example
  the break-glass admin login) and open sessions keep working.

`backend/tests/test_sso.py` has 54 tests against a fake IdP with real RSA and EC keys, including forged tokens
(`alg: none`, HS256 signed with the public key, an attacker's key under the IdP's key ID), replayed callbacks, IdP
mix-up, login CSRF, expired transactions, key rotation, account takeover attempts and half-finished sign-ins.

## Other identity providers

Not tested. These notes describe each provider's documented behaviour.

- **Okta.** Use the issuer of the authorization server you sign in with: `https://<okta domain>/oauth2/default` for
  the default custom one, or `https://<okta domain>`. Add a `groups` claim to the ID token, with a filter for the
  groups the copilot uses, and map those names.
- **Microsoft Entra ID.** Issuer `https://login.microsoftonline.com/<tenant id>/v2.0`. Add a groups claim to the app
  registration (Token configuration). It carries group object IDs, so the mapping keys are GUIDs. Emit only
  *groups assigned to the application*: a user in more than 200 groups otherwise gets no `groups` claim at all
  (group overage), and the copilot refuses the sign-in with a hint in the audit log. The ID token must carry an
  `email` claim (add it as an optional claim if it is missing). Entra ID sends no `email_verified`, so set
  `OIDC_REQUIRE_VERIFIED_EMAIL=false` together with `OIDC_ALLOWED_EMAIL_DOMAINS`. Linking by email then can't work,
  because it always needs a verified email.
- **Google.** Google's ID tokens carry no group memberships, so group mapping refuses every sign-in. Connect Google
  through a broker that adds groups, such as Keycloak's identity brokering.

## Limitations

- **Changes at the IdP apply at the next sign-in.** There is no back-channel logout and no SCIM provisioning yet. A
  session that is already open keeps its access until the user signs out or the session expires
  (`ACCESS_TOKEN_MINUTES`, 60 by default). Signing in again anywhere applies the new access to all of the user's
  sessions at once, because the user is re-read from the database on every request.
- **OpenID Connect only, one IdP at a time.** No SAML.
- **The IdP's sign-in page is outside the copilot's rate limits.** Brute-force protection there belongs to the IdP
  (it is on in the demo realm).
- **Only Keycloak has been tested live.**
