# GitHub project memory

Project memory uses a private GitHub repository, with one folder per project at
`projects/<project_id>/` initially, or its renamed folder below. Enable it with
`AGENT_MEMORY_REPO=owner/repository`,
`AGENT_MEMORY_BRANCH=main`, and `AGENT_MEMORY_TOKEN_SECRET` set to a Secret Manager
version resource (`projects/<gcp-project>/secrets/<name>/versions/latest`).
Set `AGENT_MEMORY_MODEL` to a model supporting forced tool choice (default: `claude-opus-5`).
The deployed `claude-opus-5-5` rejected forced tools in live verification; routing and analysis
can keep using that model. Initialize the branch before use. Give its fine-grained GitHub token Contents read/write
on this repository only and give the control service access to the secret. Tokens are
cached for ten minutes and must never be passed to workers.

The store reads an immutable GitHub snapshot and commits with an expected branch head.
Conversation source reads reuse the authorized snapshot already loaded for the routing slice,
including its commit pin. Reading several recipes does not reload the full project for each
file; binary assets are fetched by their verified blob IDs. Missing or temporarily unavailable
sources are reported to the conversation as unavailable so it can explain the gap or retry.
Concurrent changes to different files survive; conflicting updates go under
`_unmerged/<event>/<path>` for review and compaction. Unavailable reads return no memory;
failed writes raise so the caller can retry. Logs contain IDs, counts, and outcomes,
never file contents.

Allowed files: `PROJECT.md`, `INDEX.md`, `conventions.md`, `open.md`, `lessons.md`,
`data/*.md`, `results/*.md`, and `recipes/*.{md,py,R,sh}`. Markdown entries require
`type:`, `source:`, and `status:` headers, except the guide and index. Default limits are
12,000 index characters (hard limit), a 6,000-character active-index target, 16 KiB per Markdown entry, 100,000 guide bytes, 64 KiB per recipe,
500 files, and 4 MiB per project, including archives and generated indexes. Secret-like content and unsafe paths are rejected.

The active service sets `AGENT_MEMORY_FILE_KB=18` (18 KiB). This preserves an existing
17,432-byte proposal without truncating it; the complete note still fits the 32,000-character
writer context and crosses the automatic compaction threshold. The API passes this configured
limit to new workers. A rejected save remains pending until its full proposal can be committed
and verified; changing a budget does not mark it complete or regenerate accepted content.

Run the live store check with `.venv/bin/python tools/memory_smoke.py`. For local setup,
`--github-cli` uses the existing GitHub CLI login without printing or saving its token.
The check writes only to `projects/_smoke/`, checks read-back and conflict preservation,
prints commit IDs, verifies paged archives and exact originals, then explicitly removes the
isolated test folder using a head-fenced administrative commit. Ordinary writers cannot erase archives.

Administrators can edit files in GitHub or use `git revert <sha>`; edits take effect on
the next read. Purging Git history with `git filter-repo` and a force-push is a human-only
operation. Anything said about a project, in a DM or a channel, may be remembered for
everyone using that project, and repository readers can see it.

## Active entries and retained originals

The application generates `INDEX.md` from every active entry, appending a cleaned title from
its first Markdown heading or body line (at most 80 characters). Script recipe links and archive
pages keep their existing format. All entries remain active while the index fits
`AGENT_MEMORY_INDEX_CHARS=12000`. Above `AGENT_MEMORY_INDEX_TARGET_CHARS=6000`, the compaction
model chooses entries to merge or demote. Core files and enabled ambient recipes stay active.
Fixed-order archiving (changed entries first, then prior index order) is only a logged backstop
above the hard limit; it preserves each demoted entry's exact bytes.
`archive/INDEX.md` links to bounded `archive/index-0001.md` pages. Every overwritten or deleted
entry is retained at `archive/<sha256-of-original-path-and-content>/<original-path>`.
This includes recipes, conflict copies, guide updates, and entries demoted by compaction.
The original path, provenance headers, and exact contents remain available. Repeating a version
reuses its archive object; same-named entries from different directories cannot collide.

The active index excludes archived originals. The 12,000-character router budget stays unchanged.
Conversation and worker preloads contain `INDEX.md`, `open.md`, `conventions.md`, `lessons.md`
and `THREADS.md`, in that order. Whole files are supplied while they fit; the first cut stops
at a line boundary and names its path and the remaining unread core files. No topic bodies are
preloaded or ranked by shared words. Conversations select entries with `read_sources.memory_paths`;
workers read them under `knowledge/`. Archive text is never automatically injected. Workers can Read the archive pages or Grep
`knowledge/archive/`, and users can request `memory archive/INDEX.md` or a specific archived path.
Archives can contain superseded facts: check the current entry and provenance before reuse.

