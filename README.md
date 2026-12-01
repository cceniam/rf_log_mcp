# rf-log-mcp

Robot Framework result analysis MCP server reconstructed from the 0.1.0 wheel
and improved using real UniSystem execution logs.

## MCP tools

- `parse_result`: parse and index Robot Framework XML or JSON results.
- `index_result`: two-stage indexing; fast mode streams bounded metadata and
  deep mode materializes the complete execution model only when needed.
- `analyze_result`: parse and diagnose a result in one call, including semantic
  failure clusters, root-cause incidents, timeline, cascade chains, validation
  matrix, variable lineage, artifacts, and source references. Supports
  `triage`, `root_cause`, `audit`, and `full` modes.
- `scan_results`: fast directory-level triage before choosing files for full
  parsing.
- `analyze_latest`: select the latest, latest valid, passing, or failing result
  in a directory and immediately run `triage`, `root_cause`, `audit`, or `full`
  analysis. The response explains which newer candidates were skipped.
- `get_system_status`: inspect package/schema versions, normalized database
  counts, FTS availability, persistent and memory caches, and optional SQLite
  integrity without loading complete runs. Also reports experience-library
  status, evidence counts, feedback counts, and experience FTS availability.
- `learn_from_history`: aggregate incidents that recur in at least two distinct
  indexed runs into idempotent experience candidates. Re-running learning
  updates the same `scope + fingerprint` record and de-duplicates its evidence.
- `review_experience`: explicitly confirm, reject, deprecate, or return an
  experience for review. Confirmation requires a root cause, resolution, and
  independent verification statement.
- `search_experiences`: search the bounded local experience library by text,
  status, and scope. Confirmed experiences are the default result set.
- `recommend_experiences`: match confirmed experience against one current
  incident. Results include score components, match reasons, uncertainty,
  current-log evidence, and drill-down URIs; experience never changes the
  confidence derived from the current log.
- `record_experience_feedback`: idempotently record whether applying an
  experience succeeded or failed. Repeated negative evidence moves a confirmed
  experience to `needs_review`, removing it from default recommendations.
- `get_view`: read `summary`, `failure_evidence`, `validation_gaps`,
  `artifact_manifest`, `source_references`, `failure_group`, `incident`,
  `incidents`, `timeline`, `validation_matrix`, `data_lineage`,
  `three_way_comparison`, `failure_path`, `step_window`, or `tree`. The tree
  view supports `all`, `failures`, and `warnings` projections, query-bound
  cursors, and expandable compression of long successful iteration runs.
- `diagnose_failures`: group effective leaf failures while excluding expected
  failures handled by a passing Robot keyword.
- `search_messages`: search indexed Robot messages.
- `query_events`: jointly query nodes and messages by text, level, status,
  phase, kind, keyword, variable, test, and sequence range.
- `compare_runs`: report new, persistent, and resolved incidents and validation
  gaps plus the first semantically aligned divergence.
- `find_similar_incidents`: search bounded indexed history for exact and
  semantically related root-cause incidents, with deterministic scores,
  match reasons, and evidence URIs.
- `batch_analyze`: deeply analyze the latest result in each directory and
  aggregate recurring incidents across files. Selection can use `latest`,
  `latest_valid`, `latest_pass`, `latest_fail`, or `all`.
- `analyze_run_series`: report chronological status transitions and recurring
  incidents across executions.
- `inspect_artifact`: type-aware inspection for PDF, ZIP, JSON, CSV/TSV, XML,
  and text artifacts.
- `snapshot_artifacts`: persist bounded artifact summaries and SHA-256 evidence
  so cleanup after a run does not erase all provenance.
- `get_incident` / `get_failure_group`: retrieve stable evidence objects by ID.
- `get_evidence_pack`: retrieve a compact, drillable evidence bundle for one
  incident.
- `analyze_source_coverage`: map active Robot `CHECK` assertions to runtime
  execution and ineffective or missing validation.
- `get_rule_catalog`: inspect bundled and externally configured deterministic
  diagnostic rules.

## Controlled experience library

The experience layer is deliberately advisory:

- Automatic learning creates `candidate` records only after the same incident
  fingerprint appears in at least two distinct runs.
- `scope + fingerprint` is unique; evidence is unique per experience, run, and
  incident; feedback is unique per caller-supplied feedback key.
