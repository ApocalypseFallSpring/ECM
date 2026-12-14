#!/usr/bin/env python3
"""Flat memory dashboard helper for DCI scratch/.

Usage (from corpus cwd):
  python3 scratch/mem.py show
  python3 scratch/mem.py claim "fact" --quote "snippet"
  python3 scratch/mem.py open "sub-question"
  python3 scratch/mem.py dead "query" --why "empty"
  python3 scratch/mem.py resolve open-1
  python3 scratch/mem.py drop claim-2
  python3 scratch/mem.py init
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
JSON_PATH = ROOT / "memory.json"
MD_PATH = ROOT / "memory.md"

EMPTY = {
    "claims": [],
    "open": [],
    "dead": [],
    "next_id": {"claim": 1, "open": 1, "dead": 1},
}


def load() -> dict:
    if not JSON_PATH.exists():
        return json.loads(json.dumps(EMPTY))
    return json.loads(JSON_PATH.read_text(encoding="utf-8"))


def save(data: dict) -> None:
    JSON_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    MD_PATH.write_text(render_md(data), encoding="utf-8")


def render_md(data: dict) -> str:
    lines = ["# Memory dashboard (flat)", ""]
    lines.append("## Claims (verified)")
    if not data["claims"]:
        lines.append("- (none)")
    else:
        for c in data["claims"]:
            q = (c.get("quote") or "").replace("\n", " ")
            lines.append(f"- {c['id']}: {c['text']}")
            if q:
                lines.append(f"  quote: {q[:300]}")
    lines.append("")
    lines.append("## Open")
    if not data["open"]:
        lines.append("- (none)")
    else:
        for c in data["open"]:
            lines.append(f"- {c['id']}: {c['text']}")
    lines.append("")
    lines.append("## Dead ends")
    if not data["dead"]:
        lines.append("- (none)")
    else:
        for c in data["dead"]:
            why = c.get("why") or ""
            lines.append(f"- {c['id']}: {c['text']}" + (f" ({why})" if why else ""))
    lines.append("")
    return "\n".join(lines)


def alloc(data: dict, kind: str) -> str:
    n = int(data["next_id"].get(kind, 1))
    data["next_id"][kind] = n + 1
    return f"{kind}-{n}"


def find_item(data: dict, item_id: str):
    for key in ("claims", "open", "dead"):
        for i, item in enumerate(data[key]):
            if item.get("id") == item_id:
                return key, i, item
    return None, None, None


def cmd_init(_: argparse.Namespace) -> None:
    save(json.loads(json.dumps(EMPTY)))
    print(MD_PATH.read_text(encoding="utf-8"), end="")


def cmd_show(_: argparse.Namespace) -> None:
    if not MD_PATH.exists():
        save(load())
    print(MD_PATH.read_text(encoding="utf-8"), end="")


def cmd_claim(args: argparse.Namespace) -> None:
    data = load()
    item = {
        "id": alloc(data, "claim"),
        "text": args.text.strip(),
        "quote": (args.quote or "").strip(),
    }
    if not item["quote"]:
        print("error: claim requires --quote from document.txt or script output", file=sys.stderr)
        sys.exit(2)
    data["claims"].append(item)
    save(data)
    print(f"added {item['id']}")
    cmd_show(args)


def cmd_open(args: argparse.Namespace) -> None:
    data = load()
    item = {"id": alloc(data, "open"), "text": args.text.strip()}
    data["open"].append(item)
    save(data)
    print(f"added {item['id']}")
    cmd_show(args)


def cmd_dead(args: argparse.Namespace) -> None:
    data = load()
    item = {
        "id": alloc(data, "dead"),
        "text": args.text.strip(),
        "why": (args.why or "").strip(),
    }
    data["dead"].append(item)
    save(data)
    print(f"added {item['id']}")
    cmd_show(args)


def cmd_resolve(args: argparse.Namespace) -> None:
    data = load()
    key, idx, item = find_item(data, args.id)
    if item is None or key != "open":
        print(f"error: open id not found: {args.id}", file=sys.stderr)
        sys.exit(2)
    data["open"].pop(idx)
    save(data)
    print(f"resolved {args.id}")
    cmd_show(args)


def cmd_drop(args: argparse.Namespace) -> None:
    data = load()
    key, idx, item = find_item(data, args.id)
    if item is None:
        print(f"error: id not found: {args.id}", file=sys.stderr)
        sys.exit(2)
    data[key].pop(idx)
    save(data)
    print(f"dropped {args.id} from {key}")
    cmd_show(args)


def main() -> None:
    p = argparse.ArgumentParser(description="Flat DCI memory dashboard")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init").set_defaults(func=cmd_init)
    sub.add_parser("show").set_defaults(func=cmd_show)

    c = sub.add_parser("claim")
    c.add_argument("text")
    c.add_argument("--quote", required=True)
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
