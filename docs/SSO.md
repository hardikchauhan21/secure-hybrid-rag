# Single sign-on (OpenID Connect or SAML 2.0)

Employees can sign in with the company's identity provider (IdP) instead of a copilot password. **Their groups at
the IdP decide what they can read.** Each mapped group grants departments, a role or a clearance, and the grants are
applied again at every sign-in. Someone in no mapped group gets no account.

**Tested live against Keycloak 26.4**, in the Docker stack (`make up-sso`, then `make sso-test`: 51 / 51 checks,
including back-channel logout and SCIM deactivation) and in Chromium. CI repeats the Docker check on every push. The flow is standard OpenID Connect, so Okta, Microsoft Entra ID and other providers should work, but
they have **not been tested**; see [other identity providers](#other-identity-providers). For identity providers
where SAML is the norm, the same sign-in works over [SAML 2.0](#saml-20), also tested live against Keycloak.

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

## When the IdP ends a session: back-channel logout

Ending a session at the IdP (an admin signs someone out, the user signs out of another app, "sign out everywhere")
ends the matching copilot sessions at once, without waiting for them to expire. The IdP posts a signed **logout
token** to `/api/auth/oidc/backchannel-logout` (OpenID Connect Back-Channel Logout 1.0); register that URL at the IdP
(in Keycloak: the client's *Backchannel logout URL*, with *session required* on, as in the demo realm).

- **One session or all.** A copilot session started through SSO remembers the IdP's session id (`sid`). A logout
  token with a `sid` ends only the copilot sessions from that IdP session (the laptop, not the phone); one with only
  a `sub` ends every session of the account.
- **Checked like an ID token, and more:** signature against the IdP's keys (no `none` or HMAC), `iss`, `aud`, `azp`,
  `iat` at most 10 minutes old, `exp` if present, the back-channel logout event, `sub` or `sid`, **no `nonce`** (so an
  ID token can never be replayed as a logout token), and a `jti` that is accepted once (replay). Refusals answer 400
  and are audited (`sso_backchannel_logout_rejected`); logouts are audited (`sso_backchannel_logout`).
- An unknown subject is answered 200, as the spec asks, and changes nothing.

## SCIM: the IdP creates and deactivates accounts

With `SCIM_TOKEN` set (a long random secret, given to the IdP as its bearer token), the IdP manages the account
lifecycle at `/scim/v2` (SCIM 2.0, RFC 7643/7644): Okta's and Entra ID's provisioning connectors, or any other SCIM
client. **Deactivating someone at the IdP disables the account and ends all its open sessions on the next request**,
instead of leaving them working until they expire.

| | |
|---|---|
| `GET /scim/v2/Users?filter=userName eq "…"` / `externalId eq "…"` | the lookups IdPs make before creating someone; paging with `startIndex`, `count` |
| `POST /scim/v2/Users` | provision: a new account, or **link** the existing one with that email |
| `GET`, `PUT`, `PATCH /scim/v2/Users/{id}` | read and update name, email, `externalId`, `active`; both PATCH styles: Okta's `{"op": "replace", "value": {"active": false}}` and Entra ID's `{"op": "Replace", "path": "active", "value": "False"}` |
| `DELETE /scim/v2/Users/{id}` | deprovision: disabled, sessions ended, and no longer visible to the IdP. Data is kept: erasing it is the [privacy officer's](PRIVACY.md) decision |
| `GET /scim/v2/Groups?filter=displayName eq "…"` / `externalId eq "…"`, `GET /scim/v2/Groups/{id}` | groups and their members; `excludedAttributes=members` as Okta and Entra ID send it |
| `POST`, `PUT`, `DELETE /scim/v2/Groups[/{id}]` | create, replace (name and the whole member list), delete |
| `PATCH /scim/v2/Groups/{id}` | add, remove or replace members, both styles: Okta's `{"op": "remove", "path": "members[value eq \"id\"]"}` and Entra ID's `{"op": "Remove", "path": "members", "value": [{"value": "id"}]}`; rename |
| `GET /scim/v2/ServiceProviderConfig`, `/ResourceTypes` | discovery |

- **Lifecycle, and with `SCIM_GROUP_ACCESS=true` access too.** SCIM decides who exists and who is active. A
  provisioned account starts as employee · no departments · public and can't use a password. Without
  `SCIM_GROUP_ACCESS`, groups are stored, but access still comes from the groups in the ID token at sign-in.
- **With `SCIM_GROUP_ACCESS=true`, a group change applies at once.** Group names go through the same
  `OIDC_GROUP_MAPPING` as at sign-in, so the two always agree. Adding someone to `finance` gives them the department
  on their next request. Removing them takes it away on the next request, and permissions are read from the
  database on every request, so open sessions don't keep the old access. Taken out of their last mapped group,
  they drop to employee · no departments · public and **every open session ends**, as at sign-in. Renaming or
  deleting a group recomputes every member. Each change is audited (`scim_access_changed`, before and after).
  Members must be accounts the IdP provisioned or linked, so an existing admin can't be pulled in.
- **The IdP sees only its own accounts.** Accounts SCIM didn't provision or link are invisible to it (404), even by
  id. It **can't take over an existing admin** (409), so a compromised or misconfigured IdP can't lock out the
  break-glass admin; `SCIM_MANAGE_ADMINS=true` allows it.
- Emails must be in `OIDC_ALLOWED_EMAIL_DOMAINS` when that is set, and never another account's. Bodies are limited to
  64 KB. A wrong token answers 401 and is audited (`scim_auth_failed`); every change is audited (`scim_user_*`).
- nginx forwards `/scim/` to the backend, so the IdP uses the same public URL as the browser.

## SAML 2.0

With `SAML_IDP_ENTITY_ID` set instead of `OIDC_ISSUER`, people sign in over SAML 2.0 (ADFS, Shibboleth, Okta and
Entra ID SAML apps, Keycloak). Everything after the sign-in is shared with OpenID Connect: groups map through
`OIDC_GROUP_MAPPING`, no mapped group means no access, and email domains, linking by email, SCIM and the audit
work the same. One IdP protocol at a time.

```
SAML_IDP_ENTITY_ID=https://idp.example.com/saml            # the IdP's entityID (the assertions' Issuer)
SAML_IDP_METADATA_URL=https://idp.example.com/saml/metadata # SSO URL and signing certificates, re-read hourly
SAML_SP_ENTITY_ID=https://copilot.example.com/api/auth/saml/metadata
SAML_ACS_URL=https://copilot.example.com/api/auth/saml/acs
SAML_GROUPS_ATTRIBUTE=groups                                # "/finance" and "cn=finance"-style paths: last part
```

Or pin the certificate instead of reading metadata: `SAML_IDP_SSO_URL` and `SAML_IDP_CERTIFICATE` (PEM, several
while the IdP rotates its key). Give the IdP our metadata at `/api/auth/saml/metadata`. `make up-saml` runs the
Keycloak demo over SAML, and `make saml-test` checks it.

**How a SAML sign-in is checked:**

- **Only signed XML is trusted.** The response or the assertion must carry a valid signature from the IdP's
  certificate. That is the configured one, never one sent in the message. Everything is then read from the signed
  element that the signature library returns, so an attacker can't keep a valid signature and slip in another
  assertion (signature wrapping). The response must hold exactly one assertion. SHA-1 signatures are refused.
- **It answers our request.** The assertion's `InResponseTo` must be a request this server sent in the last 10
  minutes, which is single use and shared by every server. Unsolicited (IdP-initiated) responses are refused.
  Issuer, audience, recipient (our ACS URL), validity window (60 s of clock skew) and assertion ID (no replays)
  are checked too.
- **The browser that started it finishes it.** The IdP posts the response from its own site, and browsers don't
  send SameSite cookies on cross-site POSTs. So the checked result waits under a one-time code, and
  `/api/auth/saml/finish` completes the sign-in only in the browser whose signed cookie names that request. That
  stops a login-CSRF attacker from signing a victim into the attacker's account.
- **Safe XML.** No DTDs, entities or network access while parsing; responses are limited to 256 KB.
- **Separate identities.** A SAML account is keyed by `saml:<entityID>` and the NameID. Many IdPs use the same
  string as their OIDC issuer with different subject IDs, and moving between the protocols links by email.

### Our own key pair: signed requests, encrypted assertions, single logout

Give the copilot an RSA key pair and the IdP can check our requests, encrypt what it sends us, and end sessions
in both directions:

```
SAML_SP_PRIVATE_KEY="$(cat sp.key)"      # unencrypted PEM, RSA of at least 2048 bits; keep it in a secret store
SAML_SP_CERTIFICATE="$(cat sp.crt)"      # its certificate, checked to be the same key's at start-up
SAML_REQUIRE_ENCRYPTED_ASSERTIONS=true   # refuse any assertion the IdP didn't encrypt (needs the key)
SAML_IDP_SLO_URL=                        # the IdP's single-logout URL; read from its metadata when unset
SAML_SLO_URL=                            # ours; defaults to the ACS URL with /acs → /slo
```

A self-signed certificate is normal here (`openssl req -x509 -newkey rsa:2048 -nodes -subj /CN=copilot-sp
-keyout sp.key -out sp.crt`). Our metadata then names the certificate for signing and for encryption, sets
`AuthnRequestsSigned="true"` and lists `/api/auth/saml/slo` for the HTTP-Redirect and HTTP-POST bindings. Without
the key everything works as before: unsigned requests, plain assertions, and sign-out that ends only the copilot
session. `make up-saml-keys` and `make saml-keys-test` run and check the Keycloak demo this way.

- **Signed requests.** AuthnRequests and LogoutRequests go over HTTP-Redirect and are signed with RSA-SHA256, the
  signature covering the exact query string (as the binding says). IdPs set to require signed requests refuse
  anyone else's.
- **Encrypted assertions.** The IdP encrypts the assertion to our certificate, so the browser, its extensions and
  anything logging the POST see only ciphertext, not names, emails or groups. Accepted: RSA-OAEP (SHA-1 or SHA-256
  digests and MGF1, both XML Encryption namespaces) wrapping AES-128/192/256 in GCM or CBC. RSA PKCS#1 v1.5 key
  transport is refused (Bleichenbacher-style oracles), and every decryption failure gives the same error, whatever
  went wrong. The signature is still checked: on the response (over the ciphertext) before decrypting, or on the
  decrypted assertion. The response must hold exactly one assertion, encrypted or not, never one of each.
- **Single logout, started here.** Signing out sends the IdP a signed LogoutRequest naming the person (their
  NameID and its format) and the IdP session (`SessionIndex`). The IdP ends its session and answers at
  `/api/auth/saml/slo`; the answer must be signed, come from the IdP, be addressed to us and answer a request we
  sent in the last 10 minutes (single use). The copilot session ends at once either way.
- **Single logout, started at the IdP.** When someone signs out at the IdP (or of another app there), the IdP
  sends a LogoutRequest through the browser. It must be signed by the IdP (Redirect signature or an XML signature
  for POST), addressed to our SLO URL, recent, and not seen before. Then the copilot ends the sessions that came
  from the named IdP sessions, on the server: a copied cookie stops working too, and other people's sessions and
  the same person's sessions from other IdP sessions stay. A request without `SessionIndex` ends all of that
  person's sessions. We answer with a signed LogoutResponse. Each is audited (`sso_single_logout`,
  `sso_idp_logout_answered`, `sso_single_logout_rejected` with the reason).

**Tested** by 25 more tests against the fake IdP, which now signs and encrypts like a real one: signed
AuthnRequests and metadata, all four encryption variants, encryption with PKCS#1 v1.5, a changed ciphertext, the
wrong key, an unsigned encrypted response, an encrypted plus a plain assertion, required encryption, key checks at
start-up, both directions of logout, and seven forged logout messages (unsigned, signed by another key, another
issuer or destination, expired, replayed, an answer to a request we never sent). Removing the redirect-signature
check fails one of them, and not ending the server-side session fails three. **Live against Keycloak 26.4** with
its client set to require our signatures, encrypt assertions and use our SLO URL (`--saml-sp-cert`, 55 / 55 checks,
also on every CI run): Keycloak encrypted with RSA-OAEP and AES-256-GCM, a ciphertext with one character changed
is refused, signing out here ends the Keycloak session (the next sign-in asks for the password), and signing out
at Keycloak ends the copilot session, a copied cookie included, while another user stays signed in.

**Tested** by 25 tests against a fake IdP that signs real responses: tampering, wrapping in three variants, wrong
issuer, audience or recipient, expired or early assertions, unsigned responses or another key, replays, login CSRF,
XXE and entity bombs, encrypted assertions, SHA-1 signatures, key rotation through metadata. Two mutations of the code (no signature
check; reading the unsigned tree) each fail them. **Live against Keycloak 26.4** (`--protocol saml`, 33 / 33
checks, also on every CI run): the five demo users get the same access as over OIDC, and a real signed response
is refused when a group is added to it, finished in another browser, or posted twice. All three of Keycloak's
signing modes (response, assertion, both) work, and an unsigned one is refused. In Chromium, with the copilot
and the IdP on different sites (`127.0.0.1` and `localhost`), the cross-site POST and the hand-off complete the
sign-in.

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

`backend/tests/test_sso.py` and `test_sso_lifecycle.py` have 75 tests against a fake IdP with real RSA and EC keys, including forged tokens
(`alg: none`, HS256 signed with the public key, an attacker's key under the IdP's key ID), replayed callbacks, IdP
mix-up, login CSRF, expired transactions, key rotation, account takeover attempts and half-finished sign-ins; logout
tokens that are forged, unsigned, too old, for another client, ID tokens in disguise or replayed; and SCIM flows shaped
like Okta's and Entra ID's, wrong tokens, unsupported filters, oversized bodies, and attempts to reach accounts the
IdP didn't provision.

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

- **Without `SCIM_GROUP_ACCESS`, group changes at the IdP apply at the next sign-in.** Ending a session or
  deactivating someone applies at once (back-channel logout, SCIM). Moving someone to another group applies at once
  only through SCIM Groups. Otherwise access changes when they next sign in or their session expires
  (`ACCESS_TOKEN_MINUTES`, 60 by default).
- **SCIM supports only the filters IdPs send before creating something** (`eq` on userName, displayName,
  externalId); no bulk operations or sorting.
- **One IdP at a time**, OpenID Connect or SAML. SAML single logout needs our key pair, and covers the
  HTTP-Redirect and HTTP-POST bindings only (no SOAP back-channel, no Artifact binding). Without the key pair,
  signing out ends only the copilot session. Encrypted NameIDs and encrypted attributes (as opposed to whole
  encrypted assertions) aren't supported; IdPs encrypt the whole assertion by default. SCIM deactivates accounts
  at once with either protocol.
- **The IdP's sign-in page is outside the copilot's rate limits.** Brute-force protection there belongs to the IdP
  (it is on in the demo realm).
- **Only Keycloak has been tested live.** Back-channel logout was tested live with Keycloak. Keycloak doesn't send
  SCIM, so the SCIM endpoints were tested with requests shaped like Okta's and Entra ID's documented ones, and
  live against the running stack with sessions from real Keycloak sign-ins.
