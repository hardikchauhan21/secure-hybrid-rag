# Document versions and freshness

Policies change. A copilot that keeps answering from last year's handbook is worse than none, so documents have
versions, dates and review dates, and answers say when a source may be out of date or when two sources disagree.

```
upload v1 ──► indexed
upload v2 "replaces v1" ──► v2 indexed, v1's chunks removed from the index
                            v1 keeps its file and row ("superseded"), restorable
                            v2 stores what changed: "20 days" → "25 days"
answer ──► each source shows its version and date
           past its review date, or over a year old ──► "may be out of date"
           two cited documents give different figures ──► "These sources disagree", newer one marked
```

## Versions

![Version history](screenshots/document_versions.png)

- **Only the current version is searchable.** Uploading a new version (Documents → *Versions & dates* → *Upload a new
  version*) indexes it first, then removes the previous version's chunks. If anything fails, the new version is
  rolled back and the old one stays current. The document list shows only current versions, with "v2 of 3".
- **What changed** is worked out when the version is uploaded: the text of both versions is split into sentences,
  and sentences that were removed and added are paired up when they are similar ("New employees receive 20 days…"
  → "…25 days…"). Up to 20 items are kept, with PII and secrets redacted. The uploader can add a note ("PTO raised
  to 25 days").
- **Restore** puts an old version back: its stored file is indexed again and the current version moves into the history.
  Uploading a file identical to an old version is refused with "restore that version instead", so the history
  doesn't fill up with copies.
- **Rules:** only the current version can be replaced; the new version stays in the same department (the
  classification may change); replacing and restoring need manage rights on the versions involved; deleting removes
  every version (index, rows and files) and needs manage rights on all of them.

## Who sees what

Versions can have different classifications (v1 internal, v2 confidential). The history lists only the versions the
reader can read, and the summary of what changed is shown only to someone who can read **both** versions it
compares. Otherwise a confidential v2 would leak through "before → after" to someone cleared only for v1.
`can_restore` is true only for people who could manage both the old and the current version.

## Freshness

Each version can carry two dates:

| Field | Meaning |
|---|---|
| `effective_date` | the date on the document (falls back to the upload date) |
| `review_by` | when its owner should check it again |

A source is flagged **may be out of date** when its review date has passed, or when its date is more than
`DOCUMENT_STALE_DAYS` (default 365, `0` turns the age check off) in the past. Answers then carry a `stale_source` event
and each citation carries `version`, `effective_date` or `updated_at`, and `stale` (the reason). Managers of the
document can set or clear the dates with `PATCH /api/documents/{id}`. The demo corpus ships a purchasing policy whose
review was due in March 2025, so the flag can be seen straight away.

![A stale source](screenshots/stale_source.png)

## Sources that disagree

![Sources disagree](screenshots/sources_disagree.png)

After an answer is generated, the sentences of the sources it used are compared pairwise across **different internal
documents**. The notice shows both sentences with their documents' dates and marks the newer one; it never picks a
winner in the answer itself. Three checks, cheapest first:

1. **Different figures** (`figures`): both sentences contain figures, share at least three content words, their
   wording overlaps strongly (Jaccard ≥ 0.5) and each has a figure the other doesn't ("20 days" / "25 days").
2. **Swapped terms or a flipped negation** (the class name, e.g. `approver`, or `negation`): the same statement with
   exactly one difference, either one value of a mutually exclusive class swapped for another (approver: manager /
   director / CFO / legal…; mandatory / optional; permitted / prohibited; paid / unpaid; cabin class; weekday;
   frequency; before / after; remote / on-site) or a negation on one side only. Two differences at once ("remote
   staff don't badge in" / "on-site staff badge in"), different scope words ("under 2,000" / "2,000 or more"), and
   one side only adding detail are two cases of a rule, not a disagreement.
3. **An LLM judge** (`judged`, only with an LLM configured and `CONFLICT_JUDGE=true`, the default): pairs of claims
   the rules didn't decide but that share most of their topic words ("Gifts may be accepted if worth less than 50
   dollars" / "Employees must decline all gifts from vendors") go to the LLM, one short call each, **at most 4 per
   answer**. It chooses one relation, *same*, *detail*, *other* or *conflict*, and only *conflict* raises a notice; a
   plain "do these contradict?" made the small model say yes to everything. The quoted sentences are data in the user
   turn, the prompt tells it to ignore instructions inside them, and an LLM error skips the judge, never the answer.
   The notice says it was flagged by the language model and may be wrong.

![A disagreement found by the LLM judge](screenshots/sources_disagree_judged.png)

**Measured** (`python -m scripts.evaluate_conflicts`, [results](../backend/eval/results/conflicts/conflicts_qwen2.5-7b-instruct.md)):
68 labelled pairs in `eval/conflict_pairs.jsonl`. Half of them are consistent pairs chosen to be hard (paraphrases,
added detail, two halves of one rule, other groups, other topics). `dev` was used to write the rules and the prompt;
`test` was written afterwards and run once.

| | dev: caught | dev: false alarms | test: caught | test: false alarms |
|---|---|---|---|---|
| figures only (before) | 1 / 16 | 0 / 16 | 1 / 18 | 0 / 18 |
| rules | 16 / 16 | 0 / 16 | 13 / 18 | 0 / 18 |
| rules + judge, Qwen2.5-7B-Instruct (free, local, llama.cpp on 4 CPUs) | 16 / 16 | 1 / 16 | **17 / 18** | **0 / 18** |

The pairs were written by the project's author (an AI assistant), so treat them as regression tests. The test miss
is "work from home on any day" / "in the office every day", which shares too few words to reach the judge; the dev
false alarm is "contractors cannot" / "employees can access" (different groups). **Qwen2.5-1.5B is too small to
judge**: asked "do these contradict?" it said yes to all 32 dev pairs, and with the relation prompt it still
raised 4 false alarms and missed 6.

On the demo corpus the rules raise **0 notices** over all 120 pairs of documents (every sentence against every
sentence), and over the golden-set questions. Only 4 sentence pairs in the whole corpus are similar enough to reach
the judge, and the 7B judge flags none of them. Live, with the 7B model as the copilot's LLM, a 2025 gifts policy
and a 2026 ethics memo that disagree in words only produced the notice above.

## API

| Method | Path | Notes |
|---|---|---|
| POST | `/api/documents` | form fields `replaces`, `change_note`, `effective_date`, `review_by` (YYYY-MM-DD); 409 when replacing a superseded version or uploading an old version's file; 422 for another department |
| GET | `/api/documents/{id}/versions` | the whole series, newest first, only readable versions; `changes` only when both sides are readable |
| POST | `/api/documents/{id}/restore` | makes a superseded version current; audited as `document_restored` |
| PATCH | `/api/documents/{id}` | `{"effective_date", "review_by"}` (null clears); audited as `document_dates` |

Old databases gain the version columns on start-up. Existing documents become version 1 of their own series.
