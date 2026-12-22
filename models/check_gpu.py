"""Offline smoke test for local inference and one SFT step followed by one DPO step."""
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.update(HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", TOKENIZERS_PARALLELISM="false")

import torch


def check_update(trainer, label):
    params = [p for name, p in trainer.model.named_parameters()
              if p.requires_grad and "lora_B" in name]
    if not params or not all(p.is_cuda for p in params):
        raise RuntimeError(f"{label}: missing trainable GPU adapters")
    before = [p.detach().clone() for p in params]
    torch.cuda.reset_peak_memory_stats()
    result = trainer.train()
    delta = torch.stack([(p.detach() - old).abs().max() for p, old in zip(params, before)]).max().item()
    if result.global_step != 1 or not math.isfinite(result.training_loss) or not 0 < delta < math.inf:
        raise RuntimeError(f"{label}: adapter update failed, delta={delta}")
    print(f"{label} OK: loss={result.training_loss:.5f}, max|update|={delta:.3g}, "
          f"peak allocated={torch.cuda.max_memory_allocated()/2**30:.2f} GiB")


def main():
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA unavailable. Run with .venv/Scripts/python.exe and check nvidia-smi.")
    print(f"torch={torch.__version__}, CUDA={torch.version.cuda}, {torch.cuda.get_device_name()}, "
          f"capability={torch.cuda.get_device_capability()}, BF16={torch.cuda.is_bf16_supported()}")
    from datasets import Dataset
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig, set_seed
    from trl import DPOConfig, DPOTrainer, SFTConfig, SFTTrainer

    set_seed(42)
    path = Path(__file__).resolve().parent / "models--Qwen2.5-1.5B-Instruct"
    tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True)
    quant = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                              bnb_4bit_compute_dtype=torch.bfloat16, bnb_4bit_use_double_quant=True)
    base = AutoModelForCausalLM.from_pretrained(
        path, local_files_only=True, dtype=torch.bfloat16, device_map={"": 0}, quantization_config=quant
    )
    if not base.is_loaded_in_4bit or not all(p.is_cuda for p in base.parameters()):
        raise RuntimeError("Expected all NF4 model layers on CUDA")
    prompt = tokenizer.apply_chat_template(
        [{"role": "system", "content": "你是酒店意图分类器。只输出标签，不要回答客户的问题。"},
         {"role": "user", "content": "示例：房价多少 → 查询价格；有停车场吗 → 常规咨询。\n明晚大床房多少钱 →"}],
        tokenize=False, add_generation_prompt=True,
    )
    inputs = tokenizer(prompt, return_tensors="pt").to("cuda")
    with torch.inference_mode():
        output = base.generate(**inputs, max_new_tokens=10, do_sample=False)
    answer = tokenizer.decode(output[0, inputs.input_ids.shape[1]:], skip_special_tokens=True).strip()
    if not answer:
        raise RuntimeError("Empty generation")
    print(f"Qwen NF4 generated {answer!r}, expected '查询价格' (generation check only)")

    base.config.use_cache = False
    base = prepare_model_for_kbit_training(base, use_gradient_checkpointing=False)
    model = get_peft_model(base, LoraConfig(task_type="CAUSAL_LM", r=8, lora_alpha=16,
                                           target_modules=["q_proj", "v_proj"]))
    model.print_trainable_parameters()
    common = dict(max_steps=1, per_device_train_batch_size=1, gradient_accumulation_steps=1,
                  max_length=128, learning_rate=1e-4, bf16=True, gradient_checkpointing=False,
                  optim="adamw_torch", save_strategy="no", report_to="none", disable_tqdm=True)
    with TemporaryDirectory(prefix="yellowfish-gpu-") as folder:
        sft = SFTTrainer(
            model=model, processing_class=tokenizer,
            args=SFTConfig(output_dir=folder, completion_only_loss=True, **common),
            train_dataset=Dataset.from_list([{"prompt": prompt, "completion": "查询价格"}]),
        )
        check_update(sft, "SFT")
        del sft
        tokenizer.padding_side = "left"
        dpo = DPOTrainer(
            model=model, processing_class=tokenizer, args=DPOConfig(output_dir=folder, **common),
            train_dataset=Dataset.from_list([{"prompt": prompt, "chosen": "查询价格", "rejected": "常规咨询"}]),
        )
        check_update(dpo, "DPO")


if __name__ == "__main__":
    main()