All normal writers use the same atomic archive/index policy. They cannot edit archive entries.
If an update plus its retained originals cannot fit the hard storage ceiling, it is rejected
without removing any originals. Compaction does not free retained storage or purge history;
capacity exhaustion requires an operator's reviewed retention/capacity decision.

## Project renames

The owner’s `rename <project> <new-name>` command updates the registry name, then
atomically moves its GitHub memory to `projects/<new-name>/` and updates the guide
heading before reporting completion. The control-plane index `.mica/projects.json`
maps the stable project ID to that folder. If a folder belongs to another project,
Mica adds a stable suffix instead of mixing their memory. Access grants, conversation
checkpoints and saved run IDs remain unchanged.

Transient GitHub failures retry the same rename. A monotonic name revision prevents
an older retry from undoing a newer rename, and in-flight worker proposals resolve
the current folder when committed. Historical snapshots resolve the mapping at their
original commit. Deploy the mapping-aware API and drain older writers before migrating
an existing folder; do not move memory by hand without updating the index.

Project snapshots resolve the project subtree at an exact commit, then read its complete Git
tree metadata in one request. Truncated, mismatched or oversized listings are rejected; file
contents retain their existing commit, hash, size and validation checks. This avoids deeply
nested GraphQL metadata queries timing out as thread history grows.

## Turns and viewing memory

Each eligible terminal turn has one writer: a bounded tool-based editor for chat, or the worker's
workspace proposal for computation. `init` commits its guide immediately. Workers receive
an immutable snapshot in the request, edit `knowledge/`, and return a proposal through GCS;
they never connect to GitHub. Recovery keeps the same snapshot and any pending edits.
New turns read the current repository head. Editing memory or sharing another project does
not reset SDK sessions, messages, attachments, or saved working directories.

Use `memory` for the index and active work (or a file listing until an index exists), `memory conventions.md` for a file, or `brief`
for the guide. Correct mistakes in plain language. `remember` and `forget` requests edit memory
through the conversation; they are not separate memory commands.
Memory saves run silently; use `memory` or `brief` when you want to inspect saved content.

The conversational editor allows up to 16,384 output tokens and 240 seconds for full-file
replacements plus thread prose. The enclosing save has 270 seconds, its Cloud Tasks dispatch
300 seconds, and its lease 330 seconds, leaving time for commit/verification and preventing
an overlapping writer after an interrupted dispatch. Token-truncated output is rejected as `output_limit`, retaining
the original pending turn for retry; it is never committed or marked saved.

The conversational editor has its own `AGENT_MEMORY_EDITOR_CHARS=32000` file budget,
separate from router context. It reserves the complete `open.md`, required repair paths and
titled index, then includes core files that fit. Other entries are read on demand. Before creating
a topic, the model reads entries that may already cover it and corrects them instead.
Failed turns receive only the pending-work and lessons files and have no read tool. Existing
files may be replaced only when their complete contents were supplied or successfully read.
Required files are never truncated: when they exceed the configured budget, that save's budget
grows to hold them whole, up to 128,000 characters. Required files beyond that ceiling end the
save with a recorded `context_limit` skip and one failure report; it is not redispatched, and
its cached source is retained.

The editor and compaction share one read loop: at most two rounds of `read_memory_files`,
up to eight paths per round, then the final tool is forced. Reads use the cached base snapshot
and return complete files; an over-budget file returns `context_limit` without any partial text.
The complete loop shares the caller's existing deadline (240 seconds for editing, 100 for
compaction) and consumes one persisted attempt. File budgets count serialized characters,
including escaped Unicode. A failed or unavailable read never authorizes a replacement.

Rejected model proposals retain a safe validation reason for the next attempt. An attempted
edit to an omitted existing topic prioritizes that complete file on retry. Inputs from older
editor versions, and rejected inputs being repaired, refresh the project snapshot and thread
coverage together while preserving the original request, reply, date and speaker. Accepted
proposals and worker proposals retain their original merge base and are never regenerated.
This also repairs previously queued conversational saves without deleting their cached evidence.

