# ECM (main method) — anonymized open release

This repository open-sources what is typically released for a methods paper:

| Include | Why |
|---------|-----|
| **Main method code + runtime** | Anyone can run the proposed system |
| **Main prompt** (`loogle_doc_memory_eum_rw_l012`) | Core of ECM |
| **Main experiment runner** | Reproduce primary results |
| **Setup / `.env.example`** | Keys stay local |

| Usually **not** open-sourced (omitted here) |
|---------------------------------------------|
| Ablation prompts/scripts (board-only, workspace-only, think on/off variants, …) |
| Full trajectories / judge dumps / private logs |
| Datasets (link or download separately) |
| API keys, personal paths, org branding |

## Layout

- `agent-runtime/` — executable runtime (`pi-mono` **without** `node_modules`)
- `prompts/` — main ECM prompt (+ base doc / memory-agent prompts required to run it)
- `scripts/run_enum_count_rw.py` — main runner

## Setup

```bash
cp .env.example .env
# install ./agent-runtime (Python) and npm install under agent-runtime/pi-mono
```

## GitHub

Create a **private or public** empty repo, then fresh `git init` + push (see `docs/GITHUB_UPLOAD.md`).
Do not overwrite any existing org-branded remotes.
