# Document sync

Uploading files by hand doesn't scale: policies live in shared drives, handbooks in Git, exports in S3 buckets.
A **sync source** keeps the index in step with one of them. Admins add sources on the **Sync** page; each one runs
on a schedule or by hand.

![A sync run: a new version, a rename, a removal and a skipped file](screenshots/sync_run.png)

## Sources

| Kind | Location | How it is read | Change detection |
|---|---|---|---|
| Folder | a directory on the server (a mounted share) | walked on disk; hidden folders, symlinks and Office lock files (`~$…`) ignored | size and modification time |
| Git | an `https://` repository and a branch | shallow clone into `DATA_DIR/sync_cache/`, then `fetch --depth 1` and reset on each run | blob id |
| S3 | a bucket and optional prefix; any S3-compatible store with an endpoint URL (MinIO, R2, Ceph) | `ListObjectsV2` and `GetObject` through boto3 | ETag |

Only files with a supported extension are considered (PDF, DOCX, XLSX, CSV, Markdown, text). A file is only
downloaded when its change tag differs from the last run, so a run over an unchanged source of 5,000 files reads
nothing but the listing.

**Credentials are never stored in the database.** S3 uses what boto3 finds on the server (environment variables,
a profile, an instance or pod role). Git uses the server's Git configuration and credential helper. Rotating a key is
an infrastructure change, not an app setting.

## Rules decide permissions

Every source has ordered **rules** that map a path to a department and a classification. The first match wins:

| # | Path | Department | Classification |
|---|---|---|---|
| 1 | `hr/**` | hr | internal |
| 2 | `finance/**` | finance | confidential |
| 3 | `legal/*.md` | legal | confidential |

`**` matches any number of folders, `*` and `?` stay inside one path segment, matching ignores case. A file that
**no rule matches is skipped and reported**. It is never put in a default department, because a wrong guess would
show HR files to everyone. Permissions come only from the rules, never from the file's name, metadata or content.
Rules are validated on save: an unknown department or classification is refused.

![Adding a source with three rules](screenshots/sync_source_form.png)

## What a run does

| The file… | The run… |
|---|---|
| is new | ingests it (parsing, chunking, injection scan, tables: exactly like an upload) |
| changed | uploads it as a **new version** of its document; the diff shows what changed ([DOCUMENT_VERSIONS.md](DOCUMENT_VERSIONS.md)) |
| went back to an earlier version's content | **restores** that version instead of adding a duplicate |
| was renamed or moved within the same rule (same content) | keeps the document and only updates the path |
| now falls under a rule with another classification | **reclassifies** the document in place: the index payload and the row change together |
| now falls under a rule with another department | removes the document and ingests it in the new department (versions don't cross departments) |
| no longer matches any rule | takes its document out of the index |
| was deleted | takes its document out of the index (all versions), unless deleting is turned off for the source |
| has the same content as another document | reports a duplicate; nothing is indexed twice |
| can't be parsed, or is over the upload limit | reports it as failed; the rest of the run continues ("partial") |

A **preview** (dry run) lists what would happen and changes nothing.

### The safety hold

An unmounted share or an expired bucket policy looks exactly like "every file was deleted". A run therefore
**holds its deletions** and keeps the documents when:

- the source lists no files at all, or
- every synced file is gone, or
- more than `SYNC_MAX_DELETE_FRACTION` of them (default 50%) are gone.

The report says so, and an admin can **Delete them anyway** (a run with `force`) once they've checked the source.

![A held run: the share came back empty, so nothing was deleted](screenshots/sync_held.png)

## Synced documents

The document list marks synced documents with their source. Their content belongs to the source, so the app
refuses a manual new version, restore or delete (`409`, naming the source and path); the next sync would undo it.
Dates (effective date, review-by) can still be set here.

![A synced document: the source, the locked editing and the change the sync made](screenshots/sync_document.png)

## Scheduling and replicas

Sources with an interval (15 minutes to a day) run in a background task in the API process that checks every 30
seconds. Several API replicas share the database, so each run first takes a **lease** on the source row (an atomic
`UPDATE … WHERE lease_until < now`): only one replica syncs a source at a time, and "Sync now" answers 409 while a
run is going. A crashed run's lease expires after 15 minutes. Set `SYNC_SCHEDULER=false` to run sources only by
hand (or from a dedicated worker).

## Settings

| Setting | Default | |
|---|---|---|
| `SYNC_ROOTS` | `["<DATA_DIR>/sync"]` | folder sources must be inside one of these (JSON list) |
| `SYNC_SCHEDULER` | `true` | run sources with an interval in the background |
| `SYNC_MAX_FILES` | 5000 | a source listing more files fails instead of syncing |
| `SYNC_MAX_DELETE_FRACTION` | 0.5 | the share of a source's documents a run may delete without `force` |
| `SYNC_GIT_ALLOW_FILE_URLS` | `false` | allow `file://` repositories (tests and local demos) |

In Docker, mount a share under `/app/data/sync/…` (or add its mount point to `SYNC_ROOTS`).

## API

All under `/api/admin/sync`, all need `manage_all_departments`: rules decide documents in every department, so a
department manager can't create sources even for their own department.

| Method | Path | |
|---|---|---|
| GET, POST | `/sources` | list (with the last run) and create |
| PATCH, DELETE | `/sources/{id}` | change; delete (`?remove_documents=true` also removes its documents, otherwise they stay as uploads) |
| POST | `/sources/{id}/run` | `{"dry_run": bool, "force": bool}`; returns the report |
| GET | `/sources/{id}/runs`, `/sources/{id}/files` | run history (with the changed files) and what each path became |

Creating, changing and deleting a source and every non-preview run are written to the audit log (`sync_source_*`,
`sync_run` with the counts and the documents it changed).

## Security

- **Folder sources can't escape their roots.** The location is resolved (`..` and symlinks included) and must be
  inside `SYNC_ROOTS`; symlinked files inside a source are skipped, and every read is checked again.
- **Git**: `https://` only (`file://` only when allowed); the URL comes after `--`; the branch name is validated (no
  `--upload-pack=…`); `GIT_ALLOW_PROTOCOL` blocks `ext::` and other transports; no prompts, no system config,
  timeouts; only regular files from `git ls-tree` (no symlinks or submodules).
- **S3**: bucket names validated; endpoint must be `http(s)://`; credentials from the server only.
- Synced files go through the same ingestion as uploads: size limit, parsers, **prompt-injection scan** (flagged
  chunks are quarantined at retrieval), and duplicate detection.
- The source's location and rules are admin input; the files are not trusted for anything but their content.

## Checked by

- 14 tests (`backend/tests/test_sync.py`): rule matching; first sync and preview; unchanged files not downloaded;
  edit → version → revert → restore, with retrieval following the current version; rename; reclassify (index payload
  included) and department move; deletes, the safety hold, `force` and deleting turned off; a rule no longer matching;
  duplicates and unparsable files; folder roots and symlink escapes; the scheduler and the lease; a real Git
  repository (`file://`); S3 with moto; the API with its permissions, the 409 on synced documents and the audit.
- Live runs: a real HTTPS clone from GitHub (and an unchanged second run), and S3 through boto3 against an
  S3-compatible HTTP server (moto) with SigV4: added, then a changed object → new version and a deleted object → removed.
- In Chromium: adding a source with three rules, preview, sync, an edited / renamed / deleted file, the held run
  when two folders vanished, recovery, the locked synced document, and a chat answer quoting the synced new version.
