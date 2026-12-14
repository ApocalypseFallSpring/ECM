#!/usr/bin/env python3
"""EUM V1m1 + auto-derived Reasoning Graph.

Memory Agent only writes the NL board (+ optional Evidence Request), same as V1m1.
After each update, mem.py *compiles* a reasoning graph as a byproduct:

  - evidence node: always created from --evidence/--locus (collection rounds OK)
  - claim nodes: parsed from ## Current understanding bullets (light surface form)
  - edges: evidence-supports/about->claims; prior-focus -derives-> new claims
  - declines: only if solver note / board signals challenge (heuristic)

show = board + compact 1-hop neighborhood around focus.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

ROOT = Path(__file__).resolve().parent
JSON_PATH = ROOT / "memory.json"
MD_PATH = ROOT / "memory.md"
GRAPH_PATH = ROOT / "graph.json"
QUESTION_PATH = ROOT / "question.txt"
UPDATE_PROMPT_PATH = ROOT / "memory_agent_prompt.txt"
HISTORY_PATH = ROOT / "update_history.jsonl"

EMPTY: Dict[str, Any] = {
    "version": "eum_v1_m1_graph_gate",
    "question": "",
    "understanding_md": "",
    "update_count": 0,
}

EMPTY_GRAPH: Dict[str, Any] = {
    "nodes": {},
    "edges": [],
    "focus": [],
}

DEFAULT_BOARD = """# Evolving Understanding Memory

## Current understanding
- (empty — no evidence integrated yet)

## Evidence notes
- (none)

## Exploration hint
- Start by searching the document for entities, events, or quantities named in the question. After each useful find, call `python3 scratch/mem.py update` with the evidence snippet and a short locus.
"""

MAX_SHOW_NEIGHBORS = 8
MAX_NODE_TEXT = 220
MAX_GRAPH_NODES = 48
MAX_CLAIMS_PER_UPDATE = 2  # keep graph sparse

MEMORY_AGENT_SYSTEM = """You are the Memory Agent. Prefer memory_agent_prompt.txt when present."""

CHALLENGE_RE = re.compile(
    r"\b(conflicts?|contradicts?|declines?|challenges?|revises?|wrong|incorrect|instead|however|but not)\b",
    re.I,
)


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


def load_graph() -> dict:
    if not GRAPH_PATH.exists():
        return json.loads(json.dumps(EMPTY_GRAPH))
    g = json.loads(GRAPH_PATH.read_text(encoding="utf-8"))
    g.setdefault("nodes", {})
    g.setdefault("edges", [])
    g.setdefault("focus", [])
    return g


def save(data: dict, graph: Optional[dict] = None) -> None:
    md = (data.get("understanding_md") or "").strip() or DEFAULT_BOARD
    data["understanding_md"] = md
    data["version"] = EMPTY["version"]
    JSON_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    MD_PATH.write_text(md if md.endswith("\n") else md + "\n", encoding="utf-8")
    if graph is not None:
        prune_graph(graph)
        GRAPH_PATH.write_text(json.dumps(graph, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def get_question(data: dict) -> str:
    if data.get("question"):
        return str(data["question"])
    if QUESTION_PATH.exists():
        return QUESTION_PATH.read_text(encoding="utf-8", errors="ignore").strip()
    return ""


def append_history(record: dict) -> None:
    with HISTORY_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def prune_graph(graph: dict) -> None:
    nodes: Dict[str, Any] = graph.get("nodes") or {}
    if len(nodes) <= MAX_GRAPH_NODES:
        return
    focus = set(graph.get("focus") or [])
    ids = list(nodes.keys())
    keep: List[str] = [i for i in ids if i in focus]
    for i in reversed(ids):
        if i not in keep:
            keep.append(i)
        if len(keep) >= MAX_GRAPH_NODES:
            break
    keep_set = set(keep[:MAX_GRAPH_NODES])
    graph["nodes"] = {k: v for k, v in nodes.items() if k in keep_set}
    graph["edges"] = [
        e
        for e in (graph.get("edges") or [])
        if isinstance(e, dict) and e.get("src") in keep_set and e.get("dst") in keep_set
    ]
    graph["focus"] = [i for i in (graph.get("focus") or []) if i in keep_set][-6:]


def _add_edge(graph: dict, src: str, dst: str, rel: str) -> None:
    edges: List[dict] = graph.setdefault("edges", [])
    key = (src, dst, rel)
    for e in edges:
        if (e.get("src"), e.get("dst"), e.get("rel")) == key:
            return
    edges.append({"src": src, "dst": dst, "rel": rel})


def extract_understanding_bullets(board: str) -> List[str]:
    """Pull short claim-like lines from ## Current understanding."""
    if not board:
        return []
    m = re.search(
        r"##\s*Current understanding\s*\n(.*?)(?=\n##\s|\Z)",
        board,
        flags=re.I | re.S,
    )
    if not m:
        return []
    section = m.group(1)
    bullets: List[str] = []
    for line in section.splitlines():
        line = line.strip()
        if not line:
            continue
        line = re.sub(r"^[-*•]\s+", "", line)
        line = re.sub(r"^\d+[.)]\s+", "", line)
        if line.startswith("(") and "empty" in line.lower():
            continue
        if len(line) < 8:
            continue
        bullets.append(line[:MAX_NODE_TEXT])
        if len(bullets) >= MAX_CLAIMS_PER_UPDATE:
            break
    return bullets


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def find_similar_claim(graph: dict, text: str) -> Optional[str]:
    t = _norm(text)
    if not t:
        return None
    for nid, node in (graph.get("nodes") or {}).items():
        if node.get("type") != "claim":
            continue
        nt = _norm(str(node.get("text") or ""))
        if not nt:
            continue
        if t == nt or t in nt or nt in t:
            return nid
        # soft overlap
        tw, nw = set(t.split()), set(nt.split())
        if len(tw) >= 4 and len(tw & nw) / max(len(tw), 1) >= 0.7:
            return nid
    return None