A conflict remains unresolved across retries even when its preserved copy has not changed.
Conversational saves reconsider only the conflicting paths against current files, within the same
three-attempt budget. Already accepted edits and the original thread entry remain intact.
When a reviewed replacement matches the current snapshot, its conflict copy is archived with
the update. A verified thread entry alone cannot establish that a conflicting project edit saved.
Worker proposals have no repair step and keep their fixed base, so a retry can only re-create
the same conflict. Once its `_unmerged/` copies and thread entry verify, a worker save completes;
the receipt lists those copies and maintenance reconciles them. Rejected worker paths still retry.

Attempts are persisted before each model call, with at most three attempts per save per hour.
Further queue retries during that window keep the save pending without another model call or
duplicate application failure report. The existing maintenance redispatch recovers exhausted
queues. Logs include the stage and a fixed validation reason, without model text or credentials.

## Shared thread memory

Project conversation memory is shared with every member of that project, including summaries
of DMs, channels and email. Repository readers can also see it. Memory contains attributed
paraphrases, never verbatim message logs. The four most recent exchanges remain in the GCS
checkpoint as temporary working context. Commands and cancelled turns do not add memory.

Each project has an application-generated `THREADS.md` overview and a folder under
`threads/<thread-key>/` containing `summary.md`, `log.md`, older `log-NNNN.md` pages, and
`scripts/`. Small retained outputs live in `outputs/turn-N/`; `outputs/MANIFEST.json` records
copy receipts and reasons a source was retained. Model-authored thread content is a compact
entry and summary. The application supplies identity, sequence, event id and summary coverage.
Workers call `record_turn` with the thread prose schema before finishing, including init surveys.
The tool validates the fields and atomically writes `knowledge/threads/<this-thread>/turn.json`
without following links. A later call replaces this turn's previous record. Direct file writes
from resumed sessions still work, and proposal collection and recovery use the same file.
Other threads are read-only. The Stop hook gives at most two short reminders to call the tool.

Memory saves run after delivery. A late save appends its event once, even if a newer turn saved
first. A newer summary cannot discard the previous summary's covered events. Readers include
entries not covered by the summary regardless of their sequence, including entries in older
log pages. Within prompt limits, the newest fitting uncovered entries appear in chronological
order. Prompt limits produce explicit continuation paths rather than a claim of complete
coverage. Thread log pages preserve each compact event; Git history preserves replaced summary
and script versions without duplicating the growing log into the project archive each turn.

A save is pending before its first queue dispatch. A read-back must verify the compact entry
and script manifest before the event is marked done. Pending proposals live under
`projects/_threads/<thread>/pending/<event>/`, outside expiring task transport. Daily maintenance
re-dispatches pending saves with a new task id and reports saves pending for more than 24 hours.
Capacity rejection, conflicts and unavailable GitHub never block the user's completed turn or
silently discard its recovery handoff. Rejected scripts retain their source and a reason.
Failed routed turns may update pending work in `open.md` and evidence-based lessons in
`lessons.md`. New failure lessons start with `Unverified (failed <date>):` and describe only
what was attempted and how it failed. Thread entries retain attempted methods with
`success: false`; scripts and unreviewed failed-worker workspace edits are discarded. Partial
results are not promoted as verified findings.

The router reads project context before thread context and recent exchanges. `read_sources`
accepts `memory_paths` for project files and cross-thread lookup under its existing 384 KiB
content budget. `history_query` and `history_event_id` search the current thread's GitHub log
pages in `github` and `github_only` modes, with bounded pages and exact-event reads. The latter
mode never falls back to retired GCS transcripts. Native and legacy search match casefolded
whole words. A query with no matches returns an outline of up to 20 recent entries, with event
IDs, dates, success status and paraphrases of at most 160 characters, for an exact-event lookup.
Legacy outlines cover the current 100-record storage page and retain its next-page offset;
records lacking a date or paraphrase use an unknown date and a status-only description.
Recent and recalled original event receipts
can supply prior tool parameters for the same requester, project and thread; remembered values
do not carry forward access grants or action approvals. Workers receive bounded text snapshots,
including log pages, and the current
thread's scripts. GitHub requests fetch tree metadata first and selected text in batches;
other threads' scripts and all output blobs are excluded. Explicit artifact reads verify blob
identity and byte counts. Workers receive no GitHub credential. The working archive supplies
`code/` while available; otherwise the current thread's GitHub scripts restore it.

