# Experiments

One-off scripts used to choose and fine-tune the local models. They are kept as a record of how the
choices were made, not as maintained code: they expect recorded data under `data/benchmark/`
(git-ignored) and are excluded from lint.

- **Page pilot:** `pilot_gold*.py`, `pilot_lab.py`, `lab_*.py`, `fara_*.py` and `vision_bench.sh`
  benchmark local vision models against Claude's recorded decisions on real job pages, then build
  the LoRA training set and fine-tune Qwen3-VL-4B (`lab_ft.py`). The result, about 86% agreement with
  Claude against about 40% for the base model, runs in production as `jobsearch/pilot_model.py`.
- **Prompts:** `prompts.py` is the prompt the model was trained on. `tests/test_page_pilot.py` checks
  that production (`jobsearch/pilot_rules.py`) still uses the same one.
- **Text models:** `ollama_replay.py` replays recorded calls against other local models.
- **Plans:** `lab/*.json` are the variant plans that `lab_queue.py` ran.
