#!/usr/bin/env python3
"""Flat memory + evolution (phase/turn/log/delta) for DCI scratch/.

Usage (from corpus cwd):
  python3 scratch/mem.py show
  python3 scratch/mem.py tick                 # bump turn (call once per agent turn)
  python3 scratch/mem.py phase gather         # explore|gather|answer
  python3 scratch/mem.py claim "fact" --quote "snippet" [--source grep]
  python3 scratch/mem.py open "sub-question"
  python3 scratch/mem.py dead "query" --why "empty"
  python3 scratch/mem.py resolve open-1
  python3 scratch/mem.py drop claim-2
  python3 scratch/mem.py init
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent
JSON_PATH = ROOT / "memory.json"
MD_PATH = ROOT / "memory.md"
PHASES = ("explore", "gather", "answer")

EMPTY: Dict[str, Any] = {
    "phase": "explore",
    "turn": 0,
    "claims": [],
    "open": [],
    "dead": [],
    "log": [],
    "last_show_log_len": 0,
    "next_id": {"claim": 1, "open": 1, "dead": 1},
}


def load() -> dict:
    if not JSON_PATH.exists():
        return json.loads(json.dumps(EMPTY))
    data = json.loads(JSON_PATH.read_text(encoding="utf-8"))
    for k, v in EMPTY.items():
        data.setdefault(k, json.loads(json.dumps(v)) if isinstance(v, (dict, list)) else v)
    return data


def save(data: dict) -> None:
    JSON_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    MD_PATH.write_text(render_md(data), encoding="utf-8")


def alloc(data: dict, kind: str) -> str:
    n = int(data["next_id"].get(kind, 1))
    data["next_id"][kind] = n + 1
    return f"{kind}-{n}"


def append_log(data: dict, msg: str) -> None:
    data["log"].append({"t": int(data.get("turn", 0)), "msg": msg})


def find_item(data: dict, item_id: str):
    for key in ("claims", "open", "dead"):
        for i, item in enumerate(data[key]):
            if item.get("id") == item_id:
                return key, i, item
    return None, None, None


def active_items(items: List[dict]) -> List[dict]:
    return [x for x in items if x.get("status", "active") == "active"]


def delta_lines(data: dict) -> List[str]:
    start = int(data.get("last_show_log_len", 0))
    recent = data.get("log") or []
    chunk = recent[start:]
    if not chunk:
        return ["- (no changes since last show)"]
    out = []
    for e in chunk:
        out.append(f"- t{e.get('t', '?')}: {e.get('msg', '')}")
    return out


def render_md(data: dict) -> str:
    lines = [
        "# Memory dashboard (flat + evolution)",
        "",
        f"phase: {data.get('phase', 'explore')} | turn: {data.get('turn', 0)}",
        "",
        "## Delta since last show",
    ]
    lines.extend(delta_lines(data))
    lines.append("")
    lines.append("## Claims (active)")
    claims = active_items(data.get("claims") or [])
    if not claims:
        lines.append("- (none)")
    else:
        for c in claims:
            q = (c.get("quote") or "").replace("\n", " ")
            src = c.get("source") or ""
            lines.append(f"- {c['id']}: {c['text']}" + (f" [{src}]" if src else ""))
            if q:
                lines.append(f"  quote: {q[:280]}")
    lines.append("")
    lines.append("## Open (active)")
    opens = active_items(data.get("open") or [])
    if not opens:
        lines.append("- (none)")
    else:
        for c in opens:
            lines.append(f"- {c['id']}: {c['text']}")
    lines.append("")
    lines.append("## Dead ends (active)")
    deads = active_items(data.get("dead") or [])
    if not deads:
        lines.append("- (none)")
    else:
        for c in deads:
            why = c.get("why") or ""
            lines.append(f"- {c['id']}: {c['text']}" + (f" ({why})" if why else ""))
    lines.append("")
    lines.append("## Recent log (last 5)")
    log = data.get("log") or []
    if not log:
        lines.append("- (none)")
    else:
        for e in log[-5:]:
            lines.append(f"- t{e.get('t', '?')}: {e.get('msg', '')}")
    lines.append("")
    return "\n".join(lines)


def cmd_init(_: argparse.Namespace) -> None:
    data = json.loads(json.dumps(EMPTY))
    append_log(data, "init phase=explore")
    save(data)
    # first show consumes delta baseline after printing once with init log visible
    print(MD_PATH.read_text(encoding="utf-8"), end="")
    data = load()
    data["last_show_log_len"] = len(data.get("log") or [])
    save(data)


def cmd_show(_: argparse.Namespace) -> None:
    data = load()
    # render with current delta, then advance watermark
    text = render_md(data)
    MD_PATH.write_text(text, encoding="utf-8")
    print(text, end="")
    data["last_show_log_len"] = len(data.get("log") or [])
    JSON_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    MD_PATH.write_text(render_md(data), encoding="utf-8")


def cmd_tick(_: argparse.Namespace) -> None:
    data = load()
    data["turn"] = int(data.get("turn", 0)) + 1
    append_log(data, f"tick -> turn {data['turn']}")
    save(data)
    print(f"turn={data['turn']}")
    cmd_show(_)


def cmd_phase(args: argparse.Namespace) -> None:
    phase = args.phase.strip().lower()
    if phase not in PHASES:
        print(f"error: phase must be one of {PHASES}", file=sys.stderr)
        sys.exit(2)
    data = load()
    old = data.get("phase")
    if old != phase:
        data["phase"] = phase
        append_log(data, f"phase {old} -> {phase}")
        save(data)
        print(f"phase={phase}")
    else:
        print(f"phase unchanged ({phase})")
    cmd_show(args)


def cmd_claim(args: argparse.Namespace) -> None:
    data = load()
    quote = (args.quote or "").strip()
    if not quote:
        print("error: claim requires --quote", file=sys.stderr)
        sys.exit(2)
    item = {
        "id": alloc(data, "claim"),
        "text": args.text.strip(),
        "quote": quote,
        "source": (args.source or "").strip(),
        "status": "active",
        "updated_turn": int(data.get("turn", 0)),
    }
    data["claims"].append(item)
    append_log(data, f"+{item['id']} {item['text'][:120]}")
    if data.get("phase") == "explore" and len(active_items(data["claims"])) >= 1:
        # soft hint in log only; model still sets phase explicitly
        append_log(data, "hint: consider phase gather")
    save(data)
    print(f"added {item['id']}")
    cmd_show(args)


def cmd_open(args: argparse.Namespace) -> None:
    data = load()
    item = {
        "id": alloc(data, "open"),
        "text": args.text.strip(),
        "status": "active",
        "updated_turn": int(data.get("turn", 0)),
    }
    data["open"].append(item)
    append_log(data, f"+{item['id']} {item['text'][:120]}")
    save(data)
    print(f"added {item['id']}")
    cmd_show(args)


def cmd_dead(args: argparse.Namespace) -> None:
    data = load()
    item = {
        "id": alloc(data, "dead"),
        "text": args.text.strip(),
        "why": (args.why or "").strip(),
        "status": "active",
        "updated_turn": int(data.get("turn", 0)),
    }
    data["dead"].append(item)
    why = f" ({item['why']})" if item["why"] else ""
    append_log(data, f"+{item['id']} {item['text'][:100]}{why}")
    save(data)
    print(f"added {item['id']}")
    cmd_show(args)


def cmd_resolve(args: argparse.Namespace) -> None:
    data = load()
    key, idx, item = find_item(data, args.id)
    if item is None or key != "open":
        print(f"error: open id not found: {args.id}", file=sys.stderr)
        sys.exit(2)
    item["status"] = "resolved"
    item["updated_turn"] = int(data.get("turn", 0))
    # keep in list but inactive; also remove from active view
    append_log(data, f"{args.id} -> resolved")
    save(data)
    print(f"resolved {args.id}")
    cmd_show(args)


def cmd_drop(args: argparse.Namespace) -> None:
    data = load()
    key, idx, item = find_item(data, args.id)
    if item is None:
        print(f"error: id not found: {args.id}", file=sys.stderr)
        sys.exit(2)
    item["status"] = "superseded"
    item["updated_turn"] = int(data.get("turn", 0))
    append_log(data, f"{args.id} -> superseded ({key})")
    save(data)
    print(f"dropped {args.id}")
    cmd_show(args)


def main() -> None:
    p = argparse.ArgumentParser(description="Flat+evo DCI memory dashboard")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init").set_defaults(func=cmd_init)
    sub.add_parser("show").set_defaults(func=cmd_show)
    sub.add_parser("tick").set_defaults(func=cmd_tick)

    ph = sub.add_parser("phase")
    ph.add_argument("phase", choices=PHASES)
    ph.set_defaults(func=cmd_phase)

    c = sub.add_parser("claim")
    c.add_argument("text")
    c.add_argument("--quote", required=True)
    c.add_argument("--source", default="")
    c.set_defaults(func=cmd_claim)

    o = sub.add_parser("open")
    o.add_argument("text")
    o.set_defaults(func=cmd_open)

    d = sub.add_parser("dead")
    d.add_argument("text")
    d.add_argument("--why", default="")
    d.set_defaults(func=cmd_dead)

    r = sub.add_parser("resolve")
    r.add_argument("id")
    r.set_defaults(func=cmd_resolve)

    x = sub.add_parser("drop")
    x.add_argument("id")
    x.set_defaults(func=cmd_drop)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