def compile_graph_from_update(
    graph: dict,
    *,
    update_n: int,
    evidence: str,
    locus: str,
    note: str,
    new_board: str,
    prev_board: str,
) -> Dict[str, Any]:
    """Natural byproduct of an update — no LLM graph-ops."""
    report: Dict[str, Any] = {"evidence": None, "claims": [], "edges": []}
    nodes: Dict[str, Any] = graph.setdefault("nodes", {})
    prev_focus = [i for i in (graph.get("focus") or []) if i in nodes]

    eid = f"E{update_n}"
    nodes[eid] = {
        "type": "evidence",
        "text": evidence.strip()[:MAX_NODE_TEXT],
        "locus": (locus or "")[:120],
    }
    report["evidence"] = eid

    prev_bullets = extract_understanding_bullets(prev_board)
    new_bullets = extract_understanding_bullets(new_board)
    prev_norm = {_norm(b) for b in prev_bullets}
    # Only solver note can mark challenge (board text is too noisy for declines).
    challenge = bool(CHALLENGE_RE.search(note or ""))

    # Prefer changed / new bullets; collection-only if nothing changed
    changed = [b for b in new_bullets if _norm(b) not in prev_norm]
    bullets_for_claims = changed[:MAX_CLAIMS_PER_UPDATE] or (
        [] if new_bullets == prev_bullets else new_bullets[:MAX_CLAIMS_PER_UPDATE]
    )

    claim_ids: List[str] = []
    new_claim_ids: List[str] = []
    for i, bullet in enumerate(bullets_for_claims, start=1):
        existing = find_similar_claim(graph, bullet)
        if existing:
            nodes[existing]["text"] = bullet
            cid = existing
        else:
            cid = f"C{update_n}_{i}" if len(bullets_for_claims) > 1 else f"C{update_n}"
            while cid in nodes and nodes[cid].get("type") != "claim":
                cid = cid + "x"
            nodes[cid] = {"type": "claim", "text": bullet}
            new_claim_ids.append(cid)
        claim_ids.append(cid)
        report["claims"].append(cid)

        if challenge and i == 1:
            rel = "declines"
        elif not bullets_for_claims:
            rel = "about"
        else:
            rel = "supports"
        _add_edge(graph, eid, cid, rel)
        report["edges"].append(f"{eid}-{rel}->{cid}")

        # If this claim's number differs from a prior focus claim number, mark declines.
        new_v = _first_int(bullet)
        if new_v is not None:
            for pf in prev_focus:
                pn = nodes.get(pf) or {}
                if pn.get("type") != "claim":
                    continue
                old_v = _first_int(str(pn.get("text") or ""))
                if old_v is not None and old_v != new_v:
                    _add_edge(graph, cid, pf, "declines")
                    report["edges"].append(f"{cid}-declines->{pf}")

    if not claim_ids:
        # pure collection round: evidence only, optionally about prior focus
        for pf in prev_focus:
            if (nodes.get(pf) or {}).get("type") == "claim":
                _add_edge(graph, eid, pf, "about")
                report["edges"].append(f"{eid}-about->{pf}")
                claim_ids.append(pf)
                break

    # derives: at most from one prior focus claim -> newly minted claims
    prev_claim_focus = next(
        (pf for pf in prev_focus if (nodes.get(pf) or {}).get("type") == "claim"),
        None,
    )
    if prev_claim_focus and new_claim_ids:
        for cid in new_claim_ids[:1]:
            _add_edge(graph, prev_claim_focus, cid, "derives")
            report["edges"].append(f"{prev_claim_focus}-derives->{cid}")

    # light numeric conflict: two focus claims with different integers
    _mark_numeric_conflicts(graph, claim_ids)

    focus = claim_ids[:2] + [eid]
    seen: Set[str] = set()
    graph["focus"] = [x for x in focus if not (x in seen or seen.add(x))][:6]
    return report


