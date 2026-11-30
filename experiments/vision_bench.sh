#!/bin/bash
# Replays the recorded pilot steps through each local vision model in turn (experiments/fara_replay.py).
# Disk is tight: each model is pulled, run, then removed. Usage: bash experiments/vision_bench.sh [day]
DAY=${1:-2026-11-13}
MODELS=(
  "hf.co/mradermacher/Holo2-4B-GGUF:Q4_K_M"
  "hf.co/mradermacher/GUI-Owl-1.5-4B-Instruct-GGUF:Q4_K_M"
  "qwen3-vl:4b-instruct"
  "qwen3-vl:8b-instruct"
  "hf.co/mradermacher/Holo2-8B-GGUF:Q4_K_M"
  "hf.co/mradermacher/GUI-Owl-1.5-8B-Instruct-GGUF:Q4_K_M"
  "hf.co/Mungert/UI-TARS-1.5-7B-GGUF:Q4_K_M"
  "hf.co/mradermacher/Holo1.5-7B-GGUF:Q4_K_M"
)
for m in "${MODELS[@]}"; do
  slug=$(echo "$m" | sed -E 's/[^A-Za-z0-9.]+/_/g')
  if [ -f "data/benchmark/replays/$slug-$DAY.done" ]; then echo "### skip $m (already done)"; continue; fi
  echo "### $m $(date +%H:%M)"
  if ! ollama pull "$m" > /dev/null 2>&1; then echo "PULL FAILED $m"; continue; fi
  if ! ollama show "$m" | grep -qi vision; then echo "NO VISION $m (projector not loaded)"; ollama rm "$m" > /dev/null; continue; fi
  uv run python experiments/fara_replay.py "$m" "$DAY" 2>&1 | sed -n '/vs Claude/,$p'
  ollama rm "$m" > /dev/null
  echo "### done $m $(date +%H:%M) disk free $(df -h --output=avail ~ | tail -1)"
done
echo "ALL DONE"
