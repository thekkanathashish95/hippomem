# LoCoMo benchmark for hippomem

This folder runs hippomem on the [LoCoMo](https://github.com/snap-research/locomo) benchmark (10 long, multi-session conversations between two people, 1,986 questions). It reports LLM-judge accuracy and token F1 per question category, the tokens and cost spent, and a **full-context baseline**: the same questions answered with the whole conversation in the prompt.

## Quick start (smoke run, about $2 and under an hour)

```bash
pip install -e ".[dev]"
export OPENROUTER_API_KEY=sk-or-...

# 1. Check the key, the embeddings and the models on 3 turn pairs (costs about a cent)
python -m evals.locomo.run_locomo preflight

# 2. Smoke run: conv-26 + conv-49, 308 questions, all four categories
caffeinate -i python -m evals.locomo.run_locomo run --run smoke-deepseek --convs smoke
```

`caffeinate -i` keeps a Mac awake until the command finishes. The results go to `evals/locomo/runs/smoke-deepseek/report.md`.

The run can be resumed. If it stops for any reason, run the same command again and it picks up from the last finished turn or question.

## Full run (all 10 conversations, 1,540 questions)

```bash
caffeinate -i python -m evals.locomo.run_locomo run --run full-deepseek --convs all
```

## What it does

1. **Ingest.** Each conversation gets its own SQLite database and FAISS folder. Turns are paired as (user, assistant) inside each session. For each pair the harness calls `decode()` and then `encode()`, like a real app. Without a decode result, encode always takes the cold-start path. Each LoCoMo session becomes a hippomem session. `consolidate()` runs once at the end of each conversation. Conversations ingest in parallel (`--concurrency`, default 10).
2. **Answer.** For every question, `decode()` runs in a fresh session and returns hippomem's context. The answer model then answers from that context in a short phrase. The full-context baseline answers the same questions with the whole transcript instead.
3. **Judge.** A separate judge model marks each answer CORRECT or WRONG. The judge is generous on wording and strict on facts, close to the Mem0 LoCoMo judge. Token F1 is computed too, to compare with older runs.
4. **Report.** `report.md` has accuracy per category for hippomem and for full context, and tokens and cost per stage. hippomem's own calls are read from its call log, which the harness keeps (`inspector_ttl_days=0`).

## What is saved

Everything is kept in `evals/locomo/runs/<run>/`, so nothing needs to be re-run to look at the results again.

| File | Contents |
|---|---|
| `answers_hippomem.jsonl` | One line per question: question, gold answer, evidence turn ids, hippomem's full retrieved context, decode reasoning, memory ids used, the answer, decode latency, answer tokens |
| `answers_full-context.jsonl` | Same for the full-context baseline |
| `judged_<mode>.jsonl` | The answer lines plus the judge's verdict, its raw reply, its tokens, and F1 |
| `<conv>/hippomem.db` and `<conv>/vectors/` | The full memory store built for each conversation, including every hippomem LLM call with its prompt, response, tokens, cost and latency |
| `<conv>/progress.json` | Ingest progress and time taken |
| `report.md`, `report.json` | Scores per category, tokens and cost per stage |
| `client_usage.json`, `errors.json`, `config.json` | Answer and judge token totals, any hippomem errors, and the settings used |

Use `--no-raw-prompts` to skip saving hippomem's prompts if disk space matters. Without it, expect roughly 50 MB for a smoke run and 300 MB for a full run.

To browse a conversation's memories in Studio:

```bash
DB_URL=sqlite:///evals/locomo/runs/smoke-deepseek/conv-26/hippomem.db \
VECTOR_DIR=evals/locomo/runs/smoke-deepseek/conv-26/vectors \
LLM_API_KEY=$OPENROUTER_API_KEY hippomem serve
```

The user id in Studio is the conversation id, for example `conv-26`.

## Choices that affect the score

- **Dates.** By default (`--date-mode param`) each turn's session date is passed as the `timestamp` of `decode()` and `encode()`, so hippomem dates the memories it writes. Questions are asked as of the last session's date. `--date-mode text` reproduces the first smoke run, where the date was only a prefix in the message text, and `both` does both. Recency decay still runs on wall-clock time, so a year of chat ingested in an hour decays differently from real use.
- **Two speakers.** LoCoMo is two people talking, and hippomem expects a user and an assistant. The first turn of each pair plays the user and the second plays the assistant. Names stay in the text. Self memory is built for whoever is in the user slot, so it mixes both people. Use `--no-self-memory` to compare.
- **Photos.** Photo turns carry their caption as text: `[shares a photo: ...]`.
- **Categories.** Categories 1 to 4 run by default: 1 multi-hop (282), 2 temporal (321), 3 open-domain (96) and 4 single-hop (841). Category 5 (adversarial, 446) is skipped, as in most published results. The numbering follows the Mem0 evaluation, and several papers label these categories differently.

## Defaults and options

| Option | Default | Meaning |
|---|---|---|
| `--model` | `deepseek/deepseek-v4.1-flash` | Model for hippomem's own calls |
| `--answer-model` | same as `--model` | Model that answers the questions |
| `--judge-model` | `openai/gpt-5.6-luna` | Judge |
| `--embedding-model` | `openai/text-embedding-3-small` | Must return 1536 dimensions |
| `--base-url` | `https://openrouter.ai/api/v1` | Any OpenAI-compatible endpoint |
| `--convs` | `smoke` | `smoke`, `all`, or ids such as `conv-26,conv-30` |
| `--price-in`, `--price-out` | `0.05`, `0.48` | USD per 1M tokens, used for the cost estimate |
| `--max-pairs`, `--max-questions` | none | Cut the run short for testing |
| `--skip-full-context` | off | Skip the baseline |
| `--no-consolidate`, `--no-self-memory` | off | Ablations |

The steps can also be run one at a time: `ingest`, `answer`, `judge`, `report`.

## Repairing a finished run

`python -m evals.locomo.run_locomo repair --run <run>` answers again every question whose saved answer is empty. It uses the saved hippomem context, so there is no new decode and no re-ingest. It then re-judges those questions and writes a new report. This costs cents.

Empty answers happen when a reasoning model spends its whole token budget thinking. The answer calls now allow 2,000 tokens, and an empty reply is retried with double the budget.

## Troubleshooting

- **Preflight says hippomem logged errors.** This usually means the model rejected hippomem's strict JSON-schema output. Try another `--model`, for example `openai/gpt-oss-120b`, `anthropic/claude-haiku-5.5` or `openai/gpt-5.6-luna`, and update `--price-in` and `--price-out` to match it.
- **Embeddings fail.** Check that `--embedding-model` exists on your provider. On OpenAI directly, it is `text-embedding-3-small`.