def _first_int(text: str) -> Optional[int]:
    m = re.search(r"(?<![#ECec])\b(\d{1,4})\b", text or "")
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def _mark_numeric_conflicts(graph: dict, claim_ids: List[str]) -> None:
    nodes = graph.get("nodes") or {}
    vals: List[Tuple[str, int]] = []
    for cid in claim_ids:
        n = nodes.get(cid) or {}
        if n.get("type") != "claim":
            continue
        v = _first_int(str(n.get("text") or ""))
        if v is not None:
            vals.append((cid, v))
    for i in range(len(vals)):
        for j in range(i + 1, len(vals)):
            a, va = vals[i]
            b, vb = vals[j]
            if va != vb:
                _add_edge(graph, a, b, "declines")


def conflict_status(graph: dict) -> Dict[str, Any]:
    """Soft gate signal: unresolved declines near focus."""
    nodes = graph.get("nodes") or {}
    edges = [e for e in (graph.get("edges") or []) if isinstance(e, dict)]
    focus = [i for i in (graph.get("focus") or []) if i in nodes]
    focus_set = set(focus)
    declines = []
    for e in edges:
        if e.get("rel") != "declines":
            continue
        src, dst = str(e.get("src")), str(e.get("dst"))
        if src in focus_set or dst in focus_set:
            declines.append({"src": src, "dst": dst})
    return {
        "ok": len(declines) == 0,
        "focus": focus,
        "declines": declines[:8],
        "message": (
            "OK — no declines near focus."
            if not declines
            else (
                "UNRESOLVED — declines near focus; gather adjudicating evidence "
                "or revise memory before locking a final answer. "
                + "; ".join(f"{d['src']} declines {d['dst']}" for d in declines[:4])
            )
        ),
    }


def status_line(graph: dict) -> str:
    st = conflict_status(graph)
    n_e = sum(1 for n in (graph.get("nodes") or {}).values() if n.get("type") == "evidence")
    n_c = sum(1 for n in (graph.get("nodes") or {}).values() if n.get("type") == "claim")
    flag = "ok" if st["ok"] else "UNRESOLVED"
    return (
        f"[graph-status:{flag}] evidence={n_e} claims={n_c} focus={','.join(st['focus']) or '-'} "
        f"| {st['message']} (details: python3 scratch/mem.py related)"
    )


def neighborhood_view(graph: dict, max_items: int = MAX_SHOW_NEIGHBORS) -> str:
    nodes: Dict[str, Any] = graph.get("nodes") or {}
    edges: List[dict] = [e for e in (graph.get("edges") or []) if isinstance(e, dict)]
    if not nodes:
        return "(reasoning graph empty)"

    focus = [i for i in (graph.get("focus") or []) if i in nodes]
    if not focus:
        focus = list(nodes.keys())[-3:]

    seeds = list(focus)
    related: List[Tuple[str, str, str]] = []
    seen: Set[str] = set(seeds)
    for e in edges:
        src, dst, rel = str(e.get("src")), str(e.get("dst")), str(e.get("rel"))
        if src in seeds and dst not in seen:
            related.append((dst, rel, src))
            seen.add(dst)
        elif dst in seeds and src not in seen:
            related.append((src, rel, dst))
            seen.add(src)

    lines = ["## Reasoning graph (auto, local)", f"focus: {', '.join(seeds)}"]
    for nid in seeds:
        n = nodes[nid]
        loc = f" @ {n['locus']}" if n.get("locus") else ""
        lines.append(f"- [{nid}|{n.get('type')}] {n.get('text','')}{loc}")
    for nid, rel, peer in related[: max(0, max_items - len(seeds))]:
        n = nodes.get(nid) or {}
        loc = f" @ {n.get('locus')}" if n.get("locus") else ""
        lines.append(f"- ({rel}↔{peer}) [{nid}|{n.get('type')}] {n.get('text','')}{loc}")

    declines = [
        e for e in edges if e.get("rel") == "declines" and (e.get("src") in seen or e.get("dst") in seen)
    ]
    if declines:
        lines.append("nearby declines:")
        for e in declines[:4]:
            lines.append(f"  {e.get('src')} declines {e.get('dst')}")
    return "\n".join(lines)


_EXP_LIB_CACHE: Optional[List[Dict[str, Any]]] = None


def _load_experience_library() -> List[Dict[str, Any]]:
    """Offline experience cards. Empty if unset/missing — Dynamic P_t then uses short base G0 only."""
    global _EXP_LIB_CACHE
    if _EXP_LIB_CACHE is not None:
        return _EXP_LIB_CACHE
    path = Path(
        os.environ.get(
            "EUM_EXP_LIBRARY",
            "/root/autodl-tmp/eum_skills/logs/experience_library_large/experience_library.json",
        )
    )
    if not path.exists():
        _EXP_LIB_CACHE = []
        return _EXP_LIB_CACHE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        _EXP_LIB_CACHE = data if isinstance(data, list) else []
    except Exception:
        _EXP_LIB_CACHE = []
    return _EXP_LIB_CACHE