Thread limits are separate from the project's 4 MiB/500-file text limits:
`AGENT_THREAD_TEXT_KB=4096`, `AGENT_THREAD_MAX_FILES=4000`,
`AGENT_THREAD_SUMMARY_KB=64` (including coverage metadata), `AGENT_THREAD_LOG_KB=32`,
`AGENT_THREAD_SCRIPT_KB=256`, `AGENT_THREAD_SCRIPTS_KB=2048`,
`AGENT_THREAD_OUTPUT_KB=1024`, and `AGENT_THREAD_OUTPUTS_KB=20480`.
Thread text and file caps apply per project; script/output caps apply per thread. Snapshots and
proposals also have bounded transport envelopes. Storage exhaustion requires an operator
capacity decision; compaction does not silently purge history.

## Thread migration and retention

`AGENT_THREAD_MEMORY=dual` is the coordinated-release default: write GitHub and legacy GCS
history, read legacy thread context. `github` reads GitHub while continuing both writes, so
rollback to `dual` preserves the history written during that phase. `github_only` stops GCS
history reads/writes and enables verified expiry. It requires a fresh operator cutover receipt;
retention markers for rejected artifacts cannot excuse missing conversation history. Do not
roll back from `github_only` expecting new turns to exist in GCS history.

Preview every existing project thread, including inactive threads, before importing:

```bash
.venv/bin/python tools/memory_import.py --bucket ARTIFACT_BUCKET --threads
.venv/bin/python tools/memory_import.py --bucket ARTIFACT_BUCKET --threads --apply
```

Use `--project PROJECT_ID --thread THREAD_KEY` to scope a rehearsal. The preview reports
history and checkpoint-only counts, raw-input and cumulative-context token estimates, and
maximum model calls; model pricing determines actual cost. Apply
uses the configured memory model and credential. It caches paraphrases, records source
versions/hashes, verifies imported events and scripts, and is safe to repeat. A changed source
or resumed thread requires rechecking coverage. Unknown legacy speakers stay explicitly unknown.

Script migration reads archive members without extracting a workspace. Defaults bound a scan
to 64 MiB compressed (`AGENT_THREAD_ARCHIVE_SCAN_MB`), 128 MiB expanded
(`AGENT_THREAD_ARCHIVE_EXPANDED_MB`), 10,000 members, and 30 seconds
(`AGENT_THREAD_ARCHIVE_SCAN_SECONDS`). Oversized archives are not downloaded. Valid scripts
found before a limit can be saved, but the archive remains with a retention reason. A rejected
archive never blocks verified conversation import and never receives deletion authorization.
New GitHub-only threads establish coverage from verified native event receipts; raw legacy
history still requires its own import receipt.

After the read-mode soak, use `tools/memory_import.py --bucket ARTIFACT_BUCKET --verify-cutover`
to recheck exact checkpoint generations, imported content, active/recovering work, and pending
saves. At the quiet cutover boundary, add `--apply` to persist a complete report at
`projects/_registry/thread-memory-cutover.json`. Set `AGENT_THREAD_MEMORY_CUTOVER_AT` to that
report's exact `checked_at` value when enabling `github_only`. A stale migration report or a
missing/mismatched cutover receipt cannot enable this mode. The operator step does not modify
the service itself.

The existing authenticated daily maintenance route moves Mica-created run outputs after
`AGENT_THREAD_OUTPUT_AGE_DAYS=10`, subject to the per-file and per-thread caps. It never moves
`outputs/gcs/` or user destinations. `AGENT_THREAD_EXPIRY_DAYS=30` begins only after a verified
copy exists. Deletion rechecks the GitHub content and exact GCS generation. A thread intake
lease and terminal-state check protect cleanup from new, active and recovering work.
Each maintenance pass rotates through at most five threads and four workspace archives per
thread. Archive verification uses the same scan limits as import; uncovered threads are skipped.
Artifact maintenance has a 90-second budget including coverage checks, with at most 30 seconds
per thread. An exhausted budget retains sources, releases the intake lease, and advances past
visited threads for the next pass. Durable receipts preserve completed copies; the response
sets `memory_sweep_deferred=1` when work remains because of a timeout. Slow coverage defers the
entire sweep without authorizing any deletion. These budgets fit the existing daily scheduler.

