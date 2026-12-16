"""LoCoMo dataset loading and turn-pair building.

LoCoMo (snap-research/locomo) has 10 long conversations between two people, each
split into dated sessions, plus QA pairs labelled with a category.
"""
from __future__ import annotations

import json
import re
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

LOCOMO_URL = "https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json"

# Category ids as used in locomo10.json (counts in the full file in brackets).
# This is the mapping used by the Mem0 evaluation: 1 multi-hop (282), 2 temporal (321),
# 3 open-domain (96), 4 single-hop (841), 5 adversarial (446).
CATEGORY_NAMES: Dict[int, str] = {
    1: "multi-hop",
    2: "temporal",
    3: "open-domain",
    4: "single-hop",
    5: "adversarial",
}
DEFAULT_CATEGORIES = (1, 2, 3, 4)

# Two conversations that together cover all four categories (308 questions).
SMOKE_CONVERSATIONS = ("conv-26", "conv-49")

NO_REPLY = "(no reply)"


@dataclass
class Turn:
    speaker: str
    text: str
    dia_id: str


@dataclass
class Session:
    index: int
    date_time: str
    turns: List[Turn]


@dataclass
class Question:
    qid: str
    conv_id: str
    question: str
    answer: str
    category: int
    evidence: List[str] = field(default_factory=list)


@dataclass
class Conversation:
    conv_id: str
    speaker_a: str
    speaker_b: str
    sessions: List[Session]
    questions: List[Question]

    @property
    def turn_count(self) -> int:
        return sum(len(s.turns) for s in self.sessions)


@dataclass
class Pair:
    """One (user_message, assistant_response) unit fed to hippomem.encode()."""

    session_index: int
    user_message: str
    assistant_response: str
    timestamp: Optional[datetime] = None


def download(dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    tmp = dest.with_suffix(".tmp")
    urllib.request.urlretrieve(LOCOMO_URL, tmp)  # nosec B310 - fixed https URL
    tmp.rename(dest)
    return dest


def _turn_text(raw: dict) -> str:
    text = (raw.get("text") or "").strip()
    caption = (raw.get("blip_caption") or "").strip()
    if caption:
        text = f"{text} [shares a photo: {caption}]".strip()
    return text


def _session_indices(conv: dict) -> List[int]:
    out = []
    for key, value in conv.items():
        m = re.fullmatch(r"session_(\d+)", key)
        if m and isinstance(value, list):
            out.append(int(m.group(1)))
    return sorted(out)


def parse(raw: List[dict]) -> List[Conversation]:
    conversations = []
    for item in raw:
        conv = item["conversation"]
        conv_id = item.get("sample_id") or f"conv-{len(conversations)}"
        sessions = []
        for idx in _session_indices(conv):
            turns = [
                Turn(speaker=t.get("speaker", "?"), text=_turn_text(t), dia_id=t.get("dia_id", ""))
                for t in conv[f"session_{idx}"]
                if _turn_text(t)
            ]
            sessions.append(Session(index=idx, date_time=conv.get(f"session_{idx}_date_time", ""), turns=turns))
        questions = []
        for n, qa in enumerate(item.get("qa", [])):
            answer = qa.get("answer", qa.get("adversarial_answer", ""))
            questions.append(
                Question(
                    qid=f"{conv_id}-q{n}",
                    conv_id=conv_id,
                    question=str(qa.get("question", "")),
                    answer=str(answer),
                    category=int(qa.get("category", 0)),
                    evidence=list(qa.get("evidence", []) or []),
                )
            )
        conversations.append(
            Conversation(
                conv_id=conv_id,
                speaker_a=conv.get("speaker_a", "A"),
                speaker_b=conv.get("speaker_b", "B"),
                sessions=sessions,
                questions=questions,
            )
        )
    return conversations


def load(path: Path) -> List[Conversation]:
    with open(path, encoding="utf-8") as f:
        return parse(json.load(f))


def select(conversations: List[Conversation], spec: str) -> List[Conversation]:
    """spec: 'smoke', 'all', or a comma-separated list of conversation ids."""
    if spec == "all":
        return conversations
    wanted = SMOKE_CONVERSATIONS if spec == "smoke" else tuple(s.strip() for s in spec.split(",") if s.strip())
    by_id = {c.conv_id: c for c in conversations}
    missing = [w for w in wanted if w not in by_id]
    if missing:
        raise SystemExit(f"Unknown conversation ids: {missing}. Known: {sorted(by_id)}")
    return [by_id[w] for w in wanted]


def parse_date(date_time: str) -> Optional[datetime]:
    """'1:56 pm on 8 May, 2023' -> datetime(2023, 5, 8, 13, 56). None if unparseable."""
    text = " ".join((date_time or "").replace(",", " ").split())
    for fmt in ("%I:%M %p on %d %B %Y", "%I:%M%p on %d %B %Y", "%d %B %Y"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def format_turn(turn: Turn, date_time: str, date_in_text: bool = False) -> str:
    """Speaker name always goes in the text; the session date only if date_in_text."""
    prefix = f"[{date_time}] " if date_in_text and date_time else ""
    return f"{prefix}{turn.speaker}: {turn.text}"


def last_session_date(conv: Conversation) -> Optional[datetime]:
    dates = [d for d in (parse_date(s.date_time) for s in conv.sessions) if d]
    return max(dates) if dates else None


def build_pairs(conv: Conversation, date_in_text: bool = False) -> List[Pair]:
    """Pair consecutive turns inside each session as (user, assistant).

    LoCoMo is two people talking, hippomem expects a user and an assistant, so the
    first turn of each pair plays the user and the second the assistant. Speaker
    names stay in the text, so both people remain identifiable.
    """
    pairs: List[Pair] = []
    for session in conv.sessions:
        lines = [format_turn(t, session.date_time, date_in_text) for t in session.turns]
        ts = parse_date(session.date_time)
        for i in range(0, len(lines), 2):
            user = lines[i]
            reply = lines[i + 1] if i + 1 < len(lines) else NO_REPLY
            pairs.append(Pair(session_index=session.index, user_message=user, assistant_response=reply, timestamp=ts))
    return pairs


def transcript(conv: Conversation) -> str:
    """Whole conversation as text, for the full-context baseline."""
    parts = []
    for s in conv.sessions:
        parts.append(f"=== Session {s.index} ({s.date_time}) ===")
        parts.extend(f"{t.speaker}: {t.text}" for t in s.turns)
    return "\n".join(parts)


def questions_for(conv: Conversation, categories: Tuple[int, ...], limit: Optional[int] = None) -> List[Question]:
    qs = [q for q in conv.questions if q.category in categories]
    return qs[:limit] if limit else qs