def _tok(text: str) -> Counter:
    from collections import Counter

    toks = re.findall(r"[a-z0-9_]+", (text or "").lower())
    stop = {
        "the", "a", "an", "and", "or", "to", "of", "in", "on", "for", "is", "are",
        "was", "were", "be", "with", "that", "this", "from", "as", "by", "at",
    }
    return Counter(t for t in toks if t not in stop and len(t) > 2)


def _card_overlap(query: str, card: Dict[str, Any]) -> float:
    import math

    q = _tok(query)
    d = _tok(
        " ".join(
            [
                str(card.get("situation") or ""),
                str(card.get("when_to_apply") or ""),
                " ".join(card.get("keywords") or []),
                str(card.get("family") or ""),
                str(card.get("case_type") or ""),
                str(card.get("guidance_template") or "")[:400],
            ]
        )
    )
    if not q or not d:
        return 0.0
    return sum((q & d).values()) / math.sqrt(sum(q.values()) * sum(d.values()))


def _retrieve_experience_cards(
    question: str, prev_md: str, evidence: str, note: str, k: int = 3
) -> List[Dict[str, Any]]:
    library = _load_experience_library()
    if not library:
        return []
    query = (
        f"{question}\n{(prev_md or '')[:1200]}\n{(evidence or '')[:900]}\n{(note or '')[:400]}"
    )
    ranked = sorted(library, key=lambda c: _card_overlap(query, c), reverse=True)
    # keep only weakly relevant; avoid stuffing unrelated cards into G0_t
    out = []
    for c in ranked[: max(k * 3, k)]:
        score = _card_overlap(query, c)
        if score <= 0:
            continue
        out.append(c)
        if len(out) >= k:
            break
    return out


def _compose_g0_t(base_g0: str, cards: List[Dict[str, Any]]) -> str:
    """Assemble a THIS-UPDATE-ONLY generator prompt from retrieved experiences.

    Not a global distilled mega-G0. Cards are patterns for the current state only.
    """
    if not cards:
        return base_g0.strip() + "\n"
    blocks = []
    for i, c in enumerate(cards, 1):
        blocks.append(
            f"[Past experience {i} | family={c.get('family')} | type={c.get('case_type')}]\n"
            f"When applicable: {c.get('when_to_apply')}\n"
            f"Situation pattern: {c.get('situation')}\n"
            f"Reusable guidance habit:\n{(c.get('guidance_template') or '')[:700]}\n"
        )
    return (
        base_g0.strip()
        + "\n\n## Retrieved experiences for THIS state only\n"
        + "Search already selected the nearest past revision experiences.\n"
        + "Compose guidance that fits the CURRENT state.\n"
        + "Use a retrieved habit only when its 'when applicable' matches this update.\n"
        + "Transfer the comparison habit, not entities, answers, or case IDs.\n"
        + "If none truly match, ignore them and fall back to the base requirements.\n\n"
        + "\n".join(blocks)
        + "\n"
    )


def _deepseek_opener() -> urllib.request.OpenerDirector:
    """Python urllib cannot reach api.deepseek.com directly on this host; Node can.

    Use an explicit HTTPS proxy for Memory Agent calls only (do not inherit
    shell http(s)_proxy, which breaks dci-agent). Override with MEM_HTTPS_PROXY
    / DEEPSEEK_HTTPS_PROXY, or MEM_NO_PROXY=1 for direct.
    """
    if os.environ.get("MEM_NO_PROXY", "").strip().lower() in {"1", "true", "yes", "on"}:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    proxy = (
        os.environ.get("MEM_HTTPS_PROXY")
        or os.environ.get("DEEPSEEK_HTTPS_PROXY")
        or "http://172.29.51.4:12798"
    ).strip()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    )