A workspace archive gets an expiry receipt only when every retained script and output has a
matching GitHub copy. Unmatched/oversized members and legacy SDK transcripts keep the source
archive. After expiry, an inactive current pointer is conditionally detached before deleting
its exact generation; the next worker restores scripts from GitHub. Imported history deletes
only with a matching compact-event receipt. No Terraform, secret, IAM or bucket-lifecycle
change is part of this workflow.

## Compaction and operations

After a turn, maintenance is eligible for unresolved conflicts, superseded entries, entries
above 85% of their individual limit, quarantined invalid files, an outdated generated index,
or an index above its target. Archive growth is not compaction pressure.
Maintenance works within 24,000 serialized context characters, keeping each conflict and its
canonical entry together. Pending thread summaries and conflict groups take priority. Index
pressure supplies titled rows, provenance headers, sizes and current/target index sizes, with
no entry bodies. Inventory rows are paged when needed, reserving room for on-demand reads.
The model demotes stale, superseded, narrow or duplicate entries, or merges related entries,
while keeping verified data facts and current results active. Replacements require a complete
supplied/read file; demotions require an active non-core, non-required entry. Originals are
archived by application code even when a model merge omits a fact. Index cleanup must produce
an index within the target before committing. A shortfall receives the exact remaining character
count and can be repaired using unused calls within the same three-call, 100-second loop.
Repairs force the final tool and do not extend read, attempt or hourly budgets. A proposal that
still misses the target is rejected without any partial commit; protected entries stay active.

A project lease coalesces concurrent tasks. Content fingerprints ignore unrelated projects'
commits. Model attempts are persisted before calls: at most two attempts per input and three
model loops per project per hour, with a ten-minute cooldown between new inputs. Pending work resumes
after the budget window. Cached proposals survive transient commit failures. Invalid, oversized,
or truncated output is terminal for that input; it is never repeatedly purchased on retries.
A changed project snapshot supersedes a proposal before commit. Maintenance remains silent.

Controls: `AGENT_MEMORY_COMPACTION_ENABLED=false` stops maintenance alone;
`AGENT_MEMORY_COMPACTION_CHARS`, `AGENT_MEMORY_COMPACTION_ATTEMPTS`,
`AGENT_MEMORY_COMPACTION_CALLS_PER_HOUR`, and `AGENT_MEMORY_COMPACTION_COOLDOWN_SECONDS`
configure the bounded defaults above. Do not pause the shared analysis queue to contain memory.
Firestore connector state `memory-maintenance:<project-id>` records pending work, counters,
cooldown and outcome; `memory-maintenance-lock:<project-id>` is the short lease. GCS task state
under `tasks/slack-analysis/memory-compaction-v2/<project-id>/` caches inputs, attempts and output.
These records are diagnostics, not the authoritative memory store.

Deploy the archive-aware API and workers together. `AGENT_MEMORY_ARCHIVE_AFTER` is a Unix timestamp
(default 0) used for the first rollout: set it beyond the previous API request timeout plus a
safety margin. Until then, maintenance is disabled and normal writes use the previous layout;
originals remain in Git history. After activation, every new replacement uses the archive policy.
Once archive files exist, rollback must retain archive-compatible API and workers.

For migration, set the memory environment variables and run
`.venv/bin/python tools/memory_import.py --bucket <artifact-bucket>` to preview, then add
`--apply` once. Only existing GCS project guides are imported; GitHub guides are never
replaced. Repeating the import is safe. Legacy GCS objects can remain for rollback but are
no longer read during turns.

Verified folder layout belongs in the guide's `Data` section, where the router sees it on every
turn, rather than in compactable `open.md`. To create a missing guide from existing memory,
select reviewed, verbatim layout excerpts explicitly:

```bash
.venv/bin/python tools/memory_import.py --bucket <artifact-bucket> \
  --layout-from-memory <project-id> \
  --layout-fact 'open.md::Raw exports: `raw_outputs/raw/<TMA>/`'
```

Repeat `--layout-fact` for additional facts and add `--apply` after reviewing the preview.
Excerpts must occur in the current memory snapshot. The importer preserves the source files,
skips existing guides, and uses the normal conflict-preserving commit path with source `import`.
Do not select hypotheses, results, or counts for a layout guide.

Set `AGENT_MEMORY_AUTO_EDIT=false` to suspend background writes and compaction (explicit
`init` still saves a guide). Unset `AGENT_MEMORY_REPO` to disable all GitHub memory.
Inspect `memory_read`, `memory_commit`, `memory_editor`, and `memory_compaction` logs for
IDs, counts, and failure types. Transient failures return 503 for bounded Cloud Tasks retries. Terminal compaction validation
failures return success to acknowledge the task and log `exhausted:<rule>`. Inspect `deferred:*`,
`superseded`, `already_complete`, and quarantine/oversized-group outcomes before intervening.
Invalid repository entries stay quarantined for administrator review; their contents never
reach the model.

