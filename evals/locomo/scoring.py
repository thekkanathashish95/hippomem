"""Answer and judge prompts, token F1, and a small OpenAI-compatible chat client."""
from __future__ import annotations

import json
import re
import string
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import requests

ANSWER_SYSTEM = (
    "You answer questions about a long conversation between two people, using only the "
    "memories provided. Each memory may start with the date it was said in square brackets. "
    "If a memory uses a relative time (\"last year\", \"two weeks ago\"), work out the actual "
    "date from the date it was said. Answer in a short phrase (under 10 words) with no "
    "explanation. If the memories do not contain the answer, give your best guess."
)

ANSWER_USER = "Memories:\n{context}\n\nQuestion: {question}\nAnswer:"

FULL_CONTEXT_SYSTEM = (
    "You answer questions about a long conversation between two people. The whole "
    "conversation is given, split into dated sessions. If someone uses a relative time "
    "(\"last year\", \"two weeks ago\"), work out the actual date from the session date. "
    "Answer in a short phrase (under 10 words) with no explanation."
)

FULL_CONTEXT_USER = "Conversation:\n{context}\n\nQuestion: {question}\nAnswer:"

# Close to the LLM-judge prompt used in the Mem0 LoCoMo evaluation: generous on wording,
# strict on facts, dates may be written in any format.
JUDGE_SYSTEM = (
    "You grade answers to questions about a conversation. You get the question, a gold answer, "
    "and a generated answer. Be generous: if the generated answer refers to the same fact, "
    "entity or time as the gold answer, it is CORRECT even if worded differently, longer, or "
    "in a different date format. If it states a different fact, misses the point, or says it "
    "does not know, it is WRONG. Reply with JSON only: "
    "{\"reasoning\": \"one short sentence\", \"label\": \"CORRECT\" or \"WRONG\"}"
)

JUDGE_USER = "Question: {question}\nGold answer: {gold}\nGenerated answer: {generated}"


# ── Token F1 (LoCoMo / SQuAD style normalisation) ─────────────────────────────

_ARTICLES = re.compile(r"\b(a|an|the|and)\b")


def normalize(text: str) -> str:
    text = str(text).lower().replace(",", " ")
    text = "".join(ch for ch in text if ch not in set(string.punctuation))
    text = _ARTICLES.sub(" ", text)
    return " ".join(text.split())


def token_f1(prediction: str, gold: str) -> float:
    pred = normalize(prediction).split()
    ref = normalize(gold).split()
    if not pred or not ref:
        return float(pred == ref)
    common = Counter(pred) & Counter(ref)
    same = sum(common.values())
    if same == 0:
        return 0.0
    precision = same / len(pred)
    recall = same / len(ref)
    return 2 * precision * recall / (precision + recall)


def parse_judge(text: Optional[str]) -> Optional[bool]:
    """True for CORRECT, False for WRONG, None if unreadable."""
    if not text:
        return None
    match = re.search(r"\{.*\}", text, re.S)
    if match:
        try:
            label = str(json.loads(match.group(0)).get("label", "")).upper()
            if label in ("CORRECT", "WRONG"):
                return label == "CORRECT"
        except (json.JSONDecodeError, AttributeError):
            pass
    upper = text.upper()
    if "WRONG" in upper:
        return False
    if "CORRECT" in upper:
        return True
    return None


# ── Chat client with usage accounting ─────────────────────────────────────────


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    reported_cost: float = 0.0
    errors: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, usage: Dict, failed: bool = False) -> None:
        with self._lock:
            self.calls += 1
            self.errors += int(failed)
            self.input_tokens += int(usage.get("prompt_tokens", 0) or 0)
            self.output_tokens += int(usage.get("completion_tokens", 0) or 0)
            self.reported_cost += float(usage.get("cost", 0.0) or 0.0)

    def as_dict(self) -> Dict:
        return {
            "calls": self.calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "reported_cost": round(self.reported_cost, 6),
            "errors": self.errors,
        }


class ChatClient:
    """Minimal OpenAI-compatible chat client (OpenRouter by default)."""

    def __init__(self, api_key: str, base_url: str, model: str, timeout: float = 120.0, max_retries: int = 4):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.max_retries = max_retries
        self.usage = Usage()

    def complete(self, system: str, user: str, max_tokens: int = 2000) -> str:
        return self.complete_full(system, user, max_tokens)[0]

    def complete_full(self, system: str, user: str, max_tokens: int = 2000) -> Tuple[str, Dict]:
        """Returns (text, usage dict) for one call."""
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0,
            "max_tokens": max_tokens,
            "usage": {"include": True},  # OpenRouter: report cost
        }
        delay = 2.0
        last_exc: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                r = requests.post(
                    f"{self.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                    json=payload,
                    timeout=self.timeout,
                )
                if r.status_code in (429,) or r.status_code >= 500:
                    raise requests.HTTPError(f"HTTP {r.status_code}: {r.text[:200]}")
                r.raise_for_status()
                data = r.json()
                if "error" in data:
                    raise requests.HTTPError(str(data["error"])[:300])
                usage = data.get("usage", {}) or {}
                self.usage.add(usage)
                choices = data.get("choices") or [{}]
                text = (choices[0].get("message", {}).get("content") or "").strip()
                info = {k: usage.get(k) for k in ("prompt_tokens", "completion_tokens", "cost")}
                info["finish_reason"] = choices[0].get("finish_reason")
                if not text and attempt < self.max_retries:
                    # Reasoning models can spend the whole token budget thinking and return no answer.
                    payload["max_tokens"] = int(payload["max_tokens"]) * 2
                    raise ValueError(f"empty content (finish_reason={info['finish_reason']})")
                return text, info
            except (requests.RequestException, ValueError) as e:
                last_exc = e
                if attempt < self.max_retries:
                    time.sleep(delay)
                    delay *= 2
        self.usage.add({}, failed=True)
        raise RuntimeError(f"{self.model} failed after {self.max_retries} attempts: {last_exc}")


def summarize(rows: List[Dict], categories: Dict[int, str]) -> Dict:
    """Per-category and overall judge accuracy and F1."""
    out: Dict = {"by_category": {}, "overall": {}}

    def stats(items: List[Dict]) -> Dict:
        judged = [r for r in items if r.get("judge") is not None]
        return {
            "n": len(items),
            "judge_accuracy": round(sum(r["judge"] for r in judged) / len(judged), 4) if judged else None,
            "f1": round(sum(r.get("f1", 0.0) for r in items) / len(items), 4) if items else None,
            "unjudged": len(items) - len(judged),
            "empty_answers": sum(1 for r in items if not r.get("prediction")),
        }

    for cat, name in categories.items():
        items = [r for r in rows if r["category"] == cat]
        if items:
            out["by_category"][name] = stats(items)
    out["overall"] = stats(rows)
    return out
