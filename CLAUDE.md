# personal-whatsapp-ai: for an agent working in this repo

## Keep the API bill low

Lisa's real-model checks used to bill the development key (`secretaria-zap-development`), and in Nov–Dec 2026 they cost about three times what Lisa spent in production. They now run on the Mac through Claude Code, on the Claude subscription:

    python3 fixer/run.py live live_dates.py

That runs the check from this checkout with the live container's env and `LLM_PROVIDER=claude-code` (`Lisa flow/app/reasoning/claude_code.py`, which refuses to run without `LISA_KEY_ROLE=tests`). Only `live_history.py` and `live_cache.py` still run on the droplet and bill the API key. An API check before a deploy is not required. Still:

- Run the offline tests (`Lisa flow/tests/run_*.py`) first and as often as you like. They use no model and cost nothing.
- Run a `live_*.py` only for the area you changed, once, after the offline tests pass. Never run the whole set of live checks to look around, and never in a loop.
- `live_history.py` runs the history agent (Sonnet 5.5) against the API key: run it only when `app/history/` changed.
- Do not add a new live check where an offline test with a scripted model reply (see `run_history_eval.py`) would catch the same thing.
- The review judge runs on the Mac through the Claude subscription (`REVIEW_MODE=deferred`, see `fixer/`). Do not move it back to the API.
