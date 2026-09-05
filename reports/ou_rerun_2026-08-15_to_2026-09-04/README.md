# O/U comparison artifacts

Open `preview.html` for the offline interactive comparison, `comparison.md` for
the findings and limitations, or `comparison.csv` for the 286 fixture rows.
`fixtures/` contains compact per-fixture results. `run_manifest.json` records the
model identity and source database used; `verification.json` records all 286
successful baseline checks and 261 probability/EV checks with valid odds.

The full reconstructed model inputs in `inputs/` (about 651 MB), the SQLite
backup, and superseded diagnostics remain local and are not included in Git.
Consequently, replay verification requires the local `inputs/` artifacts or a
fresh reconstruction using the same database snapshot and runtime versions.
These results are reconstructed diagnostics, not identical historical replays.

Commands from the repository root:

```bash
PYTHONDONTWRITEBYTECODE=1 venv/bin/python -B reports/rerun_ou_three_weeks.py --database /path/to/immutable-backup.db --workers 4
PYTHONDONTWRITEBYTECODE=1 venv/bin/python -B reports/verify_ou_reconstructed_run.py
PYTHONDONTWRITEBYTECODE=1 venv/bin/python -B reports/summarize_ou_three_week_rerun.py
PYTHONDONTWRITEBYTECODE=1 venv/bin/python -B reports/preview_ou_three_week_rerun.py
```

The rerun command resumes existing per-fixture results. For a fresh
reconstruction, archive the existing output directory first; otherwise the
existing fixture JSON files will be reused without regenerating `inputs/`.
The rerun requires a standalone SQLite backup, not a live database with a WAL.
