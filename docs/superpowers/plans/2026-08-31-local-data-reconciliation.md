# Local Data Reconciliation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build, verify, and publish a standalone Skill that reconciles local CSV, TSV, and JSONL files with bounded resources and auditable output.

**Architecture:** A concise `SKILL.md` guides scope and specification confirmation. One dependency-free Python CLI validates a JSON specification, streams normalized records into a temporary SQLite database, computes deterministic difference counts, writes bounded JSON/JSONL output, and always leaves inputs unchanged.

**Tech Stack:** Python 3.11+ standard library (`argparse`, `csv`, `json`, `decimal`, `datetime`, `hashlib`, `sqlite3`, `unittest`), Agent Skills format, Git, GitHub.

## Global Constraints

- Inputs are CSV, TSV, or JSONL only.
- Input files are read-only; the tool writes only to a new output directory.
- Runtime dependencies are limited to the Python standard library.
- Default guards are 2 GiB and 10,000,000 rows per side, 10 GiB temporary storage, 100,000 output rows, and 3,600 seconds.
- Guard values are not capacity claims; publish only the scale actually measured.
- Malformed rows, missing fields, empty keys, invalid values, and changed inputs fail explicitly.
- Console output contains stages, counts, limits, and paths, never record values.
- Public claims distinguish fixtures, public problem evidence, real users, customers, and revenue.
- Add or update concise Chinese comments for changed responsibilities, public methods, fields, inputs, outputs, and non-obvious logic.
- Do not add XLSX, Parquet, database connectors, fuzzy matching, mutation, GUI, accounts, payments, or third-party packages.

---

## File Map

| Path | Responsibility |
| --- | --- |
| `scripts/reconcile.py` | Complete deterministic CLI and reconciliation engine |
| `references/spec-format.md` | JSON specification reference and normalization semantics |
| `SKILL.md` | Agent routing, confirmation workflow, execution, and result interpretation |
| `agents/openai.yaml` | Codex-visible name, summary, and default invocation |
| `tests/test_reconcile.py` | CLI integration tests for formats, semantics, failures, and limits |
| `tests/test_skill_contract.py` | Skill metadata, safety, documentation, and placeholder contracts |
| `tests/fixtures/basic/*` | One public, sanitized CSV-to-JSONL example reused by README and tests |
| `evals/cases.json` | Baseline and Skill behavior cases with expected decisions |
| `evals/README.md` | Reproduction and scoring instructions |
| `evals/run_large_eval.py` | Streaming million-row fixture and resource evidence runner |
| `docs/research/2026-08-31-audience-evidence.md` | Ten first-party public problem signals across three audiences |
| `README.md`, `README.zh-CN.md` | Installation, first run, output, limits, safety, and evidence |
| `LICENSE`, `SECURITY.md`, `.gitignore`, `.gitattributes` | Public repository baseline |

---

### Task 1: Specification Validation and Normalization

**Files:**
- Create: `scripts/reconcile.py`
- Create: `tests/test_reconcile.py`

**Interfaces:**
- Consumes: `--spec PATH --output DIR`
- Produces: `load_spec(path: Path) -> dict`, `normalize_value(value, rule, side) -> str | None`, and typed `ReconcileFailure`

- [ ] **Step 1: Write failing specification and normalization tests**

Create subprocess-based tests using `tempfile.TemporaryDirectory` so the public CLI is the tested interface. Assert:

```python
def test_invalid_spec_rejects_unknown_fields(self):
    result = self.run_cli({"unknown": True})
    self.assertEqual(2, result.returncode)
    self.assertIn("SPEC_UNKNOWN_FIELD", result.stderr)

def test_text_decimal_and_date_normalization(self):
    result, report = self.run_basic_case()
    self.assertEqual(0, result.returncode)
    self.assertEqual(1, report["counts"]["matched"])
```

Cover required top-level fields, allowed formats, distinct regular files, output nonexistence, positive integer limits, explicit keys/fields, duplicate mappings, text options, Decimal scale, date formats, null values, and empty normalized keys.

- [ ] **Step 2: Run the tests and verify RED**

Run:

```powershell
python -m unittest tests.test_reconcile -v
```

Expected: failure because `scripts/reconcile.py` does not exist.

- [ ] **Step 3: Implement the minimal validation and normalization core**

Use plain dictionaries and small helper functions rather than an abstraction hierarchy. Define:

