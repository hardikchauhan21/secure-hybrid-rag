# Privacy: data retention and the right to be forgotten

A copilot collects personal data: what people asked, what they were told, what they rated, what access they asked
for. Keeping it forever is a liability. The **Privacy** page (the data protection officer, and admins unless
separation of duties is on) sets how long each kind of record and document is kept, places legal holds, exports
one person's data, and erases it on request. Every run and every erasure leaves a
**deletion report** and an audit entry.

![Retention policy, a run, the deletion reports, a legal hold and an erasure](screenshots/privacy_retention.png)

## Retention policy

| Record | Default | Rule |
|---|---|---|
| Conversations | 365 days | deleted once inactive for longer than the owner's period, with their messages and the feedback on them |
| … per department | none | e.g. HR 60 days, Legal 0 (kept); someone in several departments gets the **shortest** |
| Closed access requests | 730 days | denied, cancelled, revoked or expired; open requests and active grants are never deleted |
| Audit log | 0 (kept) | oldest entries first, at least 30 days; see below |
| Documents | 0 (kept) | deleted with every version once not re-uploaded for the period: index, rows, tables and stored files |
| … per department | none | e.g. HR 2555 days (7 years), Finance 0 (kept) |
| … per classification | none | e.g. restricted 365 days; overrides the department |
| … per document type | none | contract, policy, financial, HR record, report, minutes, guide, other; e.g. contracts 2555 days; overrides everything else |
| Old versions | 0 (kept) | a superseded version, counted from when it was replaced; the current version stays |

0 keeps a record forever. For a document, **the most specific rule that is set wins**: its type, then its
classification, then its department, then the default, so "contracts: 7 years" holds even in a department whose
documents go after 2. A 0 at a more specific level keeps the document whatever the broader rules say. The record
and the run report name the rule that applied ("not updated for 365 days (classification restricted rule)").

