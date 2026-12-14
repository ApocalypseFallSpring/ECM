#!/usr/bin/env python3
"""Evolving Understanding Memory (EUM) helper for DCI scratch/.

Same integration surface as flat mem (scratch/mem.py + memory.md), but updates
are performed by a Memory Agent that Connects new evidence to prior understanding,
Revises the working narrative, Guides next exploration, and may optionally emit
an Understanding-driven Evidence Request (V1 mechanism 1).

Usage (from corpus cwd):
  python3 scratch/mem.py init
  python3 scratch/mem.py show
  python3 scratch/mem.py update --evidence "..." [--locus "..."] [--note "..."]
  python3 scratch/mem.py set-question "..."   # usually done by the runner
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent
JSON_PATH = ROOT / "memory.json"
MD_PATH = ROOT / "memory.md"
QUESTION_PATH = ROOT / "question.txt"
UPDATE_PROMPT_PATH = ROOT / "memory_agent_prompt.txt"
HISTORY_PATH = ROOT / "update_history.jsonl"

EMPTY: Dict[str, Any] = {
    "version": "eum_v1_m1",
    "question": "",
    "understanding_md": "",
    "update_count": 0,
}

DEFAULT_BOARD = """# Evolving Understanding Memory

## Current understanding
- (empty — no evidence integrated yet)

## Evidence notes
- (none)

## Exploration hint
- Start by searching the document for entities, events, or quantities named in the question. After each useful find, call `python3 scratch/mem.py update` with the evidence snippet and a short locus.
"""

MEMORY_AGENT_SYSTEM = """You are the Memory Agent in a document QA system.
You do NOT search the document yourself. You maintain a working understanding of the question
as the Solver discovers evidence.

Given:
- the question
- the previous evolving understanding (may be empty)
- new evidence text + optional document locus
- optional Solver interpretation (treat as a hypothesis, not ground truth)

Perform these cognitive operations (do not invent document facts beyond the new evidence):
1) Connect — relate the new evidence to the existing understanding (or note that no link is clear yet).
2) Revise — rewrite the overall working understanding when needed. Prefer revising prior narrative
   over appending disconnected bullets. If nothing should change, keep prior understanding.
3) Guide — end with a contextual exploration hint: what to re-read or look for next and why.
   Do NOT emit a shell/search command; emit a reasoning hint the Solver can act on.
4) Evidence request (optional) — only when a specific evidence relation needs clarifying to advance
   the current understanding. State what to check, why relative to a current judgment/gap, and what
   kind of return would support/revise/challenge that part. Not a tool command. Omit the section if
   no such focused need exists.

Output ONLY markdown for the memory board, using roughly these sections (you may adapt headings
to the question type — counting, timeline, why/causal, etc.):

# Evolving Understanding Memory

## Current understanding
...

## Evidence notes
- short notes with loci when available (do not dump long quotes)

## Exploration hint
...

## Evidence request
(omit entirely unless warranted)
- Target / Why / Hoped-for evidence