def _chat_completion(system: str, user: str, *, timeout: int = 90) -> str:
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    base = (
        os.environ.get("DEEPSEEK_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL")
        or "https://api.deepseek.com/v1"
    ).rstrip("/")
    # DeepSeek OpenAI-compatible path is /v1/chat/completions
    if not base.endswith("/v1"):
        base = base + "/v1"
    model = os.environ.get("EUM_MEMORY_MODEL") or os.environ.get("DEEPSEEK_MEMORY_MODEL") or "deepseek-flash"
    if not api_key:
        return ""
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
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with _deepseek_opener().open(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    text = (payload["choices"][0]["message"].get("content") or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _log_pt_trace(row: Dict[str, Any]) -> None:
    try:
        path = ROOT / "pt_trace.jsonl"
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _maybe_dynamic_pt(question: str, prev_md: str, evidence: str, note: str) -> str:
    """Per-update: retrieve similar experiences → compose G0_t → generate P_t.

    Fair online protocol: one-shot, no gold refine. No global distilled mega-G0.
    """
    if os.environ.get("EUM_DYNAMIC_PT", "").strip() not in {"1", "true", "TRUE", "yes", "YES"}:
        return ""
    g0_path = Path(
        os.environ.get("EUM_G0_META", "/root/autodl-tmp/eum_skills/prompts/g0_meta_short.txt")
    )
    if not g0_path.exists():
        g0_path = Path("/root/autodl-tmp/eum_skills/prompts/g0_meta.txt")
    if not g0_path.exists():
        return ""
    base_g0 = g0_path.read_text(encoding="utf-8")
    k = int(os.environ.get("EUM_EXP_TOPK", "3") or "3")
    cards = _retrieve_experience_cards(question, prev_md, evidence, note, k=k)
    g0_t = _compose_g0_t(base_g0, cards)
    user = (
        f"STATE S_t\n\nQUESTION:\n{question or '(unknown)'}\n\n"
        f"OLD MEMORY:\n{(prev_md or '')[:3500]}\n\n"
        f"NEW EVIDENCE:\n{(evidence or '').strip()}\n\n"
        f"SOLVER NOTE:\n{(note or '').strip()}\n\n"
        "Using the THIS-state G0 above (including any retrieved experiences that apply), "
        "generate P_t now."
    )
    try:
        text = _chat_completion(g0_t, user, timeout=90)
    except Exception:
        text = ""
    _log_pt_trace(
        {
            "retrieved_ids": [c.get("id") for c in cards],
            "retrieved_families": [c.get("family") for c in cards],
            "g0_t_chars": len(g0_t),
            "p_t_chars": len(text or ""),
            "evidence_head": (evidence or "")[:160],
            "note_head": (note or "")[:120],
        }
    )
    return text


def call_memory_agent(question: str, prev_md: str, evidence: str, locus: str, note: str) -> str:
    """Pure V1m1 board update — no graph-ops requested."""
    _load_env_files()
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    base = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
    model = os.environ.get("EUM_MEMORY_MODEL") or os.environ.get("DEEPSEEK_MEMORY_MODEL") or "deepseek-flash"
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY missing for Memory Agent update")

    system = MEMORY_AGENT_SYSTEM
    if UPDATE_PROMPT_PATH.exists():
        system = UPDATE_PROMPT_PATH.read_text(encoding="utf-8")

    p_t = _maybe_dynamic_pt(question, prev_md, evidence, note)
    if p_t:
        system = (
            system.rstrip()
            + "\n\n## Binding guidance for THIS Memory Update only\n"
            + "Follow the state-specific guidance below.\n"
            + "Answer its comparison questions, then choose KEEP, DUAL, or REVISE where relevant.\n"
            + "Do not invent document facts beyond NEW EVIDENCE.\n"
        )

    guidance_block = (
        f"THIS-UPDATE REVISION GUIDANCE P_t:\n{p_t.strip()}\n\n" if p_t else ""
    )
    user = (
        f"QUESTION:\n{question or '(unknown)'}\n\n"
        f"PREVIOUS MEMORY BOARD:\n{prev_md.strip() or '(empty)'}\n\n"
        f"NEW EVIDENCE:\n{evidence.strip()}\n\n"
        f"LOCUS (document location hint):\n{(locus or '(not provided)').strip()}\n\n"
        f"SOLVER INTERPRETATION (optional, not authoritative):\n{(note or '(none)').strip()}\n\n"
        f"{guidance_block}"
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
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with _deepseek_opener().open(req, timeout=120) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    text = (payload["choices"][0]["message"].get("content") or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    if "# Evolving" not in text and "## Current understanding" not in text:
        if "## Exploration hint" not in text:
            text += (
                "\n\n## Exploration hint\n"
                "- Continue gathering evidence relevant to unresolved parts of the understanding.\n"
            )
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
    add += [
        "",
        "## Exploration hint",
        "- Re-read the appended evidence in context and integrate it into the overall understanding on the next update.",
    ]
    if "## Exploration hint" in prev:
        prev = prev.split("## Exploration hint")[0].rstrip()
    return prev + "\n" + "\n".join(add) + "\n"


def cmd_init(_: argparse.Namespace) -> None:
    data = json.loads(json.dumps(EMPTY))
    graph = json.loads(json.dumps(EMPTY_GRAPH))
    if QUESTION_PATH.exists():
        data["question"] = QUESTION_PATH.read_text(encoding="utf-8", errors="ignore").strip()
    data["understanding_md"] = DEFAULT_BOARD
    save(data, graph)
    cmd_show(_)


def _maybe_print_epm_v2_brief() -> None:
    """If silent EPM v2b is maintained, append its brief only on show (not each tool turn)."""
    cwd = Path.cwd()
    dual = (
        os.environ.get("EUM_EPM_DUAL_SHOW", "").strip().lower() in {"1", "true", "yes"}
        or (cwd / ".eum_epm_dual_show").exists()
        or (cwd / "scratch" / ".eum_epm_dual_show").exists()
    )
    if not dual:
        return
    v2_on = (
        os.environ.get("EPM_V2", "").strip().lower() in {"1", "true", "yes"}
        or (cwd / ".epm_v2").exists()
        or (cwd / "memory" / ".epm_v2").exists()
    )
    if not v2_on:
        return
    if not (cwd / "memory" / "episodes.json").exists():
        print("\n---\n[EPM v2b board] (empty — no episodes yet)\n")
        return
    epm_dir = Path("/root/autodl-tmp/scripts/epm_v2")
    try:
        import sys as _sys

        if str(epm_dir) not in _sys.path:
            _sys.path.insert(0, str(epm_dir))
        from store import MemoryStore
        from reasoning_models import render_dual_show_brief

        q = ""
        if QUESTION_PATH.exists():
            q = QUESTION_PATH.read_text(encoding="utf-8", errors="ignore").strip()
        data_q = get_question(load())
        q = q or data_q
        mem = MemoryStore(cwd, question=q)
        # Deterministic compact brief (no LLM summarize): inventory + top boards + char cap.
        brief = render_dual_show_brief(mem).strip()
        if brief:
            print(
                "\n---\n[EPM board — compact show view; full multi-episode boards kept in memory/]"
            )
            print(brief)
            print(
                f"\n(IR: {len(mem.episodes)} episode boards, {len(mem.operations)} ops; "
                f"full: `python3 mem_cli.py brief`; "
                f"expand: `python3 mem_cli.py expand <E#> --unread 500`; "
                f"hits: `python3 mem_cli.py hits <E#>`)\n"
            )
    except Exception as exc:  # noqa: BLE001
        print(f"\n---\n[EPM board unavailable: {type(exc).__name__}: {exc}]\n")


def _traj_enabled(cwd: Path) -> bool:
    """Surface git-like traj on mem show/update when Result Workspace traj exists."""
    flag = os.environ.get("TRAJ_ON_MEM", "1").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return False
    if (cwd / "workspace" / "traj.json").exists():
        return True
    if (cwd / ".result_workspace").exists() or (
        cwd / "workspace" / ".result_workspace"
    ).exists():
        return True
    if os.environ.get("RESULT_WORKSPACE", "").strip().lower() in {"1", "true", "yes"}:
        return True
    return False


def _load_traj(cwd: Path) -> Optional[Dict[str, Any]]:
    for p in (cwd / "workspace" / "traj.json", cwd / "traj.json"):
        if not p.exists():
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
        return d if isinstance(d, dict) else None
    # fallback: rebuild-lite from S1.json commits if traj sidecar missing
    s1 = cwd / "workspace" / "results" / "S1.json"
    if s1.exists():
        try:
            d = json.loads(s1.read_text(encoding="utf-8"))
        except Exception:
            return None
        if d.get("commits"):
            return {
                "HEAD": d.get("head") or "main",
                "branches": d.get("branches") or {},
                "commits": d.get("commits") or {},
                "n_commits": d.get("n_commits") or len(d.get("commits") or {}),
                "n_branches": d.get("n_branches") or len(d.get("branches") or {}),
            }
    return None


def _traj_hint(traj: Dict[str, Any]) -> str:
    """Actionable one-liner (like a soft Evidence request), not a count/answer."""
    branches = traj.get("branches") or {}
    commits = traj.get("commits") or {}
    if not commits:
        return ""
    if len(branches) >= 2:
        parts = []
        for name, meta in list(branches.items())[:3]:
            tip = (meta or {}).get("tip") or ""
            c = commits.get(tip) or {}
            pat = (c.get("pattern") or tip or "")[:36]
            parts.append(f"{name}:{pat}")
        return (
            "Multiple search branches — before finalizing, make sure the board covers each tip's "
            f"angle ({'; '.join(parts)}). Optional detail: python3 workspace_cli.py traj branches"
        )
    head = traj.get("HEAD") or "main"
    tip = (branches.get(head) or {}).get("tip") or ""
    c = commits.get(tip) or {}
    if len(commits) <= 1:
        return (
            "Traj has only one useful commit so far — after the next productive search/read, "
            "call mem.py update so understanding stays tied to new loci."
        )
    # thin tip: no new regions on latest commit
    if c and not (c.get("new_regions") or []):
        return (
            f"HEAD tip {tip} added no new loci — try a different keyword/window, then update. "
            "Optional: python3 workspace_cli.py traj show " + str(tip)
        )
    return ""


def _traj_force_review() -> bool:
    return os.environ.get("TRAJ_FORCE_REVIEW", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def format_traj_review_for_mem(traj: Optional[Dict[str, Any]], limit: int = 8) -> str:
    """Forced pre-step review: recent commits / covered patterns (no CLI needed)."""
    if not traj:
        return (
            "[traj-review] no useful commits yet — after the next productive "
            "search/read, call mem.py update.\n"
            "[traj-next] Pick one concrete keyword/window for the question; then update."
        )
    commits = traj.get("commits") or {}
    branches = traj.get("branches") or {}
    if not commits:
        return (
            "[traj-review] no useful commits yet — after the next productive "
            "search/read, call mem.py update.\n"
            "[traj-next] Pick one concrete keyword/window for the question; then update."
        )
    head = traj.get("HEAD") or "main"
    tip = (branches.get(head) or {}).get("tip") or ""
    ordered: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    cur = tip
    while cur and cur not in seen and len(ordered) < max(1, limit):
        seen.add(cur)
        c = commits.get(cur)
        if not isinstance(c, dict):
            break
        ordered.append(c)
        parents = c.get("parents") or []
        cur = parents[0] if parents else ""
    # if tip missing, fall back to sorted commit ids
    if not ordered:
        for cid in sorted(commits.keys(), key=lambda x: (len(x), x))[-limit:]:
            c = commits.get(cid)
            if isinstance(c, dict):
                ordered.append(c)
        ordered.reverse()
    lines = [
        "[traj-review] BEFORE next search/script — covered angles "
        "(do not blindly repeat these patterns):"
    ]
    for i, c in enumerate(ordered):
        cid = c.get("commit_id") or "?"
        rel = c.get("relation") or "?"
        pat = (c.get("pattern") or "")[:48]
        n_new = len(c.get("new_regions") or [])
        head_mark = " ←HEAD" if i == 0 else ""
        lines.append(f"  {cid} {rel} pat={pat!r} +{n_new} loci{head_mark}")
    covered = [
        (c.get("pattern") or "").strip()
        for c in ordered
        if (c.get("pattern") or "").strip()
    ]
    if covered:
        lines.append(
            "[traj-next] Prefer a keyword/window NOT in: "
            + " | ".join(repr(p[:40]) for p in covered[:5])
            + "; then mem.py update."
        )
    else:
        lines.append("[traj-next] Prefer a new angle, then mem.py update.")
    return "\n".join(lines)


def format_traj_for_mem(traj: Optional[Dict[str, Any]]) -> str:
    """Compact traj surface for mem show (board stays primary)."""
    if not traj:
        return ""
    commits = traj.get("commits") or {}
    branches = traj.get("branches") or {}
    if not commits and not branches:
        return ""
    head = traj.get("HEAD") or "main"
    tips = []
    for name, meta in sorted(branches.items(), key=lambda kv: (kv[0] != head, kv[0])):
        tip = (meta or {}).get("tip") or ""
        c = commits.get(tip) or {}
        mark = "*" if name == head else " "
        pat = (c.get("pattern") or "")[:40]
        rel = c.get("relation") or "?"
        tips.append(f"{mark}{name}→{tip}/{rel} pat={pat!r}")
    head_line = (
        f"[traj-status] HEAD={head} commits={len(commits)} branches={len(branches)} | "
        + "; ".join(tips[:4])
        + (f" (+{len(tips) - 4} more)" if len(tips) > 4 else "")
        + " | detail: python3 workspace_cli.py traj log|show <C#>"
    )
    lines = [head_line]
    hint = _traj_hint(traj)
    if hint:
        lines.append(f"[traj-hint] {hint}")
    if _traj_force_review():
        review = format_traj_review_for_mem(traj)
        if review:
            lines.append(review)
    return "\n".join(lines)


def _maybe_print_traj_surface() -> None:
    cwd = Path.cwd()
    if not _traj_enabled(cwd):
        return
    traj = _load_traj(cwd)
    block = format_traj_for_mem(traj)
    if not block.strip() and _traj_force_review():
        block = format_traj_review_for_mem(traj)
    if block.strip():
        print(block)
        print()


def cmd_show(_: argparse.Namespace) -> None:
    data = load()
    graph = load_graph()
    if not MD_PATH.exists():
        save(data, graph)
    # Board primary; graph + traj as compact status (use related / traj CLI for detail).
    print(MD_PATH.read_text(encoding="utf-8"), end="")
    print("\n---\n" + status_line(graph) + "\n")
    _maybe_print_traj_surface()
    _maybe_print_epm_v2_brief()


def cmd_related(_: argparse.Namespace) -> None:
    graph = load_graph()
    print(neighborhood_view(graph))
    print()
    print(status_line(graph))


def _maybe_print_ir_snapshot() -> None:
    """Optional silent-IR utilization: append observed candidates after check.

    Does not revise the NL board, does not add unresolved gates, does not answer.
    Enabled by EUM_IR_SNAPSHOT=1 or cwd/.eum_ir_snapshot.
    """
    try:
        util = Path("/root/autodl-tmp/scripts/eum_ir_util")
        if str(util) not in sys.path:
            sys.path.insert(0, str(util))
        from snapshot import render_ir_snapshot, snapshot_enabled
    except Exception:
        return
    # cwd is corpus root when Solver runs `python3 scratch/mem.py check`
    cwd = Path.cwd()
    if not snapshot_enabled(cwd):
        return
    data = load()
    q = get_question(data)
    # No question-type gate: if IR has compact candidates, always append.
    text = render_ir_snapshot(question=q, cwd=cwd)
    if text.strip():
        print(text)


def cmd_check(_: argparse.Namespace) -> None:
    """Soft final-answer gate: print status; exit 2 if unresolved declines."""
    st = conflict_status(load_graph())
    print(st["message"])
    if st["declines"]:
        for d in st["declines"]:
            print(f"- {d['src']} declines {d['dst']}")
        print("Suggestion: python3 scratch/mem.py related  then seek evidence / update memory.")
        # Still surface IR snapshot if enabled — does not change exit code / gate.
        _maybe_print_ir_snapshot()
        sys.exit(2)
    print("Safe to finalize from a graph-conflict perspective (still verify against document).")
    _maybe_print_ir_snapshot()


def cmd_set_question(args: argparse.Namespace) -> None:
    data = load()
    graph = load_graph()
    q = args.text.strip()
    data["question"] = q
    QUESTION_PATH.write_text(q + "\n", encoding="utf-8")
    if not (data.get("understanding_md") or "").strip():
        data["understanding_md"] = DEFAULT_BOARD
    save(data, graph)
    print("question set")
    cmd_show(args)


def cmd_update(args: argparse.Namespace) -> None:
    data = load()
    graph = load_graph()
    evidence = (args.evidence or "").strip()
    if not evidence:
        print("error: --evidence is required", file=sys.stderr)
        sys.exit(2)
    locus = (args.locus or "").strip()
    note = (args.note or "").strip()
    question = get_question(data)
    prev = (data.get("understanding_md") or "").strip() or DEFAULT_BOARD
    n = int(data.get("update_count") or 0) + 1

    err: Optional[str] = None
    try:
        new_md = call_memory_agent(question, prev, evidence, locus, note)
    except Exception as e:  # noqa: BLE001
        err = str(e)
        new_md = fallback_board(prev, evidence, locus, note)

    # Pass B (optional): IR utilization view → rewrite ## Evidence request only.
    # Never revises Current understanding / Evidence notes / Exploration hint bodies.
    pass_b_meta: Dict[str, Any] = {"applied": False}
    try:
        util = Path("/root/autodl-tmp/scripts/eum_ir_util")
        if str(util) not in sys.path:
            sys.path.insert(0, str(util))
        from evidence_request_pass_b import pass_b_enabled, run_pass_b

        if pass_b_enabled(Path.cwd()):
            new_md, pass_b_meta = run_pass_b(Path.cwd(), question, new_md)
    except Exception as e:  # noqa: BLE001
        pass_b_meta = {"applied": False, "error": f"{type(e).__name__}: {e}"}

    report = compile_graph_from_update(
        graph,
        update_n=n,
        evidence=evidence,
        locus=locus,
        note=note,
        new_board=new_md,
        prev_board=prev,
    )

    data["understanding_md"] = new_md
    data["update_count"] = n
    if question and not data.get("question"):
        data["question"] = question
    save(data, graph)
    append_history(
        {
            "update_count": n,
            "locus": locus,
            "evidence": evidence[:2000],
            "note": note[:1000],
            "error": err,
            "board_chars": len(new_md),
            "graph_compile": report,
            "pass_b": pass_b_meta,
        }
    )
    if err:
        print(f"[memory-agent] fallback used: {err}", file=sys.stderr)
    else:
        pb = ""
        if pass_b_meta.get("applied"):
            pb = ", pass_b=OMIT" if pass_b_meta.get("omitted") else ", pass_b=request"
        elif pass_b_meta.get("error") and pass_b_meta.get("error") != "disabled":
            pb = f", pass_b_err={pass_b_meta.get('error')}"
        print(
            f"[memory-agent] updated (n={n}, graph E={report.get('evidence')}, "
            f"C={len(report.get('claims') or [])}, edges={len(report.get('edges') or [])}"
            f"{pb})"
        )
    cmd_show(args)


def cmd_graph(_: argparse.Namespace) -> None:
    print(json.dumps(load_graph(), ensure_ascii=False, indent=2))


def main() -> None:
    p = argparse.ArgumentParser(description="EUM V1m1 + auto graph + soft gate")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init").set_defaults(func=cmd_init)
    sub.add_parser("show").set_defaults(func=cmd_show)
    sub.add_parser("related").set_defaults(func=cmd_related)
    sub.add_parser("check").set_defaults(func=cmd_check)
    sub.add_parser("graph").set_defaults(func=cmd_graph)

    sq = sub.add_parser("set-question")
    sq.add_argument("text")
    sq.set_defaults(func=cmd_set_question)

    u = sub.add_parser("update")
    u.add_argument("--evidence", required=True)
    u.add_argument("--locus", default="")
    u.add_argument("--note", default="")
    u.set_defaults(func=cmd_update)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
