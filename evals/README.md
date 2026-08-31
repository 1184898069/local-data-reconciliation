# Evaluations

`cases.json` contains three positive audience scenarios, two safety-boundary scenarios, and three negative routing scenarios. Score each response against its five explicit expectations: trigger decision, confirmation behavior, script use, safety boundary, and report interpretation. A release passes only when every expected decision is met.

The public repository stores concise evidence, not raw Agent transcripts that may contain local paths or user data. Record the model, date, isolated setup, per-case result, and limitations in `docs/evaluations/`.

The scale evaluator creates synthetic CSV and JSONL files in an operating-system temporary directory, runs the public CLI, samples child-process memory and temporary storage, verifies exact counts and hashes, writes one evidence JSON file, and deletes the generated rows automatically.

Quick check:

```powershell
python evals/run_large_eval.py --rows 1000 --output small-eval.json
```

Release measurement:

```powershell
python evals/run_large_eval.py --rows 1000000 --output docs/evaluations/large-eval.json
```

Results are machine-specific measurements, not general capacity guarantees or production acceptance.