See [staging verification](project-memory-staging.md) for deployed commit IDs,
live save/recall and compaction evidence, and known verification limits.

## Detailed results and session imports

Memory preserves the definitions needed to reproduce, cite or extend a result: the grouping
rule and threshold, unit of analysis and n, test/model, covariates and correction, input file,
script version, date and attribution. Unknown qualifiers stay explicitly unknown. Concise
entries remove repetition, not evidence. Split entries by topic when they reach the file limit.
Chat edits navigate the titled index and read complete entries within a bounded working set;
they cannot replace unseen existing files. New topic files and corrections in `results/` are supported.
The project-knowledge skill guides ordinary turns to retain result definitions. Session-import
passes receive up to two reminders to add the exact `## Definitions` heading to changed results;
ordinary turns are not blocked by that heading check. Content, path, size and thread-persistence
validation remains authoritative.

In an enabled project's Slack DM, send `import session`, then use the upload card to select a
Claude Code `.jsonl` file. Optional highlights are one per line (ten maximum, 300 characters
each); the optional follow-on request runs after the import review is posted. An import request
with one attached `.jsonl` starts intake directly. Email and channel imports are unavailable.
Everyone with project access can use the original session, so remove secrets and patient
identifiers before uploading. There is no user-facing deletion command in this release.

`AGENT_SESSION_IMPORT_PROJECTS` accepts a comma-separated list of project IDs or `*` to enable
imports for every current and future project. Empty disables new imports. Global enablement
still requires the uploader's existing project access and a private Slack DM; it grants no
additional access. Existing imports can finish if the setting changes, but every
pass and delivery rechecks the uploader's current project access. Import passes require project
membership and do not receive a data-output write grant. They preserve ambient jobs' separate
owner and event-grant requirements.

The intake task validates UTF-8 session records and enforces the smaller of the attachment cap,
100 MB, and `AGENT_SESSION_PROJECT_MB`. It stages the upload using ordinary attachment intake,
then copies it to `projects/<project-id>/sessions/<import-id>/session.jsonl`, verifies its hash
and size, and publishes `meta.json` last. This project source is outside the temporary uploads
and thread-expiry prefixes. Same-project duplicate hashes reuse the earlier import thread.
Operators can remove an exact source prefix on request; retained memory claims and already
running workers require a separate, explicit cleanup decision.

The bundled renderer never runs imported commands. It retains stable record/block anchors,
text, tool calls, short results and relevant long-result context, and records captured script
versions. Literal writes and supported heredocs can be reconstructed; other edits remain
explicit diffs or commands, with unavailable versions labeled as such. Individual JSONL
records above 8 MB are rejected rather than silently skipped. `--stats` reports malformed
records and rendered size; `--from` and `--max-chars` select a reproducible slice.

Each pass uses the ordinary CPU worker gates and per-turn model budget. Defaults are 200,000
rendered characters (`AGENT_SESSION_IMPORT_SLICE_CHARS`) and ten attempts per run
(`AGENT_SESSION_IMPORT_MAX_PASSES`). A model-budget stop retries its slice once at half size,
counting against that limit. Other failures or exhausted attempts leave the import incomplete;
Continue authorizes another bounded run from the last verified boundary. Earlier committed
passes survive both failed later passes and failed follow-on requests.

Reviews travel with the durable memory proposal. The controller verifies paths at the saved
commit, distinguishes saved, already present, conflict copies and rejected entries, and binds
highlight coverage to the application-issued IDs. A missing review does not discard valid
memory changes, but stops continuation and marks highlights unchecked. Import partial saves
finish with a reported partial outcome instead of repeatedly retrying accepted changes.
Per-pass review receipts are retained alongside the source. The card update and reconciled
Slack outbox precede the next pass or follow-on request.

Later workers receive newest project sessions first, within `AGENT_SESSION_PROJECT_MB`
(default 200 MB); an active import's source takes priority. Each source is rechecked against
its project, size and hash, and stale session folders are cleared before materialization.
The router lists available sources so it can request a worker to inspect session anchors.
The original source remains available when a detail was missed by the memory import.