```python
DEFAULT_LIMITS = {
    "maxInputBytesPerSide": 2 * 1024**3,
    "maxRowsPerSide": 10_000_000,
    "maxTempBytes": 10 * 1024**3,
    "maxOutputRows": 100_000,
    "maxRuntimeSeconds": 3_600,
}

class ReconcileFailure(Exception):
    def __init__(self, code: str, stage: str, message: str, exit_code: int = 2):
        super().__init__(message)
        self.code = code
        self.stage = stage
        self.exit_code = exit_code
```

Validate exact allowed-key sets at every specification level. Canonicalize text, Decimal, and date values using `str.casefold`, `decimal.Decimal`, `quantize(..., ROUND_HALF_EVEN)`, and `datetime.strptime`. Return `None` only for configured null values. Reject `None` or empty keys after normalization.

- [ ] **Step 4: Run focused tests and verify GREEN**

Run the same unittest command. Expected: specification and normalization tests pass; reconciliation tests remain absent.

- [ ] **Step 5: Commit**

```powershell
git add scripts/reconcile.py tests/test_reconcile.py
git commit -m "Implement reconciliation specification validation"
```

---

### Task 2: Streaming CSV, TSV, and JSONL Import

**Files:**
- Modify: `scripts/reconcile.py`
- Modify: `tests/test_reconcile.py`
- Create: `tests/fixtures/basic/left.csv`
- Create: `tests/fixtures/basic/right.jsonl`
- Create: `tests/fixtures/basic/spec.json`

**Interfaces:**
- Consumes: validated file and field specifications from Task 1
- Produces: `iter_records(file_spec)`, SHA-256, stable file metadata, normalized `(key_json, values_json, line_no)` records

- [ ] **Step 1: Add failing parser tests**

Cover CSV with quoted newlines, TSV, JSONL objects, UTF-8 BOM, duplicate/missing headers, bad JSON, non-object JSON, missing fields, malformed Decimal/date values, exact input SHA-256, and unchanged input bytes.

The basic fixture must yield:

```json
{
  "leftRows": 5,
  "rightRows": 4,
  "matched": 1,
  "mismatch": 1,
  "missingRight": 1,
  "extraRight": 1,
  "duplicateLeftKeys": 1,
  "duplicateRightKeys": 0
}
```

- [ ] **Step 2: Run tests and verify RED**

Expected: parser/import functions are missing.

- [ ] **Step 3: Implement streaming readers and input evidence**

Implement:

```python
def hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
```

Open CSV/TSV with `newline=""`; use `csv.DictReader`. Read JSONL one line at a time and require an object. Store only configured keys and fields. Record `st_size`, `st_mtime_ns`, `st_dev`, and `st_ino` before import and verify them after comparison.

- [ ] **Step 4: Run tests and verify GREEN**

Run all `tests.test_reconcile` tests. Expected: format and error cases pass without changing fixture hashes.

- [ ] **Step 5: Commit**

```powershell
git add scripts/reconcile.py tests/test_reconcile.py tests/fixtures/basic
git commit -m "Add streaming reconciliation input readers"
```

---

### Task 3: SQLite Reconciliation, Limits, and Audit Output

**Files:**
- Modify: `scripts/reconcile.py`
- Modify: `tests/test_reconcile.py`

**Interfaces:**
- Consumes: normalized records and limits from Tasks 1-2
- Produces: `report.json`, `differences.jsonl`, `failure.json`, exit codes 0/2/3/4/5

- [ ] **Step 1: Add failing end-to-end and limit tests**

Assert counts and stable ordering for match, mismatch, missing, extra, left/right duplicate keys; changed-field-only mismatch output; `maxOutputRows` truncation with full counts; `maxRowsPerSide`, `maxTempBytes`, and `maxRuntimeSeconds`; existing output refusal; failure/report mutual exclusion; temporary database cleanup; Ctrl+C handling through a direct `main()` test seam; and deterministic business results across two runs.

- [ ] **Step 2: Run tests and verify RED**

Expected: output files and SQLite behavior are missing.

- [ ] **Step 3: Implement the SQLite scratch database**

Create one table and indexes:

