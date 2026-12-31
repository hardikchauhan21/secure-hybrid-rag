# Analytics and knowledge gaps

The **Analytics** tab (admins) shows how the copilot is used and where it falls short. Every number comes from the
tamper-evident audit log the copilot already writes, so the dashboard and the audit trail can't disagree.

![Analytics dashboard](screenshots/analytics_dashboard.png)

## The dashboard

| Panel | What it shows |
|---|---|
| Tiles | questions, people asking, share answered, share **not found**, attacks blocked, response time (median and 95th percentile), share rated helpful; each compared with the period before |
| Questions per day | stacked by outcome: answered from documents, from the web, not found, blocked, small talk |
| Response time | median and 95th percentile per day (blocked requests excluded) |
| Questions by department | the asker's departments, by outcome |
| Attacks and leaks blocked | by the guardrail that stopped them: prompt-injection category, classifier, poisoned passage quarantined, answer blocked (canary or restricted term), web query blocked |
| Feedback | 👍 and 👎 per day |

Periods of 7, 30 or 90 days, with days counted in the viewer's time zone. Every chart has hover details and a
**Show table** view with the same numbers. Each outcome keeps one colour everywhere (a validated colour-blind-safe
palette), and the legend and table mean colour is never the only cue.

Each chat turn's audit row now records its **outcome** and the asker's departments. Rows written before this
feature are counted from what they hold (blocked, or answered when they cite documents).

## Knowledge gaps

![Knowledge gaps](screenshots/knowledge_gaps.png)

Questions the copilot answered with "I couldn't find information…" are grouped by topic and ranked by how many
**different people** asked. One person asking ten times counts once. The top topic in the demo is
"per diem": 18 people, 28 times, 5 wordings ("What's the per diem rate…", "daily meal allowance when travelling",
"Can I expense meals on a business trip?").

**Grouping.** Each question is embedded with the copilot's own embedding model. A question joins a topic when
it is at least `KNOWLEDGE_GAP_SIMILARITY` (0.75) similar to the topic's centre, or shares most of its content words.
A second pass then merges topics whose centres are that close, so the result doesn't depend on which wording came
first. The threshold was picked on 23 hand-labelled questions in 9 topics: at 0.75 no topic mixes two subjects,
and 10 groups come out where 9 are ideal. At 0.7 unrelated "reimbursement" questions start to merge. Erring towards
two groups for one topic is the safe side. The label is the words most of the wordings share.

**Is it really a gap?** For each of the 25 most-asked topics the report checks why it went unanswered:

| Finding | Meaning | Check |
|---|---|---|
| 📄 No document | nothing answers it: someone should write it | the copilot still can't answer it, and no document, in any department, matches |
| 🔒 Askers lack access | the answer exists, in documents the people asking can't read | documents match, but none of them is readable by any asker (e.g. "What was EMEA revenue in Q3?" from engineering) |
| ✓ Answered now | fixed since: a document was added, or access granted | the copilot, asked again **as one of the askers** (up to 3 with different access), now answers from documents |

Expanding a topic shows every wording, the askers' departments, when it was first and last asked, and the documents
that matched (with how many askers can read each). **Download CSV** exports the list for whoever writes the
documents.

Small talk is not a gap: "hello there" or "thank you, that helps" now get a direct reply instead of "not found"
(the conversational-message rule allows a short polite tail).

## Who sees what

| | Needs |
|---|---|
| Dashboard (counts only) | `view_audit` (admins) |
| Knowledge-gap report and CSV | `review_feedback` too: it quotes other people's questions (stored PII-redacted, like the audit log) |
| Coverage findings | `manage_all_departments` too: they search every department. Each report is audited as `knowledge_gaps_checked`, each CSV as `knowledge_gaps_exported` |

The report never shows who asked: only how many people and their departments. CSV cells that start with `=`, `+`,
`-` or `@` are prefixed with `'` so spreadsheet apps can't run a question as a formula.

## Demo data

A fresh install has no history. `make demo-usage` (before starting the API) asks a month of questions through
the real agent with each asker's permissions and records them with the normal audit code. Only the timestamps are
spread over the past 30 days. The questions are the golden set, ten topics the demo documents don't cover, the
red-team set and small talk, asked by the six demo users and 24 extra demo staff. Some get a rating. It takes about
30 seconds, and the audit chain still verifies. It refuses to run against a log that already has chat history.

## API

| Method | Path | Notes |
|---|---|---|
| GET | `/api/admin/analytics?days=30&tz_offset=-300` | dashboard numbers for the period and the one before |
| GET | `/api/admin/analytics/gaps?days=90&min_people=1` | topics with coverage findings |
| GET | `/api/admin/analytics/gaps.csv` | the same as CSV |
