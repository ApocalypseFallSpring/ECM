#!/usr/bin/env python3
"""Git-like tree memory dashboard for DCI scratch/.

Epistemic board (claims/open/dead) + exploration tree (nodes/cursor).

Usage (from corpus cwd):
  python3 scratch/mem.py show
  python3 scratch/mem.py branch "grep keyword X"
  python3 scratch/mem.py claim "fact" --quote "snippet"
  python3 scratch/mem.py open "what next"
  python3 scratch/mem.py fail --why "empty"          # mark cursor dead, back to parent
  python3 scratch/mem.py done                        # mark cursor done
  python3 scratch/mem.py checkout n2                 # move cursor (backtrack)
  python3 scratch/mem.py resolve open-1
  python3 scratch/mem.py drop claim-1
  python3 scratch/mem.py init
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent
JSON_PATH = ROOT / "memory.json"
MD_PATH = ROOT / "memory.md"

EMPTY: Dict[str, Any] = {
    "nodes": [{"id": "n0", "parent": None, "action": "root", "status": "done"}],
    "cursor": "n0",
    "claims": [],
    "open": [],
    "dead": [],
    "next_id": {"node": 1, "claim": 1, "open": 1, "dead": 1},
}


def load() -> dict:
    if not JSON_PATH.exists():
        return json.loads(json.dumps(EMPTY))
    data = json.loads(JSON_PATH.read_text(encoding="utf-8"))
    # migrate flat -> tree if needed
    if "nodes" not in data:
        data["nodes"] = [{"id": "n0", "parent": None, "action": "root", "status": "done"}]
        data["cursor"] = "n0"
        data.setdefault("next_id", {})
        data["next_id"].setdefault("node", 1)
        for key in ("claims", "open", "dead"):
            for item in data.get(key) or []:
                item.setdefault("node", "n0")
    return data


def save(data: dict) -> None:
    JSON_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    MD_PATH.write_text(render_md(data), encoding="utf-8")


def alloc(data: dict, kind: str) -> str:
    prefix = {"node": "n", "claim": "claim", "open": "open", "dead": "dead"}[kind]
    n = int(data["next_id"].get(kind, 1))
    data["next_id"][kind] = n + 1
    return f"{prefix}-{n}" if kind != "node" else f"n{n}"


def node_map(data: dict) -> Dict[str, dict]:
    return {n["id"]: n for n in data["nodes"]}


def get_node(data: dict, nid: str) -> dict:
    m = node_map(data)
    if nid not in m:
        raise KeyError(nid)
    return m[nid]


def children(data: dict, nid: str) -> List[dict]:
    return [n for n in data["nodes"] if n.get("parent") == nid]


def path_ids(data: dict, nid: str) -> List[str]:
    m = node_map(data)
    out: List[str] = []
    cur: Optional[str] = nid
    seen = set()
    while cur and cur not in seen:
        seen.add(cur)
        out.append(cur)
        cur = m[cur].get("parent") if cur in m else None
    out.reverse()
    return out


def render_tree(data: dict) -> List[str]:
    lines = ["## Exploration tree", f"cursor: {data.get('cursor')}"]
    m = node_map(data)

    def walk(nid: str, prefix: str, is_last: bool) -> None:
        node = m[nid]
        branch = "└─ " if is_last else "├─ "
        mark = "◀" if nid == data.get("cursor") else " "
        lines.append(f"{prefix}{branch}{nid} [{node.get('status')}] {node.get('action')}{mark}")
        kids = children(data, nid)
        ext = "    " if is_last else "│   "
        for i, kid in enumerate(kids):
            walk(kid["id"], prefix + ext, i == len(kids) - 1)

    # roots
    roots = [n for n in data["nodes"] if n.get("parent") is None]
    for i, r in enumerate(roots):
        mark = " ◀" if r["id"] == data.get("cursor") else ""
        lines.append(f"{r['id']} [{r.get('status')}] {r.get('action')}{mark}")
        kids = children(data, r["id"])
        for j, kid in enumerate(kids):
            walk(kid["id"], "", j == len(kids) - 1)
    return lines


def render_md(data: dict) -> str:
    lines = ["# Memory dashboard (tree)", ""]
    lines.extend(render_tree(data))
    lines.append("")
    cursor = data.get("cursor")
    lines.append(f"## Path to cursor")
    lines.append(" → ".join(path_ids(data, cursor)) if cursor else "(none)")
    lines.append("")
    lines.append("## Claims (verified)")
    if not data["claims"]:
        lines.append("- (none)")
    else:
        for c in data["claims"]:
            q = (c.get("quote") or "").replace("\n", " ")
            lines.append(f"- {c['id']} @{c.get('node','?')}: {c['text']}")
            if q:
                lines.append(f"  quote: {q[:280]}")
    lines.append("")
    lines.append("## Open")
    if not data["open"]:
        lines.append("- (none)")
    else:
        for c in data["open"]:
            lines.append(f"- {c['id']} @{c.get('node','?')}: {c['text']}")
    lines.append("")
    lines.append("## Dead ends")
    if not data["dead"]:
        lines.append("- (none)")
    else:
        for c in data["dead"]:
            why = c.get("why") or ""
            lines.append(
                f"- {c['id']} @{c.get('node','?')}: {c['text']}" + (f" ({why})" if why else "")
            )
    lines.append("")
    return "\n".join(lines)


def find_item(data: dict, item_id: str) -> Tuple[Optional[str], Optional[int], Optional[dict]]:
    for key in ("claims", "open", "dead"):
        for i, item in enumerate(data[key]):
            if item.get("id") == item_id:
                return key, i, item
    return None, None, None


def cmd_init(_: argparse.Namespace) -> None:
    save(json.loads(json.dumps(EMPTY)))
    print(MD_PATH.read_text(encoding="utf-8"), end="")


def cmd_show(_: argparse.Namespace) -> None:
    data = load()
    if not MD_PATH.exists():
        save(data)
    else:
        # refresh md from json
        MD_PATH.write_text(render_md(data), encoding="utf-8")
    print(MD_PATH.read_text(encoding="utf-8"), end="")


def cmd_branch(args: argparse.Namespace) -> None:
    data = load()
    parent = data["cursor"]
    get_node(data, parent)  # validate
    nid = alloc(data, "node")
    data["nodes"].append(
        {"id": nid, "parent": parent, "action": args.action.strip(), "status": "open"}
    )
    data["cursor"] = nid
    save(data)
    print(f"branched {nid} under {parent}; cursor={nid}")
    cmd_show(args)


def cmd_checkout(args: argparse.Namespace) -> None:
    data = load()
    get_node(data, args.id)
    data["cursor"] = args.id
    save(data)
    print(f"cursor={args.id}")
    cmd_show(args)


def cmd_done(args: argparse.Namespace) -> None:
    data = load()
    node = get_node(data, data["cursor"])
    if node["id"] == "n0":
        print("error: cannot done root", file=sys.stderr)
        sys.exit(2)
    node["status"] = "done"
    save(data)
    print(f"done {node['id']}")
    cmd_show(args)


def cmd_fail(args: argparse.Namespace) -> None:
    data = load()
    node = get_node(data, data["cursor"])
    if node["id"] == "n0":
        print("error: cannot fail root", file=sys.stderr)
        sys.exit(2)
    node["status"] = "dead"
    why = (args.why or "").strip()
    dead_id = alloc(data, "dead")
    data["dead"].append(
        {
            "id": dead_id,
            "text": node.get("action") or "",
            "why": why,
            "node": node["id"],
        }
    )
    parent = node.get("parent") or "n0"
    data["cursor"] = parent
    save(data)
    print(f"fail {node['id']} -> cursor={parent} ({dead_id})")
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
        "node": data["cursor"],
    }
    data["claims"].append(item)
    save(data)
    print(f"added {item['id']} @{item['node']}")
    cmd_show(args)


def cmd_open(args: argparse.Namespace) -> None:
    data = load()
    item = {"id": alloc(data, "open"), "text": args.text.strip(), "node": data["cursor"]}
    data["open"].append(item)
    save(data)
    print(f"added {item['id']} @{item['node']}")
    cmd_show(args)


def cmd_dead(args: argparse.Namespace) -> None:
    """Record a dead-end note without moving cursor (unlike fail)."""
    data = load()
    item = {
        "id": alloc(data, "dead"),
        "text": args.text.strip(),
        "why": (args.why or "").strip(),
        "node": data["cursor"],
    }
    data["dead"].append(item)
    save(data)
    print(f"added {item['id']} @{item['node']}")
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
    p = argparse.ArgumentParser(description="Tree DCI memory dashboard")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init").set_defaults(func=cmd_init)
    sub.add_parser("show").set_defaults(func=cmd_show)

    b = sub.add_parser("branch")
    b.add_argument("action")
    b.set_defaults(func=cmd_branch)

    c = sub.add_parser("checkout")
    c.add_argument("id")
    c.set_defaults(func=cmd_checkout)

    sub.add_parser("done").set_defaults(func=cmd_done)

    f = sub.add_parser("fail")
    f.add_argument("--why", default="empty")
    f.set_defaults(func=cmd_fail)

    cl = sub.add_parser("claim")
    cl.add_argument("text")
    cl.add_argument("--quote", required=True)
    cl.set_defaults(func=cmd_claim)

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
    try:
        args.func(args)
    except KeyError as e:
        print(f"error: unknown node {e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
