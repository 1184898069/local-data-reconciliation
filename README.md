# Local Data Reconciliation

[中文说明](README.zh-CN.md)

Reconcile two local CSV, TSV, or JSONL exports by explicit business keys. The tool identifies matched, missing, extra, duplicate, and field-mismatch records without uploading or modifying source data.

It is intended for migration and implementation teams, finance and operations staff comparing orders or payments, and QA or data engineers comparing system versions. It is not a generic spreadsheet analyzer.

The release scope was checked against [ten original public problem statements across those three segments](docs/research/2026-08-31-audience-evidence.md). They establish problem relevance only; they are not users, customers, or revenue evidence.

## Install The Skill

Requires a supported agent and the current [Skills CLI](https://github.com/vercel-labs/skills). The installer uses Node.js; the reconciliation runtime itself uses only Python 3.11+ standard-library modules. At startup an isolated overallocation probe verifies memory-backed SQLite temporary storage and the hard SQLite heap limit; incompatible builds fail closed.

```powershell
npx skills add 1184898069/local-data-reconciliation -g -a codex -y
```

Then ask your agent: `Use $local-data-reconciliation to compare these two exports.` The Skill first proposes keys, fields, normalization, output, and limits, and runs only after you confirm them.

## Run The Included Example

From a clone of this repository:

```powershell
python scripts/reconcile.py --spec tests/fixtures/basic/spec.json --output reconciliation-output
```

Expected business counts: 5 left rows, 4 right rows, 1 match, 1 mismatch, 1 missing-right row, 1 extra-right row, and 1 duplicated left key. Delete or rename `reconciliation-output` before another run; existing output directories are never overwritten.

## Output

- `report.json`: hashes, row counts, compared columns, complete business counts, active limits, elapsed resources, truncation, and input-change status.
- `differences.jsonl`: deterministic, bounded details. Mismatches contain only changed normalized fields.
- `failure.json`: the only artifact after a handled failure.

Duplicate keys are reported and excluded from one-to-one field comparison. When detail output is truncated, aggregate counts remain complete.

## Limits And Evidence

Default guards are 2 GiB per input, 10,000,000 rows per side, 10 GiB of SQLite working-database space, 100,000 detail rows, and 3,600 seconds. SQLite enforces the disk limit with `max_page_count`; transient SQLite structures stay in memory under a verified 256 MiB hard heap limit. CSV/TSV logical records are capped before field materialization. These are protection limits, not a capacity claim.

A reproducible 1,000,000-row-per-side synthetic run completed on Windows 11 with Python 3.12.10 in 145.328 seconds. It measured 268,595,200 bytes peak child RSS and 474,750,976 bytes peak working-database storage; exact counts matched and input hashes stayed unchanged. This single-machine result is not a capacity claim. See [the evaluation record](docs/evaluations/2026-08-31-results.md) and [raw structured evidence](docs/evaluations/large-eval.json).

Run the deterministic suite with:

```powershell
python -m unittest discover -s tests -v
```

## Safety And Scope

Inputs are opened read-only and remain local. The report uses file display names rather than full input paths, but difference output can contain normalized values and must be protected like the source data. See [SECURITY.md](SECURITY.md).

Version 1 does not handle XLSX, Parquet, live databases, cloud storage, fuzzy matching, mutations, a GUI, accounts, or payments. Export supported data to CSV, TSV, or JSONL first.

The complete JSON contract is in [references/spec-format.md](references/spec-format.md). The free MIT core is complete for its supported scope. Future paid work, if offered, is limited to manual scope confirmation, custom mapping rules, an evidence report, explanation, and one bounded re-review; this repository does not collect payment.

## License

[MIT](LICENSE). Contributions and reproducible bug reports are welcome through GitHub Issues after checking that examples contain no sensitive data.