- Candidates are excluded from default search and recommendation until their
  cause, resolution, and verification have been explicitly confirmed.
- Recommendation first analyzes the current incident, then considers only
  confirmed experience in the same scope or explicit `global` scope. It never
  forces a cross-scope match and never raises current-evidence confidence.
- Every recommendation exposes uncertainty. Missing application feedback,
  negative feedback, global scope, and optional candidate use remain visible.
- Two negative applications, when failures exceed successes, move a confirmed
  experience to `needs_review`. Audit evidence is retained rather than deleted.

Complete logs remain the source of truth. The library stores normalized
signatures, compact provenance, review fields, and feedback—not full log copies.

## Architecture

```text
rf_log_mcp/
├── server/app.py              # FastMCP tool/resource bindings & lazy service wiring
├── services/                  # Application service layer (composed into RfLogService)
│   ├── base.py                # Shared caches, candidate discovery & derived analysis orchestration
│   ├── ingest.py              # Result parsing, fast/deep indexing, scanning & artifact snapshots
│   ├── analysis.py            # Views, root-cause diagnosis, event queries, comparisons & packs
│   ├── batch.py               # Latest-valid selection, batch triage & chronological run series
│   └── experience.py          # Advisory experience learning, review, search & recommendation
├── storage/                   # SQLite WAL persistence (composed into RunStore)
│   ├── connection.py          # Connection pragmas, schema init/validation & FTS5 setup
│   ├── sqlite_store.py        # Normalized runs/nodes/messages/errors & LRU cache
│   ├── cache_repo.py          # Persistent view cache, analysis cache & artifact snapshots
│   └── experience_repo.py     # Experience library, evidence, feedback & FTS5 search
├── parsers/                   # Input gating and Robot Framework XML/JSON adapters
├── domain/                    # Dataclass execution models and Pydantic MCP schemas
├── rules/default.json         # Versioned deterministic diagnostic rules
├── analysis_context.py        # Linear-time ancestry, iteration & assignment indexes
├── advanced_analysis.py       # Validation gaps, artifact inspection & source references
├── diagnostics.py             # Incidents, causal graph, timeline, lineage & divergence
├── source_validation.py       # Robot source CHECK plan vs runtime assertion coverage
├── scanner.py                 # Streaming directory-level triage scanner
├── views.py                   # Tree projections, step window, failure path & summary builders
└── utils.py                   # Shared token estimation, text truncation & keyword normalization
```

## Development milestones (historical)

The sections below summarize internal milestone increments merged into the
current `0.2.1` release.

### Milestone 0.3.0 improvements

- Scans an entire result directory in one MCP call and identifies malformed
  files, failed runs, passing runs with internal FAIL messages, unstable
  repeated-run groups, and latest results.
- Supports `latest_only`, pagination, and response budgets during directory
  triage.
- Avoids a full XML probe pass and reuses the service-computed content hash
  during full parsing.

- Preserves keyword arguments, assignments, execution phase, and handled-failure
  state in the normalized model.
- Groups duplicate effective leaf failures and reports their test impact.
- Separates suite-level failures from test-local failures and ranks broad-impact
  causes first.
- Guarantees that `step_window` retains the selected node when enforcing a token
  budget.
- Compacts suite/tag statistics so `summary` can honor its response budget on
  large runs.

### Milestone 0.4.0 improvements

- Groups dynamic assertion messages by business field and difference shape.
  Whitespace-only differences remain separate from suspected parser column
  shifts, while complete occurrences remain available through
  `failure_evidence`.
- Reconstructs the latest values of variables referenced by a failing
  assertion within the same loop iteration.
- Audits validation effectiveness and reports `EMPTY_EQUALS_EMPTY`,
  `PARSE_FAILED_THEN_SKIPPED`, and `REQUIRED_OPERAND_EMPTY` instead of treating
  a Robot PASS as sufficient evidence.
- Extracts absolute artifact paths from arguments and messages, then reports
  current existence, size, modification time, and evidence references without
  parsing large artifacts by default.
- Captures native Robot test source locations. With `source_path`,
  `analyze_result` also resolves local Robot keyword definitions and Python
  calls embedded in `Evaluate`, including one level of relevant internal
  helper calls.
