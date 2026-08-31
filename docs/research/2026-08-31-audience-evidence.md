# Audience Problem Evidence - 2026-08-31

## Method And Claim Boundary

This bounded review records ten original public GitHub issue statements across the three intended audience segments. Each item was read from its issue body and checked on 2026-08-31. Closed issues remain historical problem evidence, not proof of current demand.

These links are not private contacts, leads, users, customers, installations, endorsements, or revenue. Fit means the free local-file workflow could help inspect exported evidence within its stated limits; it does not mean the Skill fixes the upstream product.

## Data Migration And Implementation

| Public statement | Opened | User-visible problem | Fit | Limitation |
| --- | --- | --- | --- | --- |
| [Airbyte #39463](https://github.com/airbytehq/airbyte/issues/39463) | 2024-06-13 | An incremental Intercom-to-Redshift sync completed successfully while roughly 60% of conversations had fewer child parts than expected. | Exported source and destination rows can be keyed by conversation and compared for missing records. | Cannot diagnose or repair the connector; requires bounded local exports. |
| [Airbyte #17566](https://github.com/airbytehq/airbyte/issues/17566) | 2022-10-04 | A PostgreSQL-to-Snowflake user found a few missing rows and needed more evidence about which rows were lost. | Explicit primary-key comparison produces missing/extra keys and hashes without uploading data. | Does not query PostgreSQL or Snowflake and cannot explain root cause by itself. |
| [Apache SeaTunnel #10574](https://github.com/apache/seatunnel/issues/10574) | 2026-03-07 | A simulated JDBC sink failure and recovery lost hundreds of records despite an exactly-once job setting. | Pre/post or source/sink exports can quantify missing records after a recovery test. | Does not validate streaming checkpoints or transaction semantics in real time. |

## Finance And Operations

| Public statement | Opened | User-visible problem | Fit | Limitation |
| --- | --- | --- | --- | --- |
| [Actual Budget #5354](https://github.com/actualbudget/actual/issues/5354) | 2025-07-21 | Weekly debits were matched to the previous week's transaction, overwriting it as a duplicate and leaving reconciliation off by $100. | Explicit transaction keys and date fields avoid silently pairing repeated amounts; duplicates remain visible. | The reported import is QIF, which must first be exported to CSV, TSV, or JSONL. |
| [ERPNext #54823](https://github.com/frappe/erpnext/issues/54823) | 2026-05-11 | Bank reconciliation against source documents can create mismatches, duplicate payments, and a hard-to-follow audit trail. | Local payment and bank exports can expose duplicate keys and field-level disagreement before changes are made. | Multi-invoice or partial-payment allocation is many-to-many and is not solved by v1 one-to-one comparison. |
| [ERPNext #15600](https://github.com/frappe/erpnext/issues/15600) | 2018-10-05 | Bank-statement import and reconciliation lacked clear errors; a date-format problem required debugging and users had to know the matching document. | Explicit date formats, key mappings, failure codes, and CSV support address the evidence and rule-clarity portion. | XLSX, Plaid synchronization, user-interface matching, and payment creation are outside scope. |

## QA And Data Engineering

| Public statement | Opened | User-visible problem | Fit | Limitation |
| --- | --- | --- | --- | --- |
| [DataComPy #59](https://github.com/capitalone/datacompy/issues/59) | 2020-04-12 | Whitespace in a join key caused two dataframes to appear completely mismatched. | Key-level `trim` and optional `casefold` are explicit, reviewable normalization rules. | Only local supported files are handled; it is not a dataframe or Spark integration. |
| [DataComPy #377](https://github.com/capitalone/datacompy/issues/377) | 2025-02-11 | With no key available, joining on every column produced conflicting mismatch reports. | The Skill refuses to infer all columns and requires an explicit stable business key before execution. | It cannot solve a dataset that genuinely has no usable key; this is primarily boundary evidence. |
| [data-diff #527](https://github.com/datafold/data-diff/issues/527) | 2023-04-24 | A production/dev comparison failed with a duplicate-primary-key error even though both tables passed a uniqueness test. | Duplicate keys are counted and reported separately instead of being silently paired. | The Skill does not query dbt models or databases and does not prove which upstream uniqueness check is correct. |
| [data-diff #634](https://github.com/datafold/data-diff/issues/634) | 2023-06-29 | Null composite keys were skipped while the summary still reported updated rows with no updated columns. | Empty or null normalized keys fail explicitly, and aggregate/detail contracts remain consistent. | Requires exported local files and intentionally stops rather than guessing how null keys should pair. |

## Decision

The release gate is met: ten public problem signals cover migration, finance/operations, and QA/data engineering. The strongest v1 fit is deterministic comparison of two bounded exports using explicit keys, normalization, duplicate handling, and auditable counts.

The evidence also supports keeping the initial scope narrow. Do not add live connectors, XLSX, fuzzy matching, or many-to-many allocation merely to claim broader coverage. Measure real installations, reproducible issues, repeat use, and paid transactions separately after publication.
