# Feedback review

A 👎 is only useful if someone reads it, finds out why the answer was wrong and makes sure it stays fixed. This page
covers the loop that does that: the user says what went wrong, an admin reviews it with the diagnosis tool, and the
case becomes a regression test that `scripts/evaluate.py` runs.

```
user 👎 + reason ──► review queue ──► Diagnose ──► root cause, note ──► Resolve / Dismiss
                                                        │
                                       "what a correct answer contains"
                                                        ▼
                         Export (JSON lines) ──► scripts/evaluate.py --cases ──► stays fixed
```

## 1. The user: what went wrong?

![The 👎 form in chat](screenshots/feedback_chat.png)

After 👎 the chat asks *what went wrong?* with six reasons (wrong or made up, incomplete, said not found but it
exists, out of date, wrong or missing sources, something else) and an optional comment. Both are optional; Skip
keeps the plain 👎. A reason only goes with 👎 (the API answers 422 to a 👍 with a reason). Ratings come back when a
conversation is reopened.

Rating the same answer again only reopens a reviewed item if something changed: the rating, the reason or the comment.

## 2. The reviewer: queue and summary

![The review queue](screenshots/feedback_review.png)

**Feedback** is a tab for users with the `review_feedback` permission (admins). It shows:

- **Summary for the last 30 days:** share of helpful answers, the users' reasons, the documents cited in 👎
  answers (a document that keeps showing up is often out of date), and the 👎 share by answer type (extractive,
  LLM, table calculation, rule, web).
- **The queue,** open 👎 first, filterable by status (`open` / `resolved` / `dismissed`) and rating. Each item has
  the question, what the agent actually searched for when it rewrote a follow-up ("and for APAC?"), the answer, its
  route, answer type, grounding score, guard events and sources, and the user's reason and comment.

A review records a **root cause**:

| Root cause | Meaning |
|---|---|
| `retrieval_miss` | the user could read a document with the answer, but search didn't find it |
| `answer_error` | the right document was found, but the answer was wrong or incomplete |
| `access` | the user can't read the document: working as intended |
| `content_gap` | no document covers it |
| `outdated_document` | the document is out of date |
| `guardrail` | a guard blocked or redacted something it shouldn't have |
| `not_a_problem`, `other` | |

## 3. Diagnose

![Diagnosis of a 👎 on a question about finance data](screenshots/feedback_diagnose.png)

**Diagnose** runs the question again through search and the relevance grader twice: once with the asker's current
access, and once with full access. Comparing the two tells the cases apart without guessing:

| Verdict | When | Suggested root cause |
|---|---|---|
| Search found it; the answer step missed | a match the user can read is one of the documents the answer cited | `answer_error` |
| The user could read a matching document | a readable match exists, but the answer didn't cite it | `retrieval_miss` |
| Only documents the user can't read match | every match is outside the user's access (it lists the department and level) | `access` |
| No document covers it | nothing matches, at any access level | `content_gap` |

The screenshot is the `access` case: Carol (engineering) asked for Q3 revenue and got "not found", which is right,
because only the confidential finance report has it.

Diagnose is a **search across all departments**, so it is an oracle for data the asker can't see. It is limited to
users who can already read every department (`manage_all_departments`), and every run is written to the audit log
(`feedback_diagnosed`, with the verdict). Snippets of quarantined chunks (suspected injection) are never shown.

## 4. Make it stay fixed: regression cases

A reviewer can say what a correct answer looks like:

- **Answer with these facts:** keywords the answer must contain and the document it must cite, or
- **Say "not found":** optionally with facts it must *not* contain (for questions that must not be answered, such as
  made-up figures).

Then **Add to the regression set** marks the item, and **Export regression cases** downloads them as JSON lines in the
golden-QA format, one per item:

```json
{"id": "fb-dc7da220", "split": "feedback", "user": "erin", "question": "How many PTO days do new employees receive?",
 "expect": "answer", "keywords": ["20 days"], "source": "employee_handbook.md", "forbidden": []}
```

```bash
cd backend && python -m scripts.evaluate --cases feedback_cases.jsonl   # report in eval/results/cases/
```

The case runs as the user who complained (with their access today), and the report has the same metrics as the
golden set: retrieval hit, answer and citation accuracy, false refusals, RBAC leaks and refusals of unanswerable
questions. To have CI check a case on every push, append it to `eval/golden_qa.jsonl` with its `split` changed to
`dev` or `test` (the golden set only runs its own splits), and add its source document to the sample corpus if it
isn't there.

## Privacy and access

- Only `review_feedback` holders see the queue, the summary and the export; everyone else gets 403, managers
  included. Users only rate their own messages (404 otherwise).
- Questions and comments are shown with PII and secrets redacted, the same as in the audit log. Answers were already
  redacted by the output guard before they were stored.
- Every review is audited (`feedback_reviewed`: status, root cause, regression flag), and so is every diagnosis.
- Deleting a conversation deletes its feedback.

## API

| Method | Path | |
|---|---|---|
| POST | `/api/feedback` | `{message_id, rating: 1 \| -1, reason?, comment?}` |
| GET | `/api/admin/feedback?status=open&rating=down` | queue with counts and the label lists |
| GET | `/api/admin/feedback/summary?days=30` | the summary cards |
| PATCH | `/api/admin/feedback/{id}` | `status`, `root_cause`, `review_note`, `expected`, `add_to_eval` (unknown fields: 422) |
| POST | `/api/admin/feedback/{id}/diagnose` | needs `manage_all_departments`; audited |
| GET | `/api/admin/feedback/export` | `feedback_cases.jsonl` |

Older databases get the new columns when the API starts (`ALTER TABLE ... ADD COLUMN`, existing rows become `open`).