- Keeps every failure-cluster and validation-gap summary in the default
  1,200-token response. Repeated examples and secondary evidence are removed
  first and remain queryable through detailed views.

### Milestone 0.5.0 improvements

- Separates symptom groups (`group_id`) from root-cause incidents
  (`incident_id`). Related parser column shifts and repeated connection
  symptoms are aggregated without hiding the original failure groups.
- Identifies the first anomalous producer, builds a chronological failure/gap
  timeline, and links explicit cascade incidents to earlier root incidents.
- Produces a per-field validation coverage matrix, including planned,
  effectively executed, failed, vacuous, and skipped checks plus same-source
  oracle warnings.
- Traces variables backward through iteration-scoped assignments and expression
  dependencies. Python source tracing now follows relevant internal calls
  recursively and returns `depth` plus `call_path`.
- Reports artifact lifecycle state and provides an explicit
  artifact-observation / parsed-value / system-value comparison view.
- Adds a shared `AnalysisContext`: node ancestry, descendants, messages,
  iterations, and assignment histories are built once. Derived analysis is
  cached, unchanged file paths bypass repeated SHA-256 work, and SQLite
  connections are closed after each operation.
- Token targets are soft. The service removes expandable evidence first, sets
  `target_exceeded` when necessary, and never deletes returned incident or
  validation-gap summaries just to meet a number.

### Milestone 0.1.1 / 0.2.x consolidation

- Adds a conservative incident causal graph. Every causal edge states its
  evidence; competing roots and unexplained symptoms remain visible.
- Moves diagnostic signatures into versioned JSON rules and supports optional
  external rule files through `RF_LOG_MCP_RULES`.
- Compares active Robot source validation with runtime assertions, including
  conditional checks that never ran and empty-equals-empty false passes.
- Adds assignment provenance (`artifact_parsed`, `system_api`, `derived`, or
  runtime), first actionable run divergence, and incident evidence packs.
- Persists lightweight artifact snapshots, analyzes run histories, and avoids
  accidentally selecting a newer malformed or empty output through
  `latest_valid`.
- Adds fast/deep two-stage indexing, persistent versioned derived-analysis
  cache, SQLite FTS5 trigram message search, and structural indexes.
- Keeps token reduction evidence-first: repeated examples are compacted before
  root incidents, validation gaps, causal uncertainty, or drill-down URIs.
- Absorbs the GitHub 0.2.0 execution-tree model while retaining the diagnostic
  extensions: RUN-root navigation, IF/FOR/TRY/VAR details, failure/warning
  projections, iteration grouping, and cursor integrity.
- Uses `runs`, `nodes`, `messages`, and `errors` as the only run-data source;
  removes the duplicated full-run payload and redundant test table while
  retaining FTS, artifact snapshots, view cache, and analysis cache.
- Rejects obsolete databases with explicit rebuild guidance instead of
  carrying migration branches. Detects incomplete or changing XML/JSON inputs
  before committing a run, and reports precise selector errors.
- Keeps lightweight views lightweight: `summary`, `tree`, `failure_path`, and
  `step_window` no longer build diagnostic ancestry and assignment indexes.
  Node detail and diagnostic JSON stores only meaningful fields using compact
  encoding; full analysis still materializes and reuses `AnalysisContext` on demand.

## 0.1.0 to 0.1.1

| Area | 0.1.0 | 0.1.1 |
|---|---|---|
| Entry analysis | Parse, summary, failure path, step window, message search | Fast/deep indexing plus single-call diagnosis and evidence packs |
| Root-cause model | Raw failure navigation | Stable incidents, declarative rules, causal graph, competing roots |
| Validation | Robot status only | Source-plan/runtime mapping and false-pass/skipped-check detection |
| Evidence | Log nodes/messages | Provenance, deep source calls, artifact snapshots and three-way values |
| Multiple runs | None | First divergence, latest-valid selection, directory series and trends |
| Query | Message `%LIKE%` search | FTS5 message search and structured node/message query |
| Performance | Repeated scans and reconstruction | Streaming fast index, shared indexes, persistent versioned cache |
| Token behavior | Per-view trimming | Soft targets preserving causes, gaps, uncertainty, and drill-down URIs |

Run with:

```powershell
python -m rf_log_mcp
```

PDF text extraction is optional. Install it only when needed:

```powershell
python -m pip install "rf-log-mcp[pdf]"
```
