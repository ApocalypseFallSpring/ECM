#!/usr/bin/env python3
"""EUM v1m1 + Result Workspace delta (no dual-show / PassB / EPM NL board).

Focused on fair-200 enumeration+count ids.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path("${PROJECT_ROOT}")
DCI = ROOT / "agent-runtime"
DATA = Path(
    os.environ.get(
        "RW_DATA",
        str(ROOT / "LooGLE/data/longdep_qa.jsonl"),
    )
)
OUT = Path(
    os.environ.get(
        "RW_OUT",
        str(DCI / "outputs/loogle200_eum_result_workspace_v1"),
    )
)
MEM_PY = DCI / "scripts/memory_eum_m1/mem.py"
MEM_AGENT_PROMPT = DCI / "prompts/memory_agent_eum_m1.txt"
_DEFAULT_SOLVER = DCI / "prompts/loogle_doc_memory_eum_m1.txt"
_UNIFIED_SOLVER = DCI / "prompts/loogle_doc_memory_eum_rw_l012.txt"
SOLVER_PROMPT = Path(
    os.environ.get(
        "RW_SOLVER_PROMPT",
        str(
            _UNIFIED_SOLVER
            if os.environ.get("RW_UNIFIED", "").strip().lower()
            in {"1", "true", "yes", "on"}
            else _DEFAULT_SOLVER
        ),
    )
)
EPM_V2 = ROOT / "scripts/epm_v2"
RW_DIR = ROOT / "scripts/result_workspace"
WORKERS = int(os.environ.get("RW_WORKERS", "8"))
MAX_TURNS = int(os.environ.get("RW_MAX_TURNS", "14"))
TIMEOUT = int(os.environ.get("RW_TIMEOUT", "900"))
IDS_FILE = Path(
    os.environ.get(
        "RW_IDS_FILE",
        str(RW_DIR / "ids_enum_count_200.txt"),
    )
)
# Ablation: full (EUM+RW) | board (EUM only) | workspace (RW only)
ABLATION = os.environ.get("RW_ABLATION", "full").strip().lower()
if ABLATION not in {"full", "board", "workspace"}:
    raise SystemExit(f"RW_ABLATION must be full|board|workspace, got {ABLATION!r}")
_USE_BOARD = ABLATION in {"full", "board"}
_USE_RW = ABLATION in {"full", "workspace"}
_BOARD_PROMPT = DCI / "prompts/loogle_doc_memory_board_only.txt"
_WS_PROMPT = DCI / "prompts/loogle_doc_memory_workspace_only.txt"
if ABLATION == "board":
    SOLVER_PROMPT = Path(os.environ.get("RW_SOLVER_PROMPT", str(_BOARD_PROMPT)))
elif ABLATION == "workspace":
    SOLVER_PROMPT = Path(os.environ.get("RW_SOLVER_PROMPT", str(_WS_PROMPT)))
# else keep SOLVER_PROMPT from above (full / unified)

_FORCE_ENV_KEYS = {
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_BASE_URL",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
}

ENV = os.environ.copy()
for env_file in (ROOT / "verified_reading/.env", DCI / ".env"):
    if not env_file.exists():
        continue
    for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k in _FORCE_ENV_KEYS:
            # KEEP_SHELL_LLM_ENV=1: allow queue/tmux to override .env for backbone swaps
            if os.environ.get("KEEP_SHELL_LLM_ENV", "").strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }:
                ENV.setdefault(k, v)
            else:
                ENV[k] = v
        else:
            ENV.setdefault(k, v)
if not ENV.get("DEEPSEEK_API_KEY") or ENV["DEEPSEEK_API_KEY"].endswith("_KEY"):
    raise SystemExit("DEEPSEEK_API_KEY missing/placeholder")

_UNIFIED = os.environ.get("RW_UNIFIED", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
if _USE_RW:
    ENV["EPM_ENABLE"] = "1"
    ENV["EPM_SILENT_IR"] = "1"  # no Exploration Memory NL nudge
    ENV["RESULT_WORKSPACE"] = "1"
    ENV["RW_STATUS"] = os.environ.get("RW_STATUS", "1").strip() or "1"
    ENV["RW_WARN"] = (
        os.environ.get("RW_WARN", "0" if _UNIFIED else "1").strip()
        or ("0" if _UNIFIED else "1")
    )
else:
    for k in (
        "EPM_ENABLE",
        "EPM_SILENT_IR",
        "RESULT_WORKSPACE",
        "RW_STATUS",
        "RW_WARN",
    ):
        ENV.pop(k, None)
# Surface traj on mem.py show/update only when both board+RW (full unified keeps off).
ENV["TRAJ_ON_MEM"] = (
    os.environ.get(
        "TRAJ_ON_MEM",
        "0" if (_UNIFIED or not _USE_BOARD or not _USE_RW) else "1",
    ).strip()
    or ("0" if (_UNIFIED or not _USE_BOARD or not _USE_RW) else "1")
)
ENV["TRAJ_FORCE_REVIEW"] = os.environ.get("TRAJ_FORCE_REVIEW", "0").strip() or "0"
ENV.pop("RW_RECONCILE", None)  # deprecated forced-usage ritual
ENV.pop("EPM_V2", None)  # no NL reasoning board
ENV.pop("EPM_STEP_IR", None)
ENV.pop("EPM_V3", None)
ENV.pop("EUM_EPM_DUAL_SHOW", None)
ENV.pop("EUM_IR_REQUEST", None)
ENV.pop("EUM_IR_SNAPSHOT", None)
ENV.pop("EPM_EMPTY_ARGS_BOARD", None)
ENV.setdefault("PI_CODING_AGENT_DIR", str(DCI / "pi-mono/.pi/agent"))
_node = ROOT / "node-v20.19.5-linux-x64/bin"
if _node.exists():
    ENV["PATH"] = f"{_node}:{ENV.get('PATH', '')}"


def load_ids() -> list[str]:
    ids_env = os.environ.get("RW_IDS", "").strip()
    if ids_env:
        return [x.strip() for x in ids_env.split(",") if x.strip()]
    return [
        x.strip()
        for x in IDS_FILE.read_text(encoding="utf-8").splitlines()
        if x.strip() and not x.strip().startswith("#")
    ]


def load_by_ids(ids: list[str]) -> list[dict]:
    want = set(ids)
    rows = []
    with DATA.open(encoding="utf-8") as f:
        for line in f:
            o = json.loads(line)
            if o["id"] not in want:
                continue
            rows.append(
                {
                    "id": o["id"],
                    "question": o["question"],
                    "gold": o.get("answer") or o.get("gold") or "",
                    "context": o.get("context") or "",
                }
            )
    order = {sid: i for i, sid in enumerate(ids)}
    rows.sort(key=lambda r: order.get(r["id"], 10**9))
    return rows


def find_doc(sid: str, context: str, dest: Path) -> None:
    for base in (
        DCI / "outputs/loogle1101_eum_ir_request_v1/corpus",
        DCI / "outputs/loogle200_eum_result_workspace_full_v1/corpus",
        DCI / "outputs/loogle200_eum_check_snapshot_v1/corpus",
        DCI / "outputs/loogle200_eum_ir_request_v1/corpus",
        DCI / "outputs/loogle1101_cmp_epm_v2b/corpus",
        DCI / "outputs/loogle200_cmp_epm_v2b/corpus",
    ):
        src = base / sid / "document.txt"
        if src.exists() and src.stat().st_size > 0:
            shutil.copy2(src, dest)
            return
    dest.write_text(context or "", encoding="utf-8")


def seed_corpus(row: dict) -> Path:
    cdir = OUT / "corpus" / row["id"]
    cdir.mkdir(parents=True, exist_ok=True)
    find_doc(row["id"], row["context"], cdir / "document.txt")
    (cdir / "question.txt").write_text(row["question"].strip() + "\n", encoding="utf-8")

    if _USE_RW:
        (cdir / ".epm_enable").write_text("1\n", encoding="utf-8")
        (cdir / ".epm_silent_ir").write_text("1\n", encoding="utf-8")
        (cdir / ".result_workspace").write_text("1\n", encoding="utf-8")
        (cdir / "workspace").mkdir(exist_ok=True)
        (cdir / "workspace" / ".result_workspace").write_text("1\n", encoding="utf-8")
    else:
        for marker in (
            ".epm_enable",
            ".epm_silent_ir",
            ".result_workspace",
        ):
            p = cdir / marker
            if p.exists():
                p.unlink()

    for bad in (
        ".epm_v2",
        ".epm_step_ir",
        ".epm_v3",
        ".epm_v3b",
        ".epm_empty_args_board",
        ".eum_epm_dual_show",
        ".eum_ir_request",
        ".eum_ir_snapshot",
    ):
        p = cdir / bad
        if p.exists():
            p.unlink()

    if _USE_RW:
        for name in (
            "mem_cli.py",
            "store.py",
            "models.py",
            "update.py",
            "nudge.py",
            "hook.py",
            "parse.py",
            "anchors.py",
            "transition.py",
            "__init__.py",
        ):
            src = EPM_V2 / name
            if src.exists():
                shutil.copy2(src, cdir / name)
        for name in ("workspace.py", "workspace_cli.py", "hook.py"):
            src = RW_DIR / name
            if src.exists():
                shutil.copy2(src, cdir / name)
    return cdir


def seed_memory(cdir: Path, question: str) -> None:
    scratch = cdir / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    shutil.copy2(MEM_PY, scratch / "mem.py")
    shutil.copy2(MEM_AGENT_PROMPT, scratch / "memory_agent_prompt.txt")
    (scratch / "question.txt").write_text(question.strip() + "\n", encoding="utf-8")
    for marker in (
        ".eum_epm_dual_show",
        ".eum_ir_request",
        ".eum_ir_snapshot",
    ):
        p = scratch / marker
        if p.exists():
            p.unlink()
    for args in (["init"], ["set-question", question.strip()]):
        subprocess.run(
            ["python3", str(scratch / "mem.py"), *args],
            cwd=str(cdir),
            check=True,
            capture_output=True,
            text=True,
            env=ENV,
        )


def has_final(sid: str) -> bool:
    f = OUT / sid / "run" / "final.txt"
    return f.exists() and bool(f.read_text(encoding="utf-8", errors="replace").strip())


def run_one(row: dict) -> tuple[str, int, float, str]:
    t0 = time.time()
    sid = row["id"]
    qdir = OUT / sid
    qdir.mkdir(parents=True, exist_ok=True)
    (qdir / "meta.json").write_text(
        json.dumps(
            {
                "id": sid,
                "question": row["question"],
                "gold": row["gold"],
                "arm": os.environ.get(
                    "RW_ARM",
                    {
                        "full": "eum_v1m1_result_workspace_v1",
                        "board": "eum_v1m1_board_only",
                        "workspace": "rw_workspace_only",
                    }[ABLATION],
                ),
                "ablation": ABLATION,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (qdir / "gold.json").write_text(
        json.dumps(
            {"id": sid, "question": row["question"], "gold": row["gold"]},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    if has_final(sid) and os.environ.get("RW_FORCE", "").strip() not in {"1", "true"}:
        return sid, 0, time.time() - t0, "skip"

    cdir = seed_corpus(row)
    force_rev = ENV.get("TRAJ_FORCE_REVIEW", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    unified = os.environ.get("RW_UNIFIED", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if ABLATION == "workspace":
        qtext = (
            row["question"].strip()
            + "\n\n---\nExternal module (call yourself):\n"
            + "1) Result Workspace L0/L1/L2 (data layer — NO EUM board):\n"
            + "   Auto-compiles useful searches into workspace/traj.json + results/S1.json.\n"
            + "   Inspect: `python3 workspace_cli.py digest S1` "
            "(also traj log | instances S1).\n"
            + "   Before final: run digest once; ground answer in locus/quote, "
            "never from n_commits/n_instances.\n"
        )
    elif ABLATION == "board":
        seed_memory(cdir, row["question"])
        mem_preview = (cdir / "scratch" / "memory.md").read_text(encoding="utf-8")
        qtext = (
            row["question"].strip()
            + "\n\n---\nExternal module (call yourself):\n"
            + "1) EUM understanding (memory board — NO Result Workspace):\n"
            + "   `python3 scratch/mem.py show|update|check`\n\n"
            + mem_preview
        )
    else:
        seed_memory(cdir, row["question"])
        mem_preview = (cdir / "scratch" / "memory.md").read_text(encoding="utf-8")
        if force_rev:
            rw_block = (
                "2) Result Workspace (execution traj — NOT the answer).\n"
                "   Auto-compiles useful searches into a git-like tree "
                "(`workspace/traj.json`).\n"
                "   After `mem.py show|update` and after useful searches you will see "
                "`[traj-review]` + `[traj-next]` listing covered patterns.\n"
                "   BEFORE each next grep/read/script: re-read that block; do not "
                "blindly repeat listed patterns; prefer the `[traj-next]` angle, "
                "then `mem.py update`.\n"
                "   Board stays primary for semantics. Optional detail: "
                "`python3 workspace_cli.py traj log|show <C#>`.\n"
                "`n_commits` / instance counts are NOT the answer.\n"
            )
        elif unified:
            rw_block = (
                "2) Result Workspace L0/L1/L2 (same stack as ALFWorld — data layer only).\n"
                "   Auto-compiles each useful search/read into "
                "`workspace/traj.json` + `workspace/results/S1.json`:\n"
                "   - L0: traj commits/branches (useful steps only)\n"
                "   - L1: loci G* (source spans)\n"
                "   - L2: instances I* (heuristic clusters; NOT the answer count)\n"
                "   `[RW]` footer may appear after useful searches.\n"
                "   Inspect: `python3 workspace_cli.py digest S1` "
                "(also: traj log | instances S1).\n"
                "   Before final: run digest once; answer from board + locus/quote, "
                "never from n_commits/n_instances.\n"
            )
        else:
            rw_block = (
                "2) Result Workspace (optional data layer — NOT understanding memory).\n"
                "   Auto-compiles useful search/tool steps into a git-like execution tree "
                "(`workspace/traj.json` + `workspace/results/S1.json`):\n"
                "   - commits C*: useful steps only (success + new info); empty/duplicate dropped\n"
                "   - branches: parallel investigation lines (tips); MERGE when lines join\n"
                "   - L1 loci G* / L2 instances I*: source inventory under those steps "
                "(heuristic; NOT the answer count)\n"
                "   Traj is also surfaced on `mem.py show|update` as `[traj-status]/[traj-hint]` "
                "(board stays primary). `[RW] traj ...` may appear after useful searches.\n"
                "   Deeper inspect when useful:\n"
                "   `python3 workspace_cli.py traj branches` | `traj log` | `traj show C3`\n"
                "   Also: `digest S1` | `instances S1` | `regions S1` | `export S1`\n"
                "Use (1) for semantic understanding (and traj tips on show). "
                "`n_commits` / `n_instances` / export counts are NOT the answer.\n"
            )
        qtext = (
            row["question"].strip()
            + "\n\n---\nTwo external modules (call them yourself):\n"
            + "1) EUM understanding (memory board — primary for semantics):\n"
            + "   `python3 scratch/mem.py show|update|check`\n"
            + rw_block
            + "\n"
            + mem_preview
        )
    qfile = qdir / "question_with_memory.txt"
    qfile.write_text(qtext, encoding="utf-8")
    (qdir / "question.txt").write_text(row["question"].strip() + "\n", encoding="utf-8")

    run_dir = qdir / "run"
    # Always start clean: leftover non-empty run/ (killed workers) makes
    # dci-agent-lite refuse without --resume and yield empty_final in ~3s.
    if run_dir.exists():
        shutil.rmtree(run_dir, ignore_errors=True)
    # If rmtree raced with a zombie writer, retry once.
    if run_dir.exists():
        time.sleep(0.5)
        shutil.rmtree(run_dir, ignore_errors=True)

    dci_bin = DCI / ".venv/bin/dci-agent-lite"
    cmd = [
        str(dci_bin) if dci_bin.exists() else "dci-agent-lite",
        "--provider",
        os.environ.get("DCI_PROVIDER", "deepseek"),
        "--model",
        os.environ.get(
            "DCI_MODEL", os.environ.get("LLM_MODEL", "deepseek-flash")
        ),
        "--cwd",
        str(cdir),
        "--agent-dir",
        str(DCI / "pi-mono/.pi/agent"),
        "--tools",
        "read,bash,write,edit,grep,find,ls",
        "--max-turns",
        str(MAX_TURNS),
        "--insist",
        "--append-system-prompt-file",
        str(SOLVER_PROMPT),
        "--question-file",
        str(qfile),
        "--output-dir",
        str(run_dir),
    ]
    log = qdir / "dci.log"
    code = -1
    with log.open("w", encoding="utf-8") as f:
        try:
            p = subprocess.run(
                cmd,
                cwd=str(DCI),
                env=ENV,
                stdout=f,
                stderr=subprocess.STDOUT,
                timeout=TIMEOUT,
            )
            code = p.returncode
        except subprocess.TimeoutExpired:
            f.write(f"\n[result_workspace] TIMEOUT after {TIMEOUT}s\n")
            code = -9

    for src_name, dst_name in (
        ("memory.md", "memory_final.md"),
        ("memory.json", "memory_final.json"),
        ("update_history.jsonl", "update_history.jsonl"),
        ("graph.json", "graph_final.json"),
    ):
        src = cdir / "scratch" / src_name
        if src.exists():
            shutil.copy2(src, qdir / dst_name)

    if (cdir / "memory").exists():
        ir_dst = qdir / "memory_ir"
        if ir_dst.exists():
            shutil.rmtree(ir_dst, ignore_errors=True)
        shutil.copytree(cdir / "memory", ir_dst)
    if (cdir / "workspace").exists():
        ws_dst = qdir / "workspace"
        if ws_dst.exists():
            shutil.rmtree(ws_dst, ignore_errors=True)
        shutil.copytree(cdir / "workspace", ws_dst)

    ans = ""
    fp = qdir / "run" / "final.txt"
    if fp.exists():
        ans = fp.read_text(encoding="utf-8", errors="replace").strip()
    tag = "ok" if ans else "empty_final"
    return sid, (0 if tag == "ok" else (code if code != 0 else -1)), time.time() - t0, tag


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    ids = load_ids()
    rows = load_by_ids(ids)
    pending = [r for r in rows if not has_final(r["id"])]
    if os.environ.get("RW_FORCE", "").strip().lower() in {"1", "true"}:
        pending = rows
    done0 = len(rows) - len(pending)
    print(
        f"[result_workspace] ablation={ABLATION} board={_USE_BOARD} rw={_USE_RW} "
        f"n={len(rows)} pending={len(pending)} done={done0} "
        f"out={OUT} workers={WORKERS} prompt={SOLVER_PROMPT.name}",
        flush=True,
    )
    if not pending:
        print("[result_workspace] DONE nothing pending", flush=True)
        return

    ok = fail = 0
    lock = threading.Lock()
    finished = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(run_one, row): row["id"] for row in pending}
        for fut in as_completed(futs):
            sid = futs[fut]
            finished += 1
            try:
                _id, code, dt, tag = fut.result()
            except Exception as e:  # noqa: BLE001
                fail += 1
                print(f"[result_workspace] ERR {sid[:24]} {e}", flush=True)
                continue
            with lock:
                if tag in {"ok", "skip"}:
                    ok += 1
                else:
                    fail += 1
            if finished % 10 == 0 or finished <= 5 or finished == len(pending):
                print(
                    f"[result_workspace] progress {finished}/{len(pending)} "
                    f"(all≈{done0 + ok}/{len(rows)}) ok={ok} fail={fail} "
                    f"last={sid[:24]} {dt:.1f}s {tag}",
                    flush=True,
                )
    n_final = sum(1 for r in rows if has_final(r["id"]))
    print(
        f"[result_workspace] DONE ok={ok} fail={fail} "
        f"nonempty_finals={n_final}/{len(rows)} out={OUT}",
        flush=True,
    )


if __name__ == "__main__":
    main()
