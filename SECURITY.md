# Security

The reconciliation script runs locally, opens input files read-only, and does not upload data or call network services. It writes only to a new output directory selected by the user.

Before-and-after file identity and SHA-256 checks detect persistent input changes. They are not an operating-system snapshot or cross-platform file lock, so keep both exports unchanged for the whole run.

SQLite bounds its visible working database with `max_page_count`. Transient SQLite structures stay in memory under a fixed 268,435,456-byte hard heap limit, avoiding untracked external sorter files. An isolated child process performs a real page-cache overallocation probe at startup; a build that does not reject it fails closed.

CSV and TSV input passes through a bounded line iterator before Python's CSV parser materializes fields. Complete logical records are limited to 8 MiB, headers to 10,000 parsed columns, and records to 100,000 literal delimiter characters before parsing.

`differences.jsonl` can contain normalized key and changed-field values. Store, share, and delete the output under the same controls as the source files. Do not attach real business, personal, payment, or credential data to public issues.

To report a vulnerability, use a private GitHub Security Advisory for this repository. Include a minimal synthetic reproduction, affected version, expected boundary, and observed behavior. Do not test against systems or data you do not own or have permission to inspect.
