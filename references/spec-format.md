# Reconciliation Specification

Use this reference only after the user has selected two local files and wants an explicit reconciliation specification.

## Complete Example

Paths are resolved relative to the specification file.

```json
{
  "left": {"path": "old.csv", "format": "csv", "encoding": "utf-8-sig"},
  "right": {"path": "new.jsonl", "format": "jsonl", "encoding": "utf-8"},
  "keys": [
    {"left": "order_id", "right": "id", "normalize": {"trim": true}}
  ],
  "fields": [
    {"left": "amount", "right": "total", "type": "decimal", "scale": 2},
    {"left": "status", "right": "state", "type": "text", "trim": true, "casefold": true},
    {"left": "posted_on", "right": "date", "type": "date", "leftFormat": "%Y/%m/%d", "rightFormat": "%Y-%m-%d"}
  ],
  "limits": {
    "maxInputBytesPerSide": 2147483648,
    "maxRowsPerSide": 10000000,
    "maxTempBytes": 10737418240,
    "maxOutputRows": 100000,
    "maxRuntimeSeconds": 3600
  }
}
```

For TSV, set `"format": "tsv"`. Supported formats are exactly `csv`, `tsv`, and `jsonl`; an extension never overrides the declared format. Encoding defaults to `utf-8-sig`.

## Keys And Fields

- `keys` is a non-empty ordered array. Each item maps one left column to one right column. Composite keys use multiple items. `normalize` accepts `trim`, `casefold`, and scalar `nullValues`; null or empty normalized keys fail.
- `fields` is a non-empty ordered array. Each item requires `left`, `right`, and `type`. Column mappings cannot repeat within keys or fields.
- `text` accepts `trim`, `casefold`, and scalar `nullValues`.
- `decimal` accepts scalar `nullValues` and optional integer `scale` from 0 to 18. Decimal parsing uses Python `Decimal`; scale rounding is `ROUND_HALF_EVEN`. Without scale, numerically equivalent decimals compare equal.
- `date` accepts scalar `nullValues` and requires `leftFormat` and `rightFormat` using `datetime.strptime` syntax. Values compare as ISO dates.

Unknown fields, missing configured columns, malformed values, duplicate delimited headers, non-object JSONL rows, and normalized empty keys fail closed. Each CSV/TSV field and complete logical record, plus each JSONL line, is capped at 8 MiB. A delimited header is capped at 10,000 parsed columns and every logical record at 100,000 literal delimiter characters; the latter is a conservative pre-parser bound and includes delimiters inside quoted text. A normalized value is capped at 65,536 characters and a projected normalized row at 1 MiB, preventing extreme decimal exponents or wide records from creating unbounded allocations.

## Limits

All limits are positive integers. Omitted values use these protection defaults:

| Field | Default | Behavior |
| --- | ---: | --- |
| `maxInputBytesPerSide` | 2,147,483,648 | Reject before import |
| `maxRowsPerSide` | 10,000,000 | Fail when the next row crosses the limit |
| `maxTempBytes` | 10,737,418,240 | Fail at a bounded checkpoint |
| `maxOutputRows` | 100,000 | Stop detail output but finish aggregate counts |
| `maxRuntimeSeconds` | 3,600 | Fail at a bounded checkpoint |

These are guards, not tested-capacity claims. SQLite inserts use batches capped at 1,000 rows or 8 MiB, whichever comes first. `maxTempBytes` is enforced on the SQLite working database with `max_page_count`. Transient SQLite structures use memory under a fixed 268,435,456-byte hard heap limit, which an isolated 24 MiB page-cache overallocation probe checks against an 8 MiB probe limit at startup. A build that does not reject the probe fails with `SQLITE_MEMORY_GUARD_UNAVAILABLE`; exhausting disk or heap limits fails with exit code `3`.

## Results

Success creates only `report.json` and `differences.jsonl`. The report contains input display names, SHA-256 hashes, byte and row counts, compared columns, business counts, actual limits, peak temporary bytes, elapsed time, output truncation, and input-change status.

Detail types are ordered as `duplicate-left`, `duplicate-right`, `missing-right`, `extra-right`, and `mismatch`, then by normalized key. A key duplicated on either side is reported separately and excluded from one-to-one field comparison. Mismatch rows contain only changed normalized fields.

Failure creates only `failure.json` when a new output directory can be created:

- Exit code `0`: complete, with or without differences.
- Exit code `2`: specification or input error.
- Exit code `3`: resource limit reached.
- Exit code `4`: user cancellation.
- Exit code `5`: runtime failure or input changed during processing.

If the output directory already exists, the tool leaves it untouched and reports the error only on stderr.
