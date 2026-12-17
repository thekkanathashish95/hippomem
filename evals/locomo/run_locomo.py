"""LoCoMo benchmark for hippomem.

Usage (from the repo root):

    python -m evals.locomo.run_locomo preflight
    python -m evals.locomo.run_locomo run --run smoke-deepseek --convs smoke
    python -m evals.locomo.run_locomo report --run smoke-deepseek

See evals/locomo/README.md for the full guide.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional

from evals.locomo import dataset as ds
from evals.locomo import scoring

HERE = Path(__file__).resolve().parent
DATA_PATH = HERE / "data" / "locomo10.json"
RUNS_DIR = HERE / "runs"

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash"
DEFAULT_JUDGE = "openai/gpt-5.6-luna"
DEFAULT_EMBEDDING = "openai/text-embedding-3-small"
# OpenRouter list price for DEFAULT_MODEL, USD per 1M tokens (Dec 2026). Used for the cost estimate.
DEFAULT_PRICE_IN = 0.05
DEFAULT_PRICE_OUT = 0.48

log = logging.getLogger("locomo")


# ── Error counting for hippomem (it logs failures instead of raising) ────────


class ErrorCounter(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.count = 0
        self.samples: List[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.count += 1
        if len(self.samples) < 20:
            self.samples.append(record.getMessage()[:300])


ERRORS = ErrorCounter()
logging.getLogger("hippomem").addHandler(ERRORS)


# ── Helpers ──────────────────────────────────────────────────────────────────


def api_key() -> str:
    key = os.environ.get("OPENROUTER_API_KEY") or os.environ.get("LLM_API_KEY")
    if not key:
        raise SystemExit("Set OPENROUTER_API_KEY (or LLM_API_KEY) first.")
    return key


def load_conversations(spec: str) -> List[ds.Conversation]:
    ds.download(DATA_PATH)
    return ds.select(ds.load(DATA_PATH), spec)


def run_dir(name: str) -> Path:
    d = RUNS_DIR / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def read_json(path: Path, default):
    if path.exists():
        return json.loads(path.read_text())
    return default


def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def read_jsonl(path: Path) -> List[Dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def append_jsonl(path: Path, row: Dict) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def make_memory(conv_dir: Path, args):
    from hippomem import MemoryConfig, MemoryService

    conv_dir.mkdir(parents=True, exist_ok=True)
    config = MemoryConfig(
        db_url=f"sqlite:///{conv_dir / 'hippomem.db'}",
        vector_dir=str(conv_dir / "vectors"),
        llm_model=args.model,
        embedding_model=args.embedding_model,
        enable_background_consolidation=False,
        enable_self_memory=not args.no_self_memory,
        inspector_ttl_days=0,  # keep every call log for token accounting
        store_raw_llm_prompts=not args.no_raw_prompts,  # keep every prompt and response for later inspection
        llm_timeout=120.0,
    )
    return MemoryService(llm_api_key=api_key(), llm_base_url=args.base_url, config=config)


def fmt_secs(s: float) -> str:
    m, s = divmod(int(s), 60)
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{s:02d}s"


# ── Ingest ───────────────────────────────────────────────────────────────────


async def ingest_conversation(conv: ds.Conversation, rdir: Path, args) -> Dict:
    conv_dir = rdir / conv.conv_id
    progress_path = conv_dir / "progress.json"
    conv_dir.mkdir(parents=True, exist_ok=True)
    progress = read_json(progress_path, {"pairs_done": 0, "consolidated": False})
    pairs = ds.build_pairs(conv, date_in_text=args.date_mode in ("text", "both"))
    use_ts = args.date_mode in ("param", "both")
    if args.max_pairs:
        pairs = pairs[: args.max_pairs]
    total = len(pairs)
    if progress["pairs_done"] >= total and (progress["consolidated"] or args.no_consolidate):
        log.info("%s: already ingested (%d pairs)", conv.conv_id, total)
        return progress

    memory = make_memory(conv_dir, args)
    await memory.setup()
    user_id = conv.conv_id
    t0 = time.time()
    start = progress["pairs_done"]
    try:
        for i in range(start, total):
            pair = pairs[i]
            session_id = f"s{pair.session_index}"
            # Rebuild this session's history (also correct after a resume).
            history = [
                (p.user_message, p.assistant_response)
                for p in pairs[:i]
                if p.session_index == pair.session_index
            ][-20:]
            # decode first: without a decode result, encode always takes the cold-start path.
            ts = pair.timestamp if use_ts else None
            result = await memory.decode(user_id, pair.user_message, session_id=session_id,
                                         conversation_history=history, timestamp=ts)
            await memory.encode(user_id, pair.user_message, pair.assistant_response,
                                decode_result=result, session_id=session_id, conversation_history=history,
                                timestamp=ts)
            progress["pairs_done"] = i + 1
            write_json(progress_path, progress)
            done = i + 1 - start
            if done % 25 == 0 or i + 1 == total:
                elapsed = time.time() - t0
                eta = elapsed / done * (total - i - 1)
                log.info("%s: %d/%d pairs, %s elapsed, ~%s left, hippomem errors so far: %d",
                         conv.conv_id, i + 1, total, fmt_secs(elapsed), fmt_secs(eta), ERRORS.count)
        if not args.no_consolidate and not progress["consolidated"]:
            log.info("%s: consolidating", conv.conv_id)
            await memory.consolidate(user_id)
            progress["consolidated"] = True
            write_json(progress_path, progress)
    finally:
        await memory.close()
    progress["seconds"] = progress.get("seconds", 0) + round(time.time() - t0, 1)
    write_json(progress_path, progress)
    return progress


async def ingest(convs: List[ds.Conversation], rdir: Path, args) -> None:
    sem = asyncio.Semaphore(args.concurrency)

    async def one(c):
        async with sem:
            return await ingest_conversation(c, rdir, args)

    t0 = time.time()
    await asyncio.gather(*(one(c) for c in convs))
    log.info("Ingest finished in %s. hippomem logged %d errors.", fmt_secs(time.time() - t0), ERRORS.count)


# ── Answer ───────────────────────────────────────────────────────────────────


async def answer_hippomem(convs: List[ds.Conversation], rdir: Path, args, client: scoring.ChatClient) -> None:
    out_path = rdir / "answers_hippomem.jsonl"
    done = {r["qid"] for r in read_jsonl(out_path)}
    cats = tuple(args.categories)
    pool = ThreadPoolExecutor(max_workers=args.workers)
    loop = asyncio.get_running_loop()

    for conv in convs:
        progress = read_json(rdir / conv.conv_id / "progress.json", {})
        if not progress.get("pairs_done"):
            log.warning("%s: not ingested yet, skipping its questions", conv.conv_id)
            continue
        questions = [q for q in ds.questions_for(conv, cats, args.max_questions) if q.qid not in done]
        if not questions:
            continue
        memory = make_memory(rdir / conv.conv_id, args)
        await memory.setup()
        sem = asyncio.Semaphore(args.workers)
        # Questions are asked after the last session, so "today" is that session's date.
        q_ts = ds.last_session_date(conv) if args.date_mode in ("param", "both") else None

        async def one(q: ds.Question):
            async with sem:
                t0 = time.perf_counter()
                result = await memory.decode(conv.conv_id, q.question, session_id=f"qa-{q.qid}", timestamp=q_ts)
                decode_ms = int((time.perf_counter() - t0) * 1000)
                context = result.context or "(no memories found)"
                usage: Dict = {}
                try:
                    pred, usage = await loop.run_in_executor(
                        pool, client.complete_full, scoring.ANSWER_SYSTEM,
                        scoring.ANSWER_USER.format(context=context, question=q.question),
                    )
                except RuntimeError as e:
                    log.error("answer failed for %s: %s", q.qid, e)
                    pred = ""
                append_jsonl(out_path, {
                    "qid": q.qid, "conv_id": q.conv_id, "category": q.category, "question": q.question,
                    "gold": q.answer, "evidence": q.evidence, "prediction": pred,
                    "context": result.context or "", "context_chars": len(result.context or ""),
                    "decode_reasoning": result.reasoning, "used_engram_ids": result.used_engram_ids,
                    "used_entity_ids": result.used_entity_ids, "decode_turn_id": result.turn_id,
                    "decode_ms": decode_ms, "answer_usage": usage, "mode": "hippomem",
                })

        t0 = time.time()
        try:
            await asyncio.gather(*(one(q) for q in questions))
        finally:
            await memory.close()
        log.info("%s: answered %d questions in %s", conv.conv_id, len(questions), fmt_secs(time.time() - t0))
    pool.shutdown()


def answer_full_context(convs: List[ds.Conversation], rdir: Path, args, client: scoring.ChatClient) -> None:
    out_path = rdir / "answers_full-context.jsonl"
    done = {r["qid"] for r in read_jsonl(out_path)}
    cats = tuple(args.categories)
    jobs = []
    for conv in convs:
        text = ds.transcript(conv)
        jobs += [(q, text) for q in ds.questions_for(conv, cats, args.max_questions) if q.qid not in done]

    def one(job):
        q, text = job
        usage: Dict = {}
        try:
            pred, usage = client.complete_full(scoring.FULL_CONTEXT_SYSTEM,
                                               scoring.FULL_CONTEXT_USER.format(context=text, question=q.question))
        except RuntimeError as e:
            log.error("full-context answer failed for %s: %s", q.qid, e)
            pred = ""
        return {"qid": q.qid, "conv_id": q.conv_id, "category": q.category, "question": q.question,
                "gold": q.answer, "evidence": q.evidence, "prediction": pred, "context_chars": len(text),
                "answer_usage": usage, "mode": "full-context"}

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for row in pool.map(one, jobs):
            append_jsonl(out_path, row)
    log.info("full-context: answered %d questions in %s", len(jobs), fmt_secs(time.time() - t0))


# ── Judge ────────────────────────────────────────────────────────────────────


def judge(rdir: Path, mode: str, args, client: scoring.ChatClient) -> None:
    answers = read_jsonl(rdir / f"answers_{mode}.jsonl")
    out_path = rdir / f"judged_{mode}.jsonl"
    done = {r["qid"] for r in read_jsonl(out_path)}
    todo = [a for a in answers if a["qid"] not in done]

    def one(a):
        verdict, raw, usage = None, "", {}
        if a["prediction"]:
            try:
                raw, usage = client.complete_full(scoring.JUDGE_SYSTEM, scoring.JUDGE_USER.format(
                    question=a["question"], gold=a["gold"], generated=a["prediction"]), max_tokens=1000)
                verdict = scoring.parse_judge(raw)
            except RuntimeError as e:
                log.error("judge failed for %s: %s", a["qid"], e)
        else:
            verdict, raw = False, "(empty prediction)"
        return {**a, "judge": verdict, "judge_raw": raw, "judge_usage": usage,
                "f1": round(scoring.token_f1(a["prediction"], a["gold"]), 4)}

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for row in pool.map(one, todo):
            append_jsonl(out_path, row)
    log.info("%s: judged %d answers", mode, len(todo))


# ── Repair: redo empty answers and missing verdicts without re-ingesting ─────


def write_jsonl(path: Path, rows: List[Dict]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r) + "\n" for r in rows))
    tmp.replace(path)


def repair(convs: List[ds.Conversation], rdir: Path, args, client: scoring.ChatClient) -> Dict[str, int]:
    """Re-answer questions whose saved answer is empty, using the saved hippomem context
    (no new decode) or the transcript, and drop their verdicts so judge() redoes them.
    Verdicts the judge could not parse are dropped and redone too."""
    transcripts = {c.conv_id: ds.transcript(c) for c in convs}
    fixed: Dict[str, int] = {}
    for mode in ("hippomem", "full-context"):
        path = rdir / f"answers_{mode}.jsonl"
        rows = read_jsonl(path)
        empty = [r for r in rows if not r.get("prediction")]

        def one(r):
            if mode == "hippomem":
                context = r.get("context") or "(no memories found)"
                system, user = scoring.ANSWER_SYSTEM, scoring.ANSWER_USER.format(context=context, question=r["question"])
            else:
                system = scoring.FULL_CONTEXT_SYSTEM
                user = scoring.FULL_CONTEXT_USER.format(context=transcripts.get(r["conv_id"], ""), question=r["question"])
            try:
                pred, usage = client.complete_full(system, user)
            except RuntimeError as e:
                log.error("re-answer failed for %s: %s", r["qid"], e)
                return r
            return {**r, "prediction": pred, "answer_usage": usage, "repaired": True}

        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            redone = {r["qid"]: r for r in pool.map(one, empty)}
        if redone:
            write_jsonl(path, [redone.get(r["qid"], r) for r in rows])
        judged_path = rdir / f"judged_{mode}.jsonl"
        judged = read_jsonl(judged_path)
        keep = [j for j in judged if j["qid"] not in redone and j.get("judge") is not None]
        if len(keep) != len(judged):
            write_jsonl(judged_path, keep)
        fixed[mode] = sum(1 for r in redone.values() if r.get("prediction"))
        log.info("%s: %d empty answers, %d now answered; %d verdicts to redo", mode, len(empty),
                 fixed[mode], len(judged) - len(keep))
    return fixed


# ── Usage, cost and report ───────────────────────────────────────────────────


def hippomem_usage(rdir: Path) -> Dict[str, Dict]:
    """Sum hippomem's own LLM usage from each conversation's call log."""
    totals: Dict[str, Dict] = {}
    for db in sorted(rdir.glob("*/hippomem.db")):
        con = sqlite3.connect(db)
        try:
            rows = con.execute(
                "SELECT CASE WHEN session_id LIKE 'qa-%' THEN 'question decode' "
                "ELSE 'ingest ' || operation END, "
                "SUM(call_count), SUM(total_input_tokens), SUM(total_output_tokens), SUM(total_cost), "
                "SUM(total_latency_ms) FROM llm_interactions GROUP BY 1"
            ).fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            con.close()
        for stage, calls, tin, tout, cost, ms in rows:
            t = totals.setdefault(stage, {"calls": 0, "input_tokens": 0, "output_tokens": 0,
                                          "reported_cost": 0.0, "latency_ms": 0})
            t["calls"] += calls or 0
            t["input_tokens"] += tin or 0
            t["output_tokens"] += tout or 0
            t["reported_cost"] += cost or 0.0
            t["latency_ms"] += ms or 0
    return totals


def add_usage(rdir: Path, key: str, usage: scoring.Usage) -> None:
    path = rdir / "client_usage.json"
    data = read_json(path, {})
    prev = data.get(key, {"calls": 0, "input_tokens": 0, "output_tokens": 0, "reported_cost": 0.0, "errors": 0})
    for k, v in usage.as_dict().items():
        prev[k] = prev.get(k, 0) + v
    data[key] = prev
    write_json(path, data)


def report(rdir: Path, args) -> str:
    cats = {c: ds.CATEGORY_NAMES[c] for c in args.categories}
    lines = [f"# LoCoMo results: {rdir.name}", ""]
    cfg = read_json(rdir / "config.json", {})
    if cfg:
        lines += [f"Memory model `{cfg.get('model')}`, answer model `{cfg.get('answer_model')}`, "
                  f"judge `{cfg.get('judge_model')}`, dates passed as `{cfg.get('date_mode', 'text')}`, "
                  f"conversations: {cfg.get('convs')}.", ""]
    summary = {}
    header = "| Category | Questions | " + " | ".join(f"{m} judge | {m} F1" for m in ("hippomem", "full-context")) + " |"
    lines += [header, "|" + "---|" * (2 + 4)]
    per_mode = {}
    for mode in ("hippomem", "full-context"):
        rows = [r for r in read_jsonl(rdir / f"judged_{mode}.jsonl") if r["category"] in cats]
        per_mode[mode] = scoring.summarize(rows, cats) if rows else None
        summary[mode] = per_mode[mode]

    def cell(mode, name):
        s = per_mode.get(mode)
        if not s:
            return "-", "-"
        st = s["overall"] if name == "overall" else s["by_category"].get(name)
        if not st or st["judge_accuracy"] is None:
            return "-", "-"
        return f"{st['judge_accuracy'] * 100:.1f}%", f"{st['f1']:.3f}"

    for name in list(cats.values()) + ["overall"]:
        n = "-"
        for mode in ("hippomem", "full-context"):
            s = per_mode.get(mode)
            if s:
                st = s["overall"] if name == "overall" else s["by_category"].get(name)
                if st:
                    n = st["n"]
                    break
        h = cell("hippomem", name)
        f = cell("full-context", name)
        label = f"**{name}**" if name == "overall" else name
        lines.append(f"| {label} | {n} | {h[0]} | {h[1]} | {f[0]} | {f[1]} |")

    empties = []
    for mode in ("hippomem", "full-context"):
        s = per_mode.get(mode)
        if s:
            o = s["overall"]
            empties.append(f"{mode}: {o['empty_answers']} empty answers, {o['unjudged']} unreadable verdicts")
    if empties:
        lines += ["", "Answer quality checks: " + "; ".join(empties) + ". Empty answers count as wrong; "
                  "`repair` redoes them from saved context."]

    # Usage and cost
    hm = hippomem_usage(rdir)
    client = read_json(rdir / "client_usage.json", {})
    price_in, price_out = args.price_in, args.price_out
    lines += ["", "## Tokens and cost", "",
              "| Stage | Calls | Input tokens | Output tokens | Cost reported by API | Cost at list price |",
              "|---|---|---|---|---|---|"]
    total_reported = 0.0
    total_list = 0.0
    for stage, u in sorted(hm.items()):
        est = u["input_tokens"] / 1e6 * price_in + u["output_tokens"] / 1e6 * price_out
        total_reported += u["reported_cost"]
        total_list += est
        lines.append(f"| hippomem {stage} | {u['calls']} | {u['input_tokens']:,} | {u['output_tokens']:,} | "
                     f"${u['reported_cost']:.3f} | ${est:.3f} |")
    for key, u in sorted(client.items()):
        is_judge = key.startswith("judge")
        est = None if is_judge else u["input_tokens"] / 1e6 * price_in + u["output_tokens"] / 1e6 * price_out
        total_reported += u["reported_cost"]
        total_list += est or 0.0
        lines.append(f"| {key} | {u['calls']} | {u['input_tokens']:,} | {u['output_tokens']:,} | "
                     f"${u['reported_cost']:.3f} | {'-' if est is None else f'${est:.3f}'} |")
    lines += [f"| **total** | | | | **${total_reported:.2f}** | **${total_list:.2f}** (judge excluded) |", "",
              f"List price used: ${price_in} in / ${price_out} out per 1M tokens. "
              "The API column is what OpenRouter reported, where it reported it.", ""]

    ingest_secs = [read_json(p, {}).get("seconds", 0) for p in rdir.glob("*/progress.json")]
    if ingest_secs:
        lines.append(f"Longest single-conversation ingest: {fmt_secs(max(ingest_secs))}.")
    dec = [r.get("decode_ms") for r in read_jsonl(rdir / "answers_hippomem.jsonl") if r.get("decode_ms")]
    if dec:
        dec.sort()
        lines.append(f"hippomem decode latency per question: median {dec[len(dec) // 2] / 1000:.1f}s, "
                     f"p90 {dec[int(len(dec) * 0.9)] / 1000:.1f}s.")
    errs = read_json(rdir / "errors.json", {})
    if errs.get("count"):
        lines.append(f"hippomem logged {errs['count']} errors during this run (samples in errors.json).")
    text = "\n".join(lines) + "\n"
    (rdir / "report.md").write_text(text)
    write_json(rdir / "report.json", {"summary": summary, "hippomem_usage": hm, "client_usage": client})
    return text


def save_errors(rdir: Path) -> None:
    path = rdir / "errors.json"
    data = read_json(path, {"count": 0, "samples": []})
    data["count"] += ERRORS.count
    data["samples"] = (data["samples"] + ERRORS.samples)[:50]
    write_json(path, data)
    ERRORS.count, ERRORS.samples = 0, []


# ── Preflight ────────────────────────────────────────────────────────────────


async def preflight(args) -> int:
    """Check the API key, embeddings, structured output and the answer/judge models on 3 turn pairs."""
    conv = load_conversations("conv-26")[0]
    print(f"Dataset OK: {DATA_PATH} ({DATA_PATH.stat().st_size // 1024} KB)")
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        memory = make_memory(tmp_dir, args)
        await memory.setup()
        try:
            vec = memory._emb_svc.embed("hello")
            print(f"Embeddings OK: {args.embedding_model}, {len(vec)} dimensions")
            if len(vec) != 1536:
                print("FAIL: hippomem needs 1536-dimension embeddings.")
                return 1
            t0 = time.time()
            history = []
            for pair in ds.build_pairs(conv)[:3]:
                r = await memory.decode(conv.conv_id, pair.user_message, session_id="s1",
                                        conversation_history=history, timestamp=pair.timestamp)
                await memory.encode(conv.conv_id, pair.user_message, pair.assistant_response,
                                    decode_result=r, session_id="s1", conversation_history=history,
                                    timestamp=pair.timestamp)
                history.append((pair.user_message, pair.assistant_response))
            per_pair = (time.time() - t0) / 3
            q = await memory.decode(conv.conv_id, "What did Caroline talk about?", session_id="qa-check")
        finally:
            await memory.close()
        usage = hippomem_usage(tmp_dir)
    calls = sum(u["calls"] for u in usage.values())
    tin = sum(u["input_tokens"] for u in usage.values())
    tout = sum(u["output_tokens"] for u in usage.values())
    print(f"hippomem with {args.model}: {calls} LLM calls for 3 pairs + 1 question, "
          f"{tin:,} input and {tout:,} output tokens, ~{per_pair:.1f}s per pair, {ERRORS.count} errors")
    for s in ERRORS.samples[:5]:
        print("   error:", s)
    print(f"Context returned for a test question: {len(q.context)} characters")

    answer_client = scoring.ChatClient(api_key(), args.base_url, args.answer_model or args.model)
    judge_client = scoring.ChatClient(api_key(), args.base_url, args.judge_model)
    try:
        a = answer_client.complete("Reply with one word.", "Say OK.")
        print(f"Answer model OK: {answer_client.model} -> {a!r}")
        j = judge_client.complete(scoring.JUDGE_SYSTEM, scoring.JUDGE_USER.format(
            question="What colour is the sky?", gold="blue", generated="It is blue"), max_tokens=1000)
        print(f"Judge model OK: {judge_client.model} -> {scoring.parse_judge(j)}")
    except RuntimeError as e:
        print("FAIL:", e)
        return 1

    if ERRORS.count:
        print("\nWARNING: hippomem logged errors (often the model rejecting structured JSON output). "
              "Fix these before a full run, or try another --model.")
        return 1
    ing = [u for k, u in usage.items() if k.startswith("ingest")]
    in_per_pair = sum(u["input_tokens"] for u in ing) / 3
    out_per_pair = sum(u["output_tokens"] for u in ing) / 3
    smoke = load_conversations("smoke")
    pairs = sum(len(ds.build_pairs(c)) for c in smoke)
    longest = max(len(ds.build_pairs(c)) for c in smoke)
    cost = pairs * (in_per_pair * args.price_in + out_per_pair * args.price_out) / 1e6
    print(f"\nPer pair: ~{in_per_pair:,.0f} input / ~{out_per_pair:,.0f} output tokens.")
    print(f"Smoke ingest forecast: {pairs} pairs, ~${cost:.2f} at ${args.price_in}/${args.price_out} per 1M, "
          f"~{fmt_secs(per_pair * longest)} wall clock (conversations run in parallel).")
    print("Preflight passed.")
    return 0


# ── CLI ──────────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="LoCoMo benchmark for hippomem")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp, needs_run=True):
        if needs_run:
            sp.add_argument("--run", required=True, help="Run name; results go to evals/locomo/runs/<run>/")
        sp.add_argument("--convs", default="smoke", help="'smoke' (conv-26, conv-49), 'all', or ids like conv-26,conv-30")
        sp.add_argument("--model", default=os.environ.get("LOCOMO_MODEL", DEFAULT_MODEL),
                        help="Model for hippomem's own calls")
        sp.add_argument("--answer-model", default=None, help="Model that answers questions (default: --model)")
        sp.add_argument("--judge-model", default=DEFAULT_JUDGE)
        sp.add_argument("--embedding-model", default=DEFAULT_EMBEDDING)
        sp.add_argument("--base-url", default=os.environ.get("LLM_BASE_URL", DEFAULT_BASE_URL))
        sp.add_argument("--categories", type=int, nargs="+", default=list(ds.DEFAULT_CATEGORIES))
        sp.add_argument("--concurrency", type=int, default=10, help="Conversations ingested in parallel")
        sp.add_argument("--workers", type=int, default=8, help="Parallel questions per conversation")
        sp.add_argument("--max-pairs", type=int, default=None, help="Ingest only the first N pairs (for testing)")
        sp.add_argument("--max-questions", type=int, default=None, help="Only the first N questions per conversation")
        sp.add_argument("--no-consolidate", action="store_true")
        sp.add_argument("--no-self-memory", action="store_true")
        sp.add_argument("--no-raw-prompts", action="store_true",
                        help="Don't keep hippomem's full prompts and responses in the run's databases")
        sp.add_argument("--date-mode", choices=("param", "text", "both"), default="param",
                        help="How session dates reach hippomem: the encode/decode timestamp (param), "
                             "a prefix in the message text (text, the old behaviour), or both")
        sp.add_argument("--skip-full-context", action="store_true", help="Skip the full-context baseline")
        sp.add_argument("--price-in", type=float, default=DEFAULT_PRICE_IN, help="USD per 1M input tokens")
        sp.add_argument("--price-out", type=float, default=DEFAULT_PRICE_OUT, help="USD per 1M output tokens")

    sub.add_parser("download", help="Download locomo10.json")
    common(sub.add_parser("preflight", help="Check keys and models on 3 turn pairs (~1 cent)"), needs_run=False)
    for name, help_ in (("run", "ingest + answer + judge + report"), ("ingest", "load conversations into hippomem"),
                        ("answer", "answer questions"), ("judge", "grade answers"), ("report", "write report.md"),
                        ("repair", "re-answer empty answers from saved context, re-judge, report (no re-ingest)")):
        common(sub.add_parser(name, help=help_))
    return p


async def main_async(args) -> int:
    if args.command == "download":
        print(ds.download(DATA_PATH))
        return 0
    if args.command == "preflight":
        return await preflight(args)

    rdir = run_dir(args.run)
    cfg = read_json(rdir / "config.json", {})
    if args.command in ("repair", "judge", "report") and cfg.get("convs"):
        args.convs = ",".join(cfg["convs"])  # follow-up steps reuse the run's own conversations
    convs = load_conversations(args.convs)
    settings = {"date_mode": args.date_mode, "model": args.model, "answer_model": args.answer_model or args.model,
                "judge_model": args.judge_model, "embedding_model": args.embedding_model,
                "convs": [c.conv_id for c in convs], "categories": args.categories}
    if args.command in ("run", "ingest"):
        cfg.update(settings)
    else:
        # Follow-up steps don't change how the memories were built; keep what the run recorded.
        # Runs made before date_mode existed put dates in the message text.
        cfg.setdefault("date_mode", "text")
        for k, v in settings.items():
            cfg.setdefault(k, v)
    write_json(rdir / "config.json", cfg)

    steps = {"run": ["ingest", "answer", "judge", "report"],
             "repair": ["repair", "judge", "report"]}.get(args.command, [args.command])
    try:
        if "ingest" in steps:
            pairs = sum(len(ds.build_pairs(c)) for c in convs)
            log.info("Ingesting %d conversations, %d turn pairs, with %s", len(convs), pairs, args.model)
            await ingest(convs, rdir, args)
        if "answer" in steps:
            client = scoring.ChatClient(api_key(), args.base_url, args.answer_model or args.model)
            await answer_hippomem(convs, rdir, args, client)
            add_usage(rdir, "answer (hippomem)", client.usage)
            if not args.skip_full_context:
                client = scoring.ChatClient(api_key(), args.base_url, args.answer_model or args.model)
                answer_full_context(convs, rdir, args, client)
                add_usage(rdir, "answer (full-context baseline)", client.usage)
        if "repair" in steps:
            client = scoring.ChatClient(api_key(), args.base_url, args.answer_model or args.model)
            repair(convs, rdir, args, client)
            add_usage(rdir, "re-answer (repair)", client.usage)
        if "judge" in steps:
            client = scoring.ChatClient(api_key(), args.base_url, args.judge_model)
            for mode in ("hippomem", "full-context"):
                if (rdir / f"answers_{mode}.jsonl").exists():
                    judge(rdir, mode, args, client)
            add_usage(rdir, "judge", client.usage)
    finally:
        save_errors(rdir)
    if "report" in steps:
        print(report(rdir, args))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    for noisy in ("hippomem", "urllib3", "httpx", "faiss"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    args = build_parser().parse_args(argv)
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