**Document type.** Chosen at upload (or later, on the document's panel) and otherwise guessed from the title or
file name ("Supply Agreement" → contract, "Board Resolution" → minutes, "payroll" → HR record, "Runbook" → guide;
"other" when nothing matches). The guess only matters if the policy has a rule for that type, and it can be changed
in one click; a new version keeps the document's type. The defaults come from `RETENTION_CHAT_DAYS`, `RETENTION_ACCESS_REQUEST_DAYS`,
`RETENTION_AUDIT_DAYS`, `RETENTION_DOCUMENT_DAYS` and `RETENTION_SUPERSEDED_DAYS`; changes made on the page are stored in the database and audited
(`retention_policy_changed`, before and after).

The policy is applied **once a day** in the background (`RETENTION_SCHEDULER=true`). A lease in the database lets
only one replica run it. Admins can also **Preview** a run (counts only, nothing deleted) or **Run now**. The
report lists what was deleted per owner department and period, how many conversations a legal hold kept, and
each deleted document or version with the reason ("not updated for 2555 days", "version 1 replaced over 30 days
ago").

**Documents.** A document's age is the time since its current version was uploaded. Deleting it uses the same path
as the delete button (every version, the vector index, stored tables and files), bumps the corpus version so no
cached answer quotes it again, and writes a `document_retention_delete` audit entry per document. **Synced
documents are skipped** (the report counts them): their source decides, and the next sync would only bring them
back. **Document holds** keep a whole department's documents, or one document with all its versions, out of
retention until released (`document_hold_placed`, `document_hold_released`). The officer picks a document from
`/api/admin/privacy/documents`, a record of titles, departments, dates and periods: no content.

![The privacy officer's view: a 7-year HR document rule, 30-day old versions, and a department on hold](screenshots/privacy_officer.png)

## The data protection officer

The `dpo` role holds `manage_privacy`: retention, legal and document holds, exports and erasure. It is
deliberately narrow: an officer **reads documents like any employee** (their own departments, up to their
clearance), can't upload or delete documents, and doesn't see the audit log, user administration or analytics. The
people picker uses `/api/admin/privacy/people` (name, email, role), not the admin user list. Demo:
`dpo@helix.example`. With single sign-on, map a group to `{"role": "dpo"}`; a person in several groups gets the
highest role (employee < manager < dpo < admin).

Admins keep `manage_privacy` by default. **`PRIVACY_OFFICER_ONLY=true`** separates the duties: admins lose it (the
tab disappears and the API answers 403), so the people who run the system can't erase records or change how long
they are kept, and only the officer can.

## Legal holds

A hold on a person (with a reason such as litigation or an investigation) means:

- retention skips their conversations and access requests;
- they **can't be erased** (the API answers 409) until the hold is released;
- audit pruning stops before their first audit entry.

Placing and releasing a hold is audited (`legal_hold_placed`, `legal_hold_released`). Holds on documents are
separate; see [Documents](#retention-policy) above.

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

## Names inside documents

Erasure removes what is *recorded* about a person. Their name can also be *written* in documents ("approved by Dave
Sales", an owner column in a spreadsheet) and in other people's conversations. **Names inside documents** finds and
removes those:

1. Pick a person (their name and email are searched) and/or type other names, up to 5. Matching is whole-word and
   case-insensitive, across spacing, possessives ("Dave Sales's") and "Sales, Dave"; "davesales", "Dave
   Salesforce" and a longer email address don't match. Terms shorter than 3 characters are refused.
2. The result lists each document that mentions them, with the number of mentions and of versions affected, and
   counts of messages, conversation titles, feedback comments and cached answers. **Titles and counts only**: the
   privacy officer reads no extra documents.
3. Redact the chosen documents (and, by default, conversations). Every mention becomes `[redacted]`:
   - the current version's chunks are rewritten and re-embedded in place, its title and calculation tables too;
   - every version's stored original is replaced by its redacted text, so **restoring an old version can't bring the
     name back** (a restored spreadsheet loses its calculation tables, a known cost);
   - "what changed" records between versions are redacted;
   - questions, answers and their cited snippets, conversation titles and feedback comments; cached answers that
     mention the person are dropped, and the corpus version is bumped so no cached answer quotes the old text.

Not changed: documents under a **document hold** (evidence until released), **synced documents** (their text comes
from the source and would return at the next sync: the list says to change them there), and the **audit log**.
Redaction is refused while the person is under a **legal hold**. Each run writes a report (kind `redaction`, with the
request reference) and a `mentions_redacted` audit entry with counts and document ids **but never the names
searched for**, so the audit log doesn't put the name back. Searching is audited as `mentions_searched`.

**Nicknames and roles.** People are also written as "Dave", "D. Sales" or "the VP of Sales". **Suggest nicknames
and roles** proposes, for the chosen person:

- nicknames from a table of common short forms, both ways ("David" → "Dave", "Bob" → "Robert"), alone and with the
  last name; the first name alone; the initial with the last name ("D. Sales");
- roles written next to their name in the documents: "Dave Sales, VP of Sales", "Chief Financial Officer Priya
  Shah", "Dave Sales (Head of Partnerships)". A role must contain a title word (VP, Director, Head, Chief, Manager,
  Counsel, CFO, …), so a list of names ("Dave Sales, Sam Ortiz") isn't read as one.

Each suggestion shows only the term, with two counts: documents that contain it **and** name the person, and
documents that contain it at all. Ticked suggestions and typed ones (up to 10) are **nearby terms**: they are
replaced only in a document (any of its versions), a conversation, a feedback comment or a cached answer that also
names the person. "The VP of Sales" in last year's org chart, or "Dave from IT", stays. Whether a unit names the
person is decided before anything is replaced, so the nearby terms are still caught in a version or message that
never spelled out the name, as long as another version or message of the same document or conversation did.
Suggestions are audited as `aliases_suggested` (counts only).

Still not found: a role or nickname in a document that never names the person ("the new CFO" in a memo that doesn't
say who), and nicknames outside the table that nobody typed in. Check the list before redacting; a common name can
also belong to someone else.

Do this before erasing someone: after erasure their name and email are no longer on record to search for (other
names can still be typed in).

![Finding where a person is named, then redacting](screenshots/privacy_mentions.png)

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

These endpoints need `manage_privacy` (the `dpo` role; admins unless `PRIVACY_OFFICER_ONLY`). Managers can't use
them.

| Method | Path | |
|---|---|---|
| GET, PUT | `/api/admin/privacy/policy` | the retention policy |
| POST | `/api/admin/privacy/retention/run` | `{"dry_run": bool}`; 409 while another run holds the lease |
| GET | `/api/admin/privacy/runs?kind=retention\|erasure` | deletion reports |
| GET, POST | `/api/admin/privacy/holds` | active holds; place one (`user_id`, `reason`) |
| DELETE | `/api/admin/privacy/holds/{id}` | release |
| GET | `/api/admin/privacy/users/{id}/export` | a person's data as JSON |
| POST | `/api/admin/privacy/users/{id}/erase` | `{"dry_run": true}` for the preview; otherwise `confirm_email` and optional `reference` |
| GET | `/api/admin/privacy/people` | name, email and role of everyone, for the holds and erasure pickers |
| GET | `/api/admin/privacy/documents` | the record of documents: titles, departments, dates, versions, period, synced |
| GET, POST | `/api/admin/privacy/document-holds` | active document holds; place one (`department` or `doc_id`, `reason`) |
| DELETE | `/api/admin/privacy/document-holds/{id}` | release |
| POST | `/api/admin/privacy/mentions` | `{"user_id"?, "terms"?, "nearby"?}`: documents (titles, counts, versions, why blocked) and conversation counts; `nearby` terms count only where the person is named |
| POST | `/api/admin/privacy/mentions/suggest` | `{"user_id"?, "terms"?}`: up to 10 nicknames, initials and roles, each with `kind`, `documents` (naming the person too) and `documents_anywhere` |
| POST | `/api/admin/privacy/mentions/redact` | the same plus `doc_ids` (from the search), `conversations` (default true), `reference`; 409 under legal hold |
| GET | `/api/privacy/me/export` | your own data |

## Checked by

- 5 tests (`backend/tests/test_redaction.py`): name matching (forms that match and near misses that don't); a
  search and redaction across two versions, a spreadsheet's tables, the index, stored files and another user's
  conversation, then a restore of the old version that stays redacted, an audit entry without the name, and a
  search that finds nothing; held and synced documents skipped, refused under a legal hold; the rule order type >
  classification > department > default and the type guesses; retention through the API by type and
  classification, with retyping.
- 11 tests (`backend/tests/test_privacy.py`):
  - document retention per department, old versions, preview, a document hold and a department hold;
  - synced documents left to their source;
  - the officer role: what it can and can't reach, document holds through the API, and `PRIVACY_OFFICER_ONLY`;
  - the document record (metadata only);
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
- Live, as `dpo@helix.example` in Chromium and over the API: the Privacy tab is the only extra one, a 7-year HR
  document rule and 30-day old versions saved, a department hold placed, a preview; then an HR document aged past
  the rule was deleted by a run, the same question went from a cited answer to "couldn't find" (no stale cached
  answer), and the audit chain verified.
- Audit pruning on a fresh 150-day log: 496 rows older than 30 days pruned, the chain still verifies, and new
  entries chain on.
