"""Fine-tunes Qwen3-VL-4B (LoRA, 4-bit) on Claude's pilot choices and scores it on the held-out fresh set.
Runs in its own venv (Unsloth), not the project's:
  <venv>/bin/python experiments/lab_ft.py train            # data/benchmark/ft/train.jsonl -> data/benchmark/ft/lora
  <venv>/bin/python experiments/lab_ft.py eval [lora|base] # test.jsonl -> data/benchmark/lab_fresh/FT_<which>.jsonl
Needs the GPU to itself (stop Ollama's model first)."""
import json, os, re, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FT = Path(os.environ["FT_DIR"]) if os.environ.get("FT_DIR") else ROOT / "data" / "benchmark" / "ft"
BASE = os.environ.get("FT_BASE") or "unsloth/Qwen3-VL-4B-Instruct-unsloth-bnb-4bit"  # 16-Nov: FT_BASE=unsloth/Qwen3.5-4B to try it
MAX_W = 896  # screenshots scaled to this width: fewer image tokens, fits 6 GB


def load(name):
    return [json.loads(l) for l in (FT / f"{name}.jsonl").read_text().splitlines()]


def image(path):
    from PIL import Image
    im = Image.open(path).convert("RGB")
    if im.width > MAX_W:
        im = im.resize((MAX_W, round(im.height * MAX_W / im.width)))
    return im


def messages(ex, with_answer=True):
    content = ([{"type": "image", "image": image(ex["image"])}] if ex.get("image") else []) + [{"type": "text", "text": ex["prompt"]}]
    msgs = [{"role": "user", "content": content}]
    if with_answer:
        msgs.append({"role": "assistant", "content": [{"type": "text", "text": ex["target"]}]})
    return msgs


def train():
    from unsloth import FastVisionModel
    from unsloth.trainer import UnslothVisionDataCollator
    from trl import SFTConfig, SFTTrainer

    extra = {"offload_layers": "auto"} if os.environ.get("FT_OFFLOAD") else {}  # 16-Nov: Gemma 4 E4B is 11 GB even in 4-bit
    model, tok = FastVisionModel.from_pretrained(BASE, load_in_4bit=True, use_gradient_checkpointing="unsloth", **extra)
    model = FastVisionModel.get_peft_model(model, finetune_vision_layers=False, finetune_language_layers=True,
                                           finetune_attention_modules=True, finetune_mlp_modules=True,
                                           r=16, lora_alpha=16, lora_dropout=0, bias="none", random_state=14)
    data = [{"messages": messages(ex)} for ex in load("train")]
    FastVisionModel.for_training(model)
    trainer = SFTTrainer(
        model=model, tokenizer=tok, train_dataset=data,
        data_collator=UnslothVisionDataCollator(model, tok, train_on_responses_only=True,
                                                instruction_part=os.environ.get("FT_INSTR", "<|im_start|>user\n"),
                                                response_part=os.environ.get("FT_RESP", "<|im_start|>assistant\n")),  # Gemma: set both
        args=SFTConfig(per_device_train_batch_size=1, gradient_accumulation_steps=4, num_train_epochs=int(sys.argv[2]) if len(sys.argv) > 2 else 3,
                       learning_rate=2e-4, warmup_steps=5, lr_scheduler_type="linear", optim="adamw_8bit", weight_decay=0.01,
                       logging_steps=5, bf16=True, max_length=6144, remove_unused_columns=False, dataset_text_field="",
                       dataset_kwargs={"skip_prepare_dataset": True}, output_dir=str(FT / "out"), report_to="none", seed=14))
    t = time.time()
    stats = trainer.train()
    print("TRAINED", round((time.time() - t) / 60, 1), "min", stats.training_loss, flush=True)
    model.save_pretrained(str(FT / "lora"))
    tok.save_pretrained(str(FT / "lora"))


def evaluate(which):
    from unsloth import FastVisionModel
    extra = {"offload_layers": "auto"} if os.environ.get("FT_OFFLOAD") else {}
    model, tok = FastVisionModel.from_pretrained(str(FT / "lora") if which == "lora" else BASE, load_in_4bit=True, **extra)
    FastVisionModel.for_inference(model)
    out = FT / f"pred_{which}.jsonl" if os.environ.get("FT_DIR") else ROOT / "data" / "benchmark" / "lab_fresh" / f"FT_{which}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w") as f:
        for n, ex in enumerate(load("test")):
            msgs = messages(ex, with_answer=False)
            text = tok.apply_chat_template(msgs, add_generation_prompt=True, enable_thinking=False)  # Qwen3.5 thinks by default
            imgs = [c["image"] for c in msgs[0]["content"] if c["type"] == "image"]
            inputs = tok(imgs or None, text, add_special_tokens=False, return_tensors="pt").to("cuda")
            t = time.time()
            ids = model.generate(**inputs, max_new_tokens=40, do_sample=False)
            raw = tok.decode(ids[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True)
            m = re.search(r"\{.*\}", raw, re.S)
            try:
                ans = json.loads(m.group(0)) if m else {}
            except Exception:
                ans = {}
            if ans.get("action") != "click":
                ans.pop("index", None)
            f.write(json.dumps({"at": ex["at"], "n": n, "answer": ans, "raw": raw, "seconds": round(time.time() - t, 2), "error": None}) + "\n")
            f.flush()
            print(n, ans, ex["target"], flush=True)
    print("EVAL DONE", which, flush=True)


if __name__ == "__main__":
    {"train": train, "eval": lambda: evaluate(sys.argv[2] if len(sys.argv) > 2 else "lora")}[sys.argv[1]]()
