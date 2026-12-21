# Debug scripts

Manual scripts that hit the live MLB Stats API / Baseball Savant and print the
results. They are not tests (no assertions) and are not collected by pytest.

Run from the repo root so `core` is importable:

```bash
PYTHONPATH=. python scripts/debug/standings.py
```
