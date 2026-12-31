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
documents**. Two sentences are reported as a disagreement when both contain figures, they share at least three
content words, their wording overlaps strongly (Jaccard ≥ 0.5) and each has a figure the other doesn't. The notice
shows both sentences with their documents' dates and marks the newer one; it never picks a winner in the answer itself.

This rule is deliberately narrow. Across all 117 golden-set questions on the demo corpus it fires **0 times**: one
document listing several figures, the same figure in two documents, an extra figure, sentences on another topic
and web results are all ignored, and each has a unit test. It catches the case that matters most: an old policy and a
newer memo still both indexed, giving different numbers for the same rule. It cannot judge reworded
contradictions without figures ("managers approve" vs "directors approve"). That needs an LLM.

## API

| Method | Path | Notes |
|---|---|---|
| POST | `/api/documents` | form fields `replaces`, `change_note`, `effective_date`, `review_by` (YYYY-MM-DD); 409 when replacing a superseded version or uploading an old version's file; 422 for another department |
| GET | `/api/documents/{id}/versions` | the whole series, newest first, only readable versions; `changes` only when both sides are readable |
| POST | `/api/documents/{id}/restore` | makes a superseded version current; audited as `document_restored` |
| PATCH | `/api/documents/{id}` | `{"effective_date", "review_by"}` (null clears); audited as `document_dates` |

Old databases gain the version columns on start-up. Existing documents become version 1 of their own series.
