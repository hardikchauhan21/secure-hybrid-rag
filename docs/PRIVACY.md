# Privacy: data retention and the right to be forgotten

A copilot collects personal data: what people asked, what they were told, what they rated, what access they asked
for. Keeping it forever is a liability. The **Privacy** page (admins) sets how long each kind of record is kept,
places legal holds, exports one person's data, and erases it on request. Every run and every erasure leaves a
**deletion report** and an audit entry.

![Retention policy, a run, the deletion reports, a legal hold and an erasure](screenshots/privacy_retention.png)

## Retention policy

| Record | Default | Rule |
|---|---|---|
| Conversations | 365 days | deleted once inactive for longer than the owner's period, with their messages and the feedback on them |
| … per department | none | e.g. HR 60 days, Legal 0 (kept); someone in several departments gets the **shortest** |
| Closed access requests | 730 days | denied, cancelled, revoked or expired; open requests and active grants are never deleted |
| Audit log | 0 (kept) | oldest entries first, at least 30 days; see below |

0 keeps a record forever. The defaults come from `RETENTION_CHAT_DAYS`, `RETENTION_ACCESS_REQUEST_DAYS` and
`RETENTION_AUDIT_DAYS`; changes made on the page are stored in the database and audited
(`retention_policy_changed`, before and after).

The policy is applied **once a day** in the background (`RETENTION_SCHEDULER=true`). A lease in the database lets
only one replica run it. Admins can also **Preview** a run (counts only, nothing deleted) or **Run now**. The
report lists what was deleted per owner department and period, and how many conversations a legal hold kept.

## Legal holds

A hold on a person (with a reason such as litigation or an investigation) means:

- retention skips their conversations and access requests;
- they **can't be erased** (the API answers 409) until the hold is released;
- audit pruning stops before their first audit entry.

Placing and releasing a hold is audited (`legal_hold_placed`, `legal_hold_released`).

## Data export (access and portability)

- **Anyone** can download what is stored about them: the **My data** link in the top bar (`GET /api/privacy/me/export`).
- An **admin** can export a person's data before answering a request (`GET /api/admin/privacy/users/{id}/export`).

The JSON has the account, single sign-on links, every conversation with its messages, feedback, access requests,
whether a legal hold applies, and the audit entries about them. Each export is audited (`personal_data_exported`).

## Erasure (right to be forgotten)

![Erasing a person: what will be deleted, typed confirmation and the request reference](screenshots/privacy_erasure.png)

A preview first lists what would go. Erasing then needs the person's email typed in, and can record the request or
ticket it answers (`DSAR-2026-114`).

| Deleted | Replaced | Kept |
|---|---|---|
| the account (its sign-in tokens stop working at once) | "uploaded by" on documents, "created by" on sync sources, "run by" on sync and privacy runs → `[erased user]` | audit entries: masked, see below |
| single sign-on links | | approvals they made on other people's requests (the other person's record; their user id no longer resolves to anyone) |
| conversations, messages, their feedback and feedback others gave on their answers | | documents they uploaded (company records) |
| access requests | | |
| released legal holds about them | | |

An admin can't erase their own account. Erasure is refused under a legal hold.

## The audit log stays intact

The audit log is the record of who accessed what. It is kept under the legal-obligation exception to erasure
(GDPR Art. 17(3)(b)) and it is a **hash chain**: editing a row breaks verification. So erasure doesn't edit it.
Instead:

- the person is recorded in `erased_subjects` by user id and a **keyed hash** of their email (HMAC with the
  audit key). Their email address is not stored anywhere;
- **every view masks them**: the audit list shows `[erased]` for the email and the question, including failed
  sign-ins that only carry an email, and an access-request event that names them as the requester;
- **analytics leave them out**: their questions never appear in the knowledge-gap report again;
- their entries leave the log when audit retention reaches them.

### Audit retention without breaking the chain

Rows are pruned only **from the start of the chain**: the longest run of rows older than the cutoff. The hash of
the last pruned row is stored as an **anchor**, and verification resumes from it, reporting how many rows were
pruned. Pruning:

- verifies the chain first and **refuses if it is broken**: deleting rows from a tampered log would destroy the
  evidence;
- stops before the first entry of anyone under legal hold;
- always keeps the newest row, so the chain has a head;
- stops at the first newer row: a newer row written early (clock skew between replicas) holds older ones after it
  until it is old enough too. The chain is never cut in the middle.

## API

Admin endpoints need `manage_all_departments`: they touch every department's data, so managers can't use them.

| Method | Path | |
|---|---|---|
| GET, PUT | `/api/admin/privacy/policy` | the retention policy |
| POST | `/api/admin/privacy/retention/run` | `{"dry_run": bool}`; 409 while another run holds the lease |
| GET | `/api/admin/privacy/runs?kind=retention\|erasure` | deletion reports |
| GET, POST | `/api/admin/privacy/holds` | active holds; place one (`user_id`, `reason`) |
| DELETE | `/api/admin/privacy/holds/{id}` | release |
| GET | `/api/admin/privacy/users/{id}/export` | a person's data as JSON |
| POST | `/api/admin/privacy/users/{id}/erase` | `{"dry_run": true}` for the preview; otherwise `confirm_email` and optional `reference` |
| GET | `/api/privacy/me/export` | your own data |

## Checked by

- 7 tests (`backend/tests/test_privacy.py`):
  - the policy rules (strictest department, 0 keeps, validation);
  - retention per department with preview, report and audit;
  - legal holds against retention and erasure;
  - closed and open access requests;
  - audit pruning: stops at a held person, chain valid with anchor, new rows chain on, refused on a tampered log;
  - erasure with export, preview counts and masking (including email-only and requester events), and analytics
    exclusion;
  - the API with permissions, validation, confirmation, 409 under hold, sign-out of the erased person, and the
    audit events.
- In Chromium, on 150 days of simulated use (571 conversations):
  - a 120-day policy with HR at 60 and Legal kept: preview, then 115 conversations deleted, broken down by department;
  - a hold that blocks erasure;
  - an admin export;
  - an erasure with typed confirmation, after which the audit view has no trace of the email and the chain verifies;
  - "My data" for another user;
  - the erased person can't sign in.
- Audit pruning on a fresh 150-day log: 496 rows older than 30 days pruned, the chain still verifies, and new
  entries chain on.
