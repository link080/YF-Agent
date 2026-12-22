"""Offline experiment only. Freeze local Qwen weights and fit a linear intent head."""
import argparse
import json
import random
import re
import time
from pathlib import Path

import torch
import torch.nn.functional as F
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import classification_report, confusion_matrix
from transformers import AutoModel, AutoTokenizer

import config

HERE = Path(__file__).resolve().parent
LABELS = config.INTENT_NAMES


def normalize(text):
    return re.sub(r"[^\w一-龥]", "", text)


def load_examples(per_class):
    train = json.loads(Path(config.SAMPLED_LABELS_PATH).read_text(encoding="utf-8"))
    cases = json.loads((HERE / "intent_cases.json").read_text(encoding="utf-8"))
    known = {normalize(row["text"]) for row in train}
    test = [(text, label) for label, texts in cases.items() for text in texts]
    if any(normalize(text) in known for text, _ in test):
        raise ValueError("Evaluation contains training text after normalization")
    if set(cases) != set(LABELS) or len({normalize(t) for t, _ in test}) != len(test):
        raise ValueError("Invalid labels or duplicate test text")
    random.Random(42).shuffle(train)
    samples = []
    for label in LABELS:
        rows = [(r["text"], label) for r in train if r["intent"] == label]
        samples.extend(rows[:per_class])
    return samples, test


class FrozenQwen:
    def __init__(self, path, embedding):
        self.tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True, padding_side="left")
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self.model = AutoModel.from_pretrained(
            path, local_files_only=True, torch_dtype=torch.float16 if self.device == "cuda" else torch.float32
        ).to(self.device).eval()
        self.embedding = embedding

    @torch.no_grad()
    def encode(self, texts):
        if not self.embedding:
            texts = [f"客户：{t}\n意图：" for t in texts]
        inputs = self.tokenizer(texts, padding=True, truncation=True, max_length=128,
                                return_tensors="pt").to(self.device)
        last = self.model(**inputs, use_cache=False).last_hidden_state[:, -1].float()
        return F.normalize(last, dim=-1).cpu().numpy()


def fit_head(args, train):
    encoder = FrozenQwen(args.model, args.embedding)
    features, labels = [], []
    begin = time.perf_counter()
    train.sort(key=lambda pair: len(pair[0]))
    for start in range(0, len(train), args.batch):
        chunk = train[start:start + args.batch]
        features.extend(encoder.encode([t for t, _ in chunk]))
        labels.extend(label for _, label in chunk)
        if start % (5 * args.batch) == 0:
            print(f"Encoded {len(labels)}/{len(train)} in {time.perf_counter()-begin:.1f}s")
    head = LogisticRegression(C=100, max_iter=1000, class_weight="balanced").fit(features, labels)

    def predict(text):
        probs = head.predict_proba(encoder.encode([text]))[0]
        return head.classes_[probs.argmax()], float(probs.max())

    return predict


def evaluate(predict, test):
    predict("暖机样例")
    truth, guesses, times = [], [], []
    below = 0
    for text, label in test:
        begin = time.perf_counter()
        guess, score = predict(text)
        times.append((time.perf_counter() - begin) * 1000)
        truth.append(label)
        guesses.append(guess)
        below += score < 0.8
        if guess != label:
            print(f"{text}  {label} -> {guess} ({score:.3f})")
    print(classification_report(truth, guesses, labels=LABELS, digits=4, zero_division=0))
    print(LABELS, confusion_matrix(truth, guesses, labels=LABELS), sep="\n")
    p50, p95 = torch.tensor(times).quantile(torch.tensor([0.5, 0.95])).tolist()
    print(f"p50={p50:.1f}ms p95={p95:.1f}ms below_0.8={below}/{len(test)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backend", choices=["bge", "qwen"])
    parser.add_argument("--model", type=Path, default=HERE / "models--Qwen2.5-1.5B-Instruct")
    parser.add_argument("--embedding", action="store_true", help="Use raw texts for Qwen3-Embedding")
    parser.add_argument("--per-class", type=int, default=80, help="Qwen samples per class, 0 for all")
    parser.add_argument("--batch", type=int, default=16)
    parser.add_argument("--dynamic", action="store_true", help="BGE batch API with one item, no fixed padding")
    args = parser.parse_args()
    if args.per_class < 0 or args.batch < 1:
        parser.error("Require --per-class >= 0 and --batch >= 1")
    if args.dynamic and args.backend != "bge":
        parser.error("--dynamic is only for bge")
    if args.embedding and args.backend != "qwen":
        parser.error("--embedding is only for qwen")
    torch.set_num_threads(8)
    train, test = load_examples(args.per_class or None)
    print(args, "cuda", torch.cuda.is_available(), "test", len(test))
    if args.backend == "qwen":
        predict = fit_head(args, train)
    else:
        from inference import get_predictor
        bge = get_predictor()

        def predict(text):
            cleaned = normalize(text)
            result = bge.predict_batch([cleaned])[0] if args.dynamic else bge.predict(cleaned)
            return result["intent"], result["confidence"]

    evaluate(predict, test)


if __name__ == "__main__":
    main()