Keep the board concise (aim under ~450 words). Critical evidence should keep a locus for re-reading,
not a full verbatim dump.
"""


def _load_env_files() -> None:
    for path in (
        Path("/root/autodl-tmp/verified_reading/.env"),
        Path("/root/autodl-tmp/DCI-Agent-Lite/.env"),
    ):
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def load() -> dict:
    if not JSON_PATH.exists():
        return json.loads(json.dumps(EMPTY))
    data = json.loads(JSON_PATH.read_text(encoding="utf-8"))
    for k, v in EMPTY.items():
        data.setdefault(k, json.loads(json.dumps(v)) if isinstance(v, (dict, list)) else v)
    return data


def save(data: dict) -> None:
    md = (data.get("understanding_md") or "").strip() or DEFAULT_BOARD
    data["understanding_md"] = md
    JSON_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    MD_PATH.write_text(md if md.endswith("\n") else md + "\n", encoding="utf-8")


def get_question(data: dict) -> str:
    if data.get("question"):
        return str(data["question"])
    if QUESTION_PATH.exists():
        return QUESTION_PATH.read_text(encoding="utf-8", errors="ignore").strip()
    return ""


def append_history(record: dict) -> None:
    with HISTORY_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def call_memory_agent(question: str, prev_md: str, evidence: str, locus: str, note: str) -> str:
    _load_env_files()
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    base = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
    model = os.environ.get("EUM_MEMORY_MODEL") or os.environ.get("DEEPSEEK_MEMORY_MODEL") or "deepseek-flash"
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY missing for Memory Agent update")

    system = MEMORY_AGENT_SYSTEM
    if UPDATE_PROMPT_PATH.exists():
        system = UPDATE_PROMPT_PATH.read_text(encoding="utf-8")

    user = (
        f"QUESTION:\n{question or '(unknown)'}\n\n"
        f"PREVIOUS MEMORY BOARD:\n{prev_md.strip() or '(empty)'}\n\n"
        f"NEW EVIDENCE:\n{evidence.strip()}\n\n"
        f"LOCUS (document location hint):\n{(locus or '(not provided)').strip()}\n\n"
        f"SOLVER INTERPRETATION (optional, not authoritative):\n{(note or '(none)').strip()}\n\n"
        "Now Connect → Revise → Guide, and optionally add an Evidence request only if a concrete "
        "clarification is warranted. Output the full updated memory board markdown only."
    )

    body = json.dumps(
        {
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        base + "/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    text = payload["choices"][0]["message"]["content"].strip()
    # strip accidental fences
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    if "# Evolving" not in text and "## Current understanding" not in text:
        # still accept free-form, but ensure a hint section exists
        if "## Exploration hint" not in text:
            text = text + "\n\n## Exploration hint\n- Continue gathering evidence relevant to unresolved parts of the understanding.\n"
    return text


def fallback_board(prev_md: str, evidence: str, locus: str, note: str) -> str:
    prev = prev_md.strip() or DEFAULT_BOARD
    add = [
        "",
        "### Pending evidence (Memory Agent unavailable; appended raw)",
        f"- locus: {locus or 'n/a'}",
        f"- evidence: {evidence.strip()[:500]}",
    ]
    if note.strip():
        add.append(f"- solver_note: {note.strip()[:300]}")
    add.append("")
    add.append("## Exploration hint")
    add.append("- Re-read the appended evidence in context and integrate it into the overall understanding on the next update.")
    # replace trailing hint or append
    if "## Exploration hint" in prev:
        prev = prev.split("## Exploration hint")[0].rstrip()
    return prev + "\n" + "\n".join(add) + "\n"


def cmd_init(_: argparse.Namespace) -> None:
    data = json.loads(json.dumps(EMPTY))
    if QUESTION_PATH.exists():
        data["question"] = QUESTION_PATH.read_text(encoding="utf-8", errors="ignore").strip()
    data["understanding_md"] = DEFAULT_BOARD
    save(data)
    print(MD_PATH.read_text(encoding="utf-8"), end="")


def cmd_show(_: argparse.Namespace) -> None:
    if not MD_PATH.exists():
        save(load())
    print(MD_PATH.read_text(encoding="utf-8"), end="")


def cmd_set_question(args: argparse.Namespace) -> None:
    data = load()
    q = args.text.strip()
    data["question"] = q
    QUESTION_PATH.write_text(q + "\n", encoding="utf-8")
    if not (data.get("understanding_md") or "").strip():
        data["understanding_md"] = DEFAULT_BOARD
    save(data)
    print("question set")
    cmd_show(args)


def cmd_update(args: argparse.Namespace) -> None:
    data = load()
    evidence = (args.evidence or "").strip()
    if not evidence:
        print("error: --evidence is required", file=sys.stderr)
        sys.exit(2)
    locus = (args.locus or "").strip()
    note = (args.note or "").strip()
    question = get_question(data)
    prev = (data.get("understanding_md") or "").strip() or DEFAULT_BOARD

    err: Optional[str] = None
    try:
        new_md = call_memory_agent(question, prev, evidence, locus, note)
    except Exception as e:  # noqa: BLE001 — keep solver unblocked
        err = str(e)
        new_md = fallback_board(prev, evidence, locus, note)

    data["understanding_md"] = new_md
    data["update_count"] = int(data.get("update_count") or 0) + 1
    if question and not data.get("question"):
        data["question"] = question
    save(data)
    append_history(
        {
            "update_count": data["update_count"],
            "locus": locus,
            "evidence": evidence[:2000],
            "note": note[:1000],
            "error": err,
            "board_chars": len(new_md),
        }
    )
    if err:
        print(f"[memory-agent] fallback used: {err}", file=sys.stderr)
    else:
        print(f"[memory-agent] updated (n={data['update_count']})")
    cmd_show(args)


def main() -> None:
    p = argparse.ArgumentParser(description="EUM DCI memory dashboard")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init").set_defaults(func=cmd_init)
    sub.add_parser("show").set_defaults(func=cmd_show)

    sq = sub.add_parser("set-question")
    sq.add_argument("text")
    sq.set_defaults(func=cmd_set_question)

    u = sub.add_parser("update")
    u.add_argument("--evidence", required=True, help="verbatim or close snippet from document/script")
    u.add_argument("--locus", default="", help="location hint, e.g. line range or scene name")
    u.add_argument("--note", default="", help="optional Solver interpretation (not authoritative)")
    u.set_defaults(func=cmd_update)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
