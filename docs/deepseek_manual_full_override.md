# DeepSeek manual FULL override

This override does **not** delete forward evidence. It allows an operator to
promote one exact CANARY treatment to `FULL` despite an insufficient forward
sample, while preserving the scientific status and an append-only audit event.

It never bypasses runtime model fingerprint matching, compliance scope,
execution-disabled boundary, PIT/integrity blockers, or the kill switch.

Preflight is read-only:

```bash
PYTHONPATH=. venv/bin/python -m backend.tools.activate_production_full_override
```

Apply requires an attributed acknowledgement:

```bash
PYTHONPATH=. venv/bin/python -m backend.tools.activate_production_full_override \
  --apply --acknowledge-forward-evidence-bypass \
  --operator 'operator@example.internal' \
  --reason 'Explicitly accept insufficient forward evidence for this exact treatment.'
```

The runtime keeps the bounded probability adjustment policy unchanged. `FULL`
means every temporally eligible cohort is assigned to that exact treatment; it
does not enable wagering or any execution capability.