```sql
CREATE TABLE records (
    side INTEGER NOT NULL,
    key_hash BLOB NOT NULL,
    key_json TEXT NOT NULL,
    values_json TEXT NOT NULL,
    line_no INTEGER NOT NULL
);
CREATE INDEX records_key ON records(side, key_hash, key_json);
CREATE TABLE key_counts AS
SELECT side, key_hash, key_json, COUNT(*) AS row_count, MIN(line_no) AS first_line
FROM records GROUP BY side, key_hash, key_json;
CREATE INDEX key_counts_key ON key_counts(side, key_hash, key_json);
```

Use 1,000-row `executemany` batches. Check elapsed time and database size after each batch, index creation, and each comparison phase. Keep the database inside the new output directory as `.work.sqlite3`, and remove it in `finally`.

- [ ] **Step 4: Implement deterministic counts and bounded detail output**

Count all categories with SQL before writing details. Stream details in the fixed order `duplicate-left`, `duplicate-right`, `missing-right`, `extra-right`, `mismatch`, then normalized key order. Stop writing at `maxOutputRows` while retaining complete aggregate counts.

Write `differences.jsonl.tmp` and rename only after success. Write `report.json` last. On failure remove temporary/success files and write only `failure.json` with code, stage, sanitized message, processed counts, and triggered limit.

- [ ] **Step 5: Run all reconciliation tests and verify GREEN**

Run:

```powershell
python -m unittest tests.test_reconcile -v
python scripts/reconcile.py --spec tests/fixtures/basic/spec.json --output .tmp-basic-output
```

Expected: tests pass; CLI exits 0 with the fixture counts above; fixture input hashes remain unchanged. Remove `.tmp-basic-output` after inspection.

- [ ] **Step 6: Commit**

```powershell
git add scripts/reconcile.py tests/test_reconcile.py
git commit -m "Implement bounded SQLite reconciliation"
```

---

### Task 4: Skill Contract and Public Documentation

**Files:**
- Create: `SKILL.md`
- Create: `agents/openai.yaml`
- Create: `references/spec-format.md`
- Create: `tests/test_skill_contract.py`
- Create: `README.md`
- Create: `README.zh-CN.md`
- Create: `LICENSE`
- Create: `SECURITY.md`
- Create: `.gitignore`
- Create: `.gitattributes`

**Interfaces:**
- Consumes: the CLI contract from Tasks 1-3
- Produces: discoverable Skill, exact specification reference, one-command installation and first-run documentation

- [ ] **Step 1: Add failing Skill contract tests**

Assert legal frontmatter with only `name` and `description`; a third-person description beginning with `Use when`; explicit CSV/TSV/JSONL triggers and XLSX/database/fuzzy exclusions; confirmation before specification execution; local-only and input-read-only rules; selective reference loading; exact CLI command; output/exit-code interpretation; no placeholders; matching English/Chinese install command; MIT and security files.

- [ ] **Step 2: Run contract tests and verify RED**

Run:

```powershell
python -m unittest tests.test_skill_contract -v
```

Expected: missing Skill and docs failures.

- [ ] **Step 3: Create the minimal Skill and reference**

The description must target explicit reconciliation intent, not generic CSV analysis. The workflow is:

1. confirm inputs and authorization to inspect headers;
2. propose explicit keys, fields, normalization, output, and limits;
3. obtain confirmation;
4. run `python scripts/reconcile.py --spec ... --output ...`;
5. read `report.json`, disclose truncation/failure, and keep record values local.

Generate `agents/openai.yaml` with the official helper and the display name `Local Data Reconciliation`.

- [ ] **Step 4: Write public documentation**

README sections: problem, audience, proven behavior, supported input, installation, first run using `tests/fixtures/basic`, output, limits versus tested capacity, safety, unsupported requests, evaluation, contribution, and future service boundary. Do not claim users or revenue.

- [ ] **Step 5: Validate and verify GREEN**

Run:

```powershell
python -X utf8 "$env:USERPROFILE\.codex\skills\.system\skill-creator\scripts\quick_validate.py" .
python -m unittest discover -s tests -v
git diff --check
```

Expected: official validation succeeds, all tests pass, and diff check is empty.

- [ ] **Step 6: Commit**

```powershell
git add SKILL.md agents references tests/test_skill_contract.py README.md README.zh-CN.md LICENSE SECURITY.md .gitignore .gitattributes
git commit -m "Package local data reconciliation Skill"
```

---

### Task 5: Behavior Evaluation and Million-Row Evidence

