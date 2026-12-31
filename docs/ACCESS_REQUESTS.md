# Temporary access requests

When the copilot answers "I couldn't find information about that in the documents you have access to", the person
may simply lack access. Instead of filing a ticket and waiting for someone to change their groups, they can ask for
one department, up to one classification, for a limited time. A manager of that department or an admin decides.
The grant applies to their next question and ends on its own.

```
"not found" ──► Request access: finance, up to confidential, 3 days, why
                    │
                    ▼
       finance manager / admin: approve (maybe less, maybe shorter) or deny
                    │ approved
                    ▼
   next question: the store filter becomes "own departments up to own clearance
                  OR finance up to confidential"; sources are marked "temporary access"
                    │
        expires / revoked by an approver / given up by the holder
                    ▼
   next question: back to the original access; earlier answers are no longer model context
```

## For the person who needs access

The link *Need another department's documents? Request access* appears under **every** "not found" answer, whether
or not a matching document exists. The copilot never shows that hidden data exists, and the link doesn't either.

![Requesting access](screenshots/access_page.png)

The **Access** page shows what they can read, their active grants with the time left (and *Give up now*), a request
form (department, level, days, reason) and their requests with each decision. A department appears in the form only
if there is something in it they can't already read, and only up to `confidential`.

## For approvers

![An approver's view](screenshots/access_review.png)

| Who | May grant |
|---|---|
| Manager | their own departments (not ones they only hold a grant for), up to their own clearance |
| Admin | any department |
| Anyone | never `restricted`, never their own request, never longer than `ACCESS_GRANT_MAX_DAYS` (30) |

An approver may grant a lower level or a shorter time than was asked for, and add a note. Pending requests show as a
count on the **Access** tab. Active grants can be revoked by any approver for that department, or ended early by the
person who holds them.

## How a grant is enforced

![An answer through a grant](screenshots/access_answer.png)

- Grants are loaded with the user on **every request** (the same lookup that checks the session is not revoked), so
  approval, revocation and expiry apply to the next question without signing in again. Expiry is a time comparison
  in the query, so a grant stops working at `expires_at` even before the clean-up marks it `expired`.
- **The vector-store filter** gets an OR clause per grant: `(department ∈ mine AND level ≤ clearance) OR
  (department = finance AND level ≤ confidential)`. The grant doesn't raise the user's clearance anywhere else.
- **The per-chunk check** (`can_read`) applies the same rule, so both layers of the RBAC model still hold.
- Sources read through a grant are marked **temporary access** in the answer, and the chat's audit row lists those
  documents (`via_grant`).
- Grants never give the right to upload or delete documents, and don't make the holder an approver.
- When access shrinks (a grant ends, or the IdP moves someone out of a group), earlier answers whose sources they
  can no longer read stay in their conversation, which they already saw, but are **no longer sent to the model as
  conversation history**, so a follow-up can't be answered from them.
- Grants are separate from the access an SSO sign-in maps from IdP groups, so signing in again doesn't remove them.

## Audit

`access_requested`, `access_approved` (level, days, expiry), `access_denied`, `access_cancelled`, `access_revoked`
(and whether the holder ended it) and `access_expired`, each with the request ID, the department and the requester.
The reason a person gives is stored with PII and secrets redacted, because approvers read it.

## API

| Method | Path | |
|---|---|---|
| GET | `/api/access` | own access, grants, requests, what can be requested, pending reviews |
| POST | `/api/access/requests` | `{department, classification, reason, days}`; 409 if already readable or already open; at most 5 open per person |
| POST | `/api/access/requests/{id}/cancel` | own open request |
| GET | `/api/access/review?status=pending\|decided\|all` | needs `approve_access` (managers, admins) |
| POST | `/api/access/requests/{id}/approve` · `/deny` · `/revoke` | `{note?, classification?, days?}` |

Settings: `ACCESS_REQUESTS=false` turns the feature off; `ACCESS_GRANT_DEFAULT_DAYS` (7) and
`ACCESS_GRANT_MAX_DAYS` (30).
