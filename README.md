# AgentGenome-VGPM-Bench

Execution runtime and Pi-agent extension snapshot used for the execution-bound evaluations in **VGPM-Bench**:

> *Reuse or Adapt? Benchmarking Verified Procedural Memory under Task Shifts*  
> Qianyu Xiang, Qingli Hu, Yicheng Ding, Lyu Niqi  
> *WSDM 2027 Workshop on Contextual Intelligence for AI Agents (Context4Agents '27)*

Companion benchmark repository (prompts, task-level records, and offline verification scripts):  
**https://github.com/qianyuxiang-369/VGPM-Bench**

## Overview

This repository provides a clean snapshot of the MIT-licensed **AgentGenome / GraphTree** execution runtime (`agentgenome/`, `core/`, `builder/`, `adapters/`) and its **Pi-agent extension** (`pi-extension/`) incorporating the benchmark adaptations used in our VGPM-Bench experiments:

- **Sealed execution snapshots & verification (`core/`, `agentgenome/`):** Executes declarative YAML workflow graphs (`gt/1.0`) with typed input/output ports, per-node scripts, append-only execution ledgers, and sealed artifacts outside the agent workspace.
- **Explicit graph-structure revision (`allow_graph_edit`):** Extends `genome_prepare_revision` and `agentgenome/revisions.py` so agents can opt in to editing `graph.yaml` (inserting/removing nodes, updating port bindings, adding new scripts) and executing the revised graph directly without publishing back to the registry.
- **Read-only evaluation mode (`eval_readonly`):** Prevents benchmark runs from mutating or publishing back to the shared workflow registry during evaluation (`agentgenome/service.py`).
- **Explicit run submission (`genome_submit_run`):** Adds the `genome_submit_run(run_id=...)` tool to `pi-extension/index.js` so execution-bound scoring reads only the deliverables declared by the agent's explicitly submitted sealed run.

## Repository Structure

```text
AgentGenome-VGPM-Bench/
├── agentgenome/      # Workflow registry, revision engine, local service & capture modules
├── core/             # GraphTree execution engine, checkpoints, artifacts & ledger
├── builder/          # Declarative YAML workflow compiler and fingerprinting
├── adapters/         # Execution adapters (local shell, human gates, CLI)
├── pi-extension/     # Pi-agent plugin exposing genome_* tools (incl. genome_submit_run)
├── templates/        # Reference workflow templates used by integration tests
├── tests/            # Python test suite (incl. test_eval_readonly.py & test_graph_edit_revision.py)
├── cli.py            # CLI entry point
├── pyproject.toml    # Python package metadata (Python >= 3.11, PyYAML)
├── LICENSE           # MIT License
└── NOTICE.md         # Upstream attribution and scope note
```

## Installation & Verification

### Python Runtime (Python >= 3.11)

```bash
pip install -e .
pytest -q tests/test_eval_readonly.py tests/test_graph_edit_revision.py
```

### Pi-Agent Extension (Node.js >= 20)

```bash
cd pi-extension
npm test
```

## Attribution & License

Released under the **MIT License** (see [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md)). Derived from the MIT-licensed AgentGenome / GraphTree runtime (`Copyright (c) 2026 GraphTree contributors`).
