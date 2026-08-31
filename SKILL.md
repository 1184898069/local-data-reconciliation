---
name: local-data-reconciliation
description: Use when a user needs to reconcile two local CSV, TSV, or JSONL exports by explicit keys and fields, especially for migration, payment, order, inventory, or data-version checks; do not use for generic analysis, XLSX, live databases, or fuzzy matching.
---

# Local Data Reconciliation

Reconcile two structured exports locally with deterministic normalization, bounded resources, and auditable results. The script opens inputs read-only and never uploads them.

## Required Workflow

1. Confirm that the user is authorized to inspect both files. Confirm their paths, formats, intended business key, compared fields, and output location. Inspect delimited headers only. For JSONL, use a local key-only projection that prints property names and no values. Do not read sample values into model context; ask the user for formats or types when names are insufficient.
2. Read [references/spec-format.md](references/spec-format.md) when forming or checking a specification. Propose explicit left/right mappings, normalization rules, and resource limits. Never infer all same-named columns.
3. Show the complete specification and new output directory. Obtain explicit confirmation before writing the specification or running reconciliation.
4. Run from the Skill directory:

   ```text
   python scripts/reconcile.py --spec <confirmed-spec.json> --output <new-output-directory>
   ```

5. Read `report.json` and summarize counts, limits, elapsed resources, input hashes, and `inputsUnchanged`. State that duplicate keys were excluded from one-to-one comparison. If `output.truncated` is true, explain that aggregate counts are complete but `differences.jsonl` is partial.

## Safety Boundaries

- Keep processing local. Do not read sample values into model context or upload, paste, or transmit input rows or `differences.jsonl`.
- Treat both inputs as read-only. Refuse an existing output directory instead of overwriting it.
- Stop on missing columns, malformed values, empty keys, changed inputs, or resource-limit failures. Report `failure.json` and its exit code without presenting partial work as success.
- Decline XLSX, Parquet, live database, cloud-storage, fuzzy matching, mutation, or payment workflows. Explain the boundary and ask for supported CSV, TSV, or JSONL exports.
