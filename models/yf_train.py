"""Run with python -m models.yf_train. NF4 QLoRA with completion-only causal loss."""

import argparse
import json
import math
import os
import random
import time
from pathlib import Path

os.environ.update(HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", TOKENIZERS_PARALLELISM="false")
from customer.qwen_tasks import BASE, RUN, encode
from models.yf_data import build


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=RUN)
    parser.add_argument("--batch", type=int, default=6)
    parser.add_argument("--epochs", type=int, default=1)
    parser.add_argument("--lr", type=float, default=2e-4)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--version", type=int, choices=(1, 2), default=2)
    args = parser.parse_args()
    dest = args.output / "adapter"
    if dest.exists() or min(args.epochs, args.batch, args.lr) <= 0:
        parser.error("Choose a new output folder and positive training parameters.")
    rows = build(args.output, args.seed, version=args.version)
    import torch
    from peft import LoraConfig, get_peft_model
    from transformers import (
        AutoModelForCausalLM,
        AutoTokenizer,
        BitsAndBytesConfig,
        set_seed,
    )

    set_seed(args.seed)
    tok = AutoTokenizer.from_pretrained(BASE, local_files_only=True)
    samples = []
    for row in rows:
        prompt = tok.encode(encode(tok, row["task"], row["payload"]), add_special_tokens=False)
        target = tok.encode(row["target"], add_special_tokens=False) + [tok.eos_token_id]
        if len(prompt) + len(target) > 512:
            raise ValueError("Do not truncate supervised outputs")
        samples.append((prompt + target, len(prompt)))
    print("Max length", max(len(ids) for ids, _ in samples))
    quant = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_compute_dtype=torch.bfloat16,
        bnb_4bit_use_double_quant=True,
    )
    base = AutoModelForCausalLM.from_pretrained(
        BASE, local_files_only=True, dtype=torch.bfloat16, device_map={"": 0}, quantization_config=quant
    )
    base.config.use_cache = False
    base.requires_grad_(False)
    net = get_peft_model(
        base,
        LoraConfig(
            task_type="CAUSAL_LM",
            r=16,
            lora_alpha=32,
            target_modules=["q_proj", "k_proj", "v_proj", "o_proj"],
        ),
    )
    net.train()
    net.print_trainable_parameters()
    params = [p for p in net.parameters() if p.requires_grad]
    opt = torch.optim.AdamW(params, lr=args.lr, fused=True)
    steps = math.ceil(len(samples) / args.batch) * args.epochs
    rng = random.Random(args.seed)
    start = time.perf_counter()
    losses = []
    for epoch in range(args.epochs):
        rng.shuffle(samples)
        samples.sort(key=lambda item: len(item[0]))
        batches = [samples[i : i + args.batch] for i in range(0, len(samples), args.batch)]
        rng.shuffle(batches)
        for batch in batches:
            step = len(losses) + 1
            opt.param_groups[0]["lr"] = args.lr * min(1, step / 12) * (0.2 + 0.8 * (1 - step / steps))
            length = max(len(ids) for ids, _ in batch)
            ids = torch.tensor([x + [tok.pad_token_id] * (length - len(x)) for x, _ in batch], device="cuda")
            positions = torch.arange(length, device="cuda")[None, :]
            mask = positions < torch.tensor([len(x) for x, _ in batch], device="cuda")[:, None]
            targets = mask & (positions >= torch.tensor([n for _, n in batch], device="cuda")[:, None])
            opt.zero_grad(set_to_none=True)
            # Compute the large vocabulary projection only where a completion token is scored.
            with torch.autocast("cuda", dtype=torch.bfloat16):
                hidden = base.model(
                    input_ids=ids, attention_mask=mask.long(), use_cache=False
                ).last_hidden_state
                logits = base.lm_head(hidden[:, :-1][targets[:, 1:]])
                loss = torch.nn.functional.cross_entropy(logits, ids[targets])
            loss.backward()
            torch.nn.utils.clip_grad_norm_(params, 1.0, error_if_nonfinite=True)
            opt.step()
            losses.append(loss.item())
            del hidden, logits, loss
            if step in (1, 5, steps) or step % 25 == 0:
                window = losses[-25:]
                print(
                    f"{step}/{steps} loss={sum(window) / len(window):.4f} time={time.perf_counter() - start:.1f}s peak={torch.cuda.max_memory_allocated() / 2**30:.2f}GiB"
                )
    if not any("lora_B" in k and v.detach().abs().max().item() > 0 for k, v in net.named_parameters()):
        raise RuntimeError("No adapter updates")
    net.save_pretrained(dest, safe_serialization=True, save_embedding_layers=False)
    report = {
        "params": vars(args),
        "steps": steps,
        "losses": losses,
        "seconds": time.perf_counter() - start,
        "peak_gib": torch.cuda.max_memory_allocated() / 2**30,
    }
    (args.output / "training.json").write_text(json.dumps(report, default=str, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