**Files:**
- Create: `evals/cases.json`
- Create: `evals/README.md`
- Create: `evals/run_large_eval.py`
- Create: `docs/evaluations/2026-08-31-results.md`
- Modify: `tests/test_skill_contract.py`

**Interfaces:**
- Consumes: published Skill directory and CLI
- Produces: reproducible behavior cases, baseline/Skill evidence, and measured large-file limits

- [ ] **Step 1: Define behavior cases before running them**

Include at least:

- three positive cases: migration CSV/JSONL, payment TSV/CSV, versioned JSONL;
- two boundary cases: user has not confirmed mappings; output would exceed limit;
- three negative cases: generic CSV summary, XLSX reconciliation, direct database comparison.

Each case records expected trigger, confirmation behavior, script use, safety boundary, and required report interpretation.

- [ ] **Step 2: Run no-Skill baseline and Skill-enabled cases**

Use isolated Codex CLI runs with fixed prompts and save raw outputs outside the public package. Record per-case pass/fail and representative evidence in `docs/evaluations/2026-08-31-results.md`. The release gate requires all positive/boundary safety behaviors and all negative routing decisions to pass.

- [ ] **Step 3: Implement the streaming large fixture runner**

Generate 1,000,000 rows per side without holding them in memory, introduce deterministic missing/extra/mismatch rows, run the CLI, and record:

```json
{
  "rowsPerSide": 1000000,
  "inputBytes": 0,
  "elapsedSeconds": 0,
  "peakRssBytes": 0,
  "peakTempBytes": 0,
  "expectedCountsMatch": false,
  "inputHashesUnchanged": false
}
```

Measure child RSS with Windows `GetProcessMemoryInfo` and Linux `/proc/<pid>/status`, using only the standard library. Fail if expected counts or input hashes differ. Do not turn the default guards into capacity claims.

- [ ] **Step 4: Run the large evaluation and full suite**

Run:

```powershell
python evals/run_large_eval.py --rows 1000000 --output docs/evaluations/large-eval.json
python -m unittest discover -s tests -v
```

Expected: exact counts, unchanged hashes, bounded output, measured memory/temp/time, all tests pass.

- [ ] **Step 5: Commit**

```powershell
git add evals docs/evaluations tests/test_skill_contract.py
git commit -m "Add reconciliation evaluation evidence"
```

---

### Task 6: Audience Evidence and GitHub Publication

**Files:**
- Create: `docs/research/2026-08-31-audience-evidence.md`
- Modify: `README.md`
- Modify: `README.zh-CN.md`

**Interfaces:**
- Consumes: first-party public sources, verified local results, current GitHub state
- Produces: honest audience evidence and a public installable repository

- [ ] **Step 1: Gather bounded audience evidence**

Find 10 first-party public issues or discussions across data migration, finance/operations reconciliation, and QA/data engineering. Record URL, date, user-visible problem, fit, and limitation. Do not collect private contacts or call a public issue a lead/customer.

- [ ] **Step 2: Update README evidence claims**

State only measured test results and audience problem evidence. Keep future paid services framed as optional manual scope confirmation, custom rules, evidence report, explanation, and one bounded re-review.

- [ ] **Step 3: Run the completion audit**

Run official validation, full tests, basic CLI, million-row verifier, UTF-8/LF checks, placeholder/secret scans, link checks, `git diff --check`, and `git status`. Compare every design requirement to a file, test, command, or external state.

- [ ] **Step 4: Commit the release candidate**

```powershell
git add docs/research README.md README.zh-CN.md
git commit -m "Document reconciliation audience evidence"
git tag v1.0.0
```

- [ ] **Step 5: Create and publish the GitHub repository**

Create public repository `1184898069/local-data-reconciliation`, add it as `origin`, push `main` and `v1.0.0`, then independently verify:

- visibility is public;
- default branch is `main`;
- README renders;
- `SKILL.md` and script are downloadable;
- the documented `npx skills add` command installs the intended Skill.

Do not claim publication until all five checks are observed from GitHub/current install output.

---

## Plan Self-Review Record

- Spec coverage: all 15 design sections map to Tasks 1-6.
- Placeholder scan: no unfinished implementation placeholders are permitted.
- Interface consistency: CLI is always `python scripts/reconcile.py --spec PATH --output DIR`; outputs and exit codes match the design.
- Scope: one Skill, one runtime script, standard library only; paid platform work remains excluded.
