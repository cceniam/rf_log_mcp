# Real-log validation

## 0.5.0 AssetManagement root-cause validation

`D:\app01Log\TS_BAS_AssetManagement_G6_3.60.4.39.2.4.2.9.16\output-20260729-165848.xml`
was analyzed together with its Robot source and preserved PDF artifact.

- 11 effective leaf failures were preserved as four precise symptom groups and
  aggregated into six incidents. Two separate column-shift symptom groups
  (model and slot) are joined into one parser/mapping incident, while
  whitespace-only differences and validation gaps remain distinct.
- Validation auditing found 27 non-effective checks: nine empty firmware
  comparisons that passed, nine capacity comparisons skipped after a parser
  returned `None`, eight remaining-life checks skipped with one empty operand,
  and one model check skipped with one empty operand.
- Artifact lifecycle tracking reports that `serverReport.pdf` and the temporary
  ZIP existed during the run but are now absent (`removed_after_run`). This
  avoids incorrectly presenting a historical artifact as currently available.
- Source tracing resolved the Robot comparison keyword and followed
  `FIST.parse_server_report` to `_sr_parse_disk`.
- The first anomaly is now the `Evaluate` assignment that produced
  `${cap_result}='None'`, rather than the later NOT RUN guard. The validation
  matrix measured 141 planned assertions, 108 effectively executed checks,
  nine vacuous passes, and 18 checks skipped because required input was
  unusable.
- First full advanced analysis measured approximately 0.56 seconds in the
  validation environment; a following root-cause call on the same unchanged
  file measured approximately 0.008 seconds from shared caches.

## 0.5.0 directory and comparison validation

The latest result in each of the 16 directories below `D:\app01Log` was deeply
analyzed (107.19 MB and 84 candidate result files before latest-only
selection).

- 16 latest files analyzed: 12 PASS, 4 FAIL, 0 parse errors.
- 22 cross-file aggregate incident fingerprints were produced.
- Passing results with validation gaps were retained instead of being hidden by
  their PASS status.
- The uncached directory pass completed in approximately 17.3 seconds and
  returned about 3,641 estimated tokens before later 0.5.0 batch compaction.

Comparing AssetManagement `output-20260729-165848.xml` with
`output-20260729-172223.xml` completed in approximately 0.24 seconds:

- Four persistent incidents were matched by stable fingerprint.
- Slot whitespace and empty-firmware-validation incidents were resolved.
- No new incident was introduced; one validation-gap type was resolved.

The 13.9 MB UserManager sample was also revalidated:

- Initial XML parse measured approximately 4.2 seconds.
- Advanced incident analysis measured approximately 0.7 seconds.
- 22 semantic symptom groups were aggregated into 11 root/cascade incidents.
- Unchanged-path and derived-analysis caches reduce repeated analysis to a
  small fraction of the first call.

## Samples

### AssetManagement series

Five executions under
`D:\app01Log\TS_BAS_AssetManagement_G6_3.60.4.39.2.4.2.9.15` were used.

- One truncated XML is rejected as incomplete.
- A two-occurrence disk-count failure is grouped into one cause.
- Three failures are grouped into two causes: repeated disk-model whitespace
  mismatch and one disk-health mismatch.
- The next run contains only the repeated model mismatch.
- The final passing run produces zero failure groups.

### G5_R4950

`C:\Users\fys47988\Downloads\6\6\1\G5_R4950.xml` is a 55.8 MB Robot result:

- 166,347 normalized nodes
- 59,845 messages
- 28 failed tests
- 802 raw FAIL messages
- 646 handled/expected leaf failures
- 159 effective leaf failures with explicit evidence
- 46 deduplicated failure groups

With a 1,200-token budget:

- The original summary was approximately 2,752 tokens and returned only one
  failed test.
- The improved summary is approximately 775 tokens and returns five failed
  tests plus a continuation cursor.
- `diagnose_failures` is approximately 1,109 tokens and first reports the two
  suite-level failures affecting all 28 tests, followed by test-local causes.

The selected-node regression was also reproduced against a failing `Evaluate`
step. The improved `step_window` retained the selected node, its argument,
assignment target, phase, and adjacent FAIL message after budget reduction.

## Full `D:\app01Log` corpus

Version 0.3.0 was validated against every result below `D:\app01Log`:

- 77 XML files, 108,512,620 bytes
- 74 test results: 30 PASS, 43 FAIL, and 1 SKIP
- 697 raw FAIL messages
- 2 zero-byte malformed XML files
- 1 well-formed result containing zero tests
- 21 passing files containing internal FAIL messages
- 4 repeated-run groups containing both PASS and FAIL outcomes

The new `scan_results` directory triage completed in approximately 1.3-1.6
seconds. With the default 1,600-token budget it retained five module summaries
and twelve directly actionable file paths. A 900-token response retained five
module summaries and four file paths. Cursor offsets were verified after
budget-driven item removal.

All 43 failing files were then fully parsed with Robot Framework in 11.77
seconds. Every failing result produced at least one diagnostic group:

- Two FirmwareUpdate files that previously returned no leaf evidence now report
  `structural: Test cannot be empty.` from the failed test status.
- A passing Diagnosis file with 67 raw FAIL messages reports 67 handled
  failures and zero effective failures.
- The latest AssetManagement failure ranks the port-22 connection failure
  before teardown `Connection not open` and `NoneType` cascades.

Across the 43 failing files, 1,600-token diagnostics ranged from 233 to 1,579
estimated tokens and averaged 988. On the 13.9 MB UserManager sample, removing
the full XML probe and duplicate SHA-256 pass reduced measured pre-parser I/O
from about 0.181 seconds to 0.012 seconds.

## 0.1.1 causal, historical, and performance validation

The real UserManager result
`output-20260623-103245.xml` (14,046,223 bytes) was used for the two-stage
index and search checks:

- Fast index: 0.849 seconds, 0.22 MiB measured Python peak, one failed test,
  and `full_model_materialized=false`.
- Deep parse: 4.673 seconds on the same validation run.
- The versioned derived cache persisted across a new service instance.
- SQLite FTS indexed 12,870 messages; an `LDAP` query returned direct evidence.
- Its causal analysis kept three assertion incidents explicitly unexplained
  instead of attaching them to an unsupported root.

Nine AssetManagement outputs in
`TS_BAS_AssetManagement_G6_3.60.4.39.2.4.2.9.16` were analyzed
chronologically:

- Status sequence: one SKIP followed by eight FAIL results.
- The capacity validation gap recurred in seven runs with 56 occurrences.
- Remaining-life ineffective validation recurred in six runs with 42
  occurrences.
- `latest_valid` selected `output-20260729-172223.xml` and records how many
  newer malformed/empty candidates were skipped.
- The referenced PDF and ZIP had already been cleaned up; artifact snapshots
  retained their paths and `exists_at_capture=false` rather than claiming
  content that was no longer available.

Source/runtime validation against the active AssetManagement Robot script
found 13 planned assertions: nine effectively executed, one conditional
capacity assertion never satisfied, two partially ineffective assertions, and
one firmware assertion that compared empty values. Commented-out `CHECK2` was
correctly excluded from the required scope.
