# Security

The reconciliation script runs locally, opens input files read-only, and does not upload data or call network services. It writes only to a new output directory selected by the user.

`differences.jsonl` can contain normalized key and changed-field values. Store, share, and delete the output under the same controls as the source files. Do not attach real business, personal, payment, or credential data to public issues.

To report a vulnerability, use a private GitHub Security Advisory for this repository. Include a minimal synthetic reproduction, affected version, expected boundary, and observed behavior. Do not test against systems or data you do not own or have permission to inspect.

