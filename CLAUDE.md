# personal-whatsapp-ai: for an agent working in this repo

## Keep the API bill low

Lisa's real-model checks bill the development key (`secretaria-zap-development`), and in Nov–Dec 2026 they cost about three times what Lisa spent in production. So:

- Run the offline tests (`Lisa flow/tests/run_*.py`) first and as often as you like. They use no model and cost nothing.
- Run a `live_*.py` only for the area you changed, once, after the offline tests pass. Never run the whole set of live checks to look around, and never in a loop.
- `live_history.py` runs the history agent on Opus: run it only when `app/history/` changed.
- Do not add a new live check where an offline test with a scripted model reply (see `run_history_eval.py`) would catch the same thing.
- The review judge runs on the Mac through the Claude subscription (`REVIEW_MODE=deferred`, see `fixer/`). Do not move it back to the API.
