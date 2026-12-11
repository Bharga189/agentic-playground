# Idea-to-Production Multi-Agent System

A runnable 7-agent pipeline that takes a raw idea and drives it through feasibility,
research, implementation, QA, deployment, live validation and documentation — with
real loops back to the previous stage when something fails.

Built from [`multi_agent_idea_development_system_prompts.md`](multi_agent_idea_development_system_prompts.md).
Pure Python standard library: no framework install required to run it.

## Setup from a fresh clone

Python 3.10 or newer is required; there are no third-party packages to install.
On systems where the interpreter is only exposed as `python3`, use that instead
of `python` in the commands below.

```bash
# 1. get the code
git clone https://github.com/Bharga189/agentic-playground.git
cd agentic-playground

# 2. optional virtualenv (only isolates your environment; nothing gets pip-installed)
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

# 3. verify the checkout
python -m unittest discover -s tests -t . -v
```

Step 3 needs no API key or network: the default `mock` backend runs the whole
pipeline offline. To use a live model instead, `cp .env.example .env` and fill in
`OPENAI_API_KEY` (see [Configuration](#configuration)). Run output is written to
`runs/`, which is git-ignored, so every fresh clone starts clean.

## Quick start

```bash
# offline end-to-end demo (no API key, no network)
python -m pipeline run "Build a small internal tool that tracks team reading list items" --out runs/demo

# with a live model
cp .env.example .env          # set OPENAI_API_KEY
python -m pipeline run "Build a habit tracker for remote teams" --llm openai --out runs/habit

# review what each agent produced
cat runs/demo/state.json          # full run record
cat runs/demo/shared_state.json   # the documented 9-field handoff contract
cat runs/demo/events.log          # timestamped event stream
ls runs/demo/workspace            # generated app + docs + Dockerfile + CI
```

`--llm mock` (the default) is not a simulation of the pipeline: it is a
simulation of the *reasoning* agents only. The development agent scaffolds a real
dependency-free HTTP service, QA executes its suite, deployment starts the process
and waits for `/health`, live validation probes it over HTTP and inspects the
server log, and the documentation agent writes the docs from measured data.

## Architecture

```mermaid
flowchart TD
    User([User Idea]) --> A[1. Analysis Agent]
    A -->|GO / CONDITIONAL_GO| B[2. Research Agent]
    A -.->|NO_GO| User
    B -->|Stack, APIs, market data| C[3. Development Agent]
    C --> D[4. Testing Agent]
    D -->|Bugs found| C
    D -->|APPROVED| E[5. Deployment Agent]
    E -->|Live URL| F[6. Live Validation Agent]
    F -->|Live failure / rollback| E
    F -->|PASSED| G[7. Documentation Agent]
    G --> User
```

| Agent | File | What it actually does |
| --- | --- | --- |
| Analysis | `pipeline/agents/analysis.py` | Feasibility verdict, MVP scope, risk list, research directives |
| Research | `pipeline/agents/research.py` | Optional live web search (Tavily) + dossier from the model |
| Development | `pipeline/agents/development.py` | Writes the codebase, applies QA bug rounds, ensures container/CI files, compiles the tree |
| Testing | `pipeline/agents/testing.py` | Scenario plan plus a real test-suite execution; a red suite always rejects |
| Deployment | `pipeline/agents/deployment.py` | Local process or user-supplied deploy command, waits for `/health`, records rollback |
| Live validation | `pipeline/agents/live_validation.py` | Health/index/API probes, create→read→delete journey, latency budget, log scan, TLS check |
| Documentation | `pipeline/agents/documentation.py` | README + Mermaid architecture/sequence/ERD + API & testing doc + deployment runbook |

## Shared state

Every agent reads and mutates one `PipelineState` (`pipeline/state.py`). The nine
documented handoff fields are preserved exactly; orchestration bookkeeping
(attempt counters, HITL decisions, history) is kept alongside and excluded from
`shared_state.json`:

```json
{
  "idea_summary": "...",
  "feasibility_report": {},
  "research_findings": {},
  "architecture_spec": {},
  "codebase_repo_or_files": [],
  "test_scenarios_and_results": {},
  "deployment_metadata": {"live_url": "", "environment": "", "status": ""},
  "live_validation_report": {},
  "documentation_artifacts": []
}
```

## Routing and retry logic

`pipeline/graph.py` routes explicitly instead of relying on prompt compliance:

- `analysis` → `NO_GO` ends the run (`halted_needs_user`), otherwise → research.
- `testing` → `APPROVED` deploys; rejection routes back to development, up to
  `--max-attempts` development rounds, then the run stops as
  `failed_max_dev_attempts`.
- `deployment` failure or live-validation failure routes back to deployment, up to
  `--max-attempts` attempts, then stops as `failed_deployment` /
  `failed_live_validation`.
- A red test suite always yields `REJECTED`, even if the model claims approval.
- An unparseable agent reply ends the run as `failed` with the error recorded in
  history; it never silently continues.

## Human in the loop

Two checkpoints exist, as recommended in the design doc: after analysis (confirm
the MVP scope) and before deployment (approve the push).

```bash
python -m pipeline run "..." --interactive   # prompts y/N at both checkpoints
```

Programmatic use:

```python
from pipeline import Pipeline, PipelineOptions

pipeline = Pipeline(
    options=PipelineOptions(out_dir="runs/demo", max_attempts=3),
    approval=lambda stage, state: stage != "pre_deployment",  # or your review UI
    on_event=lambda agent, message: print(agent, message),
)
state = pipeline.run("Build a team reading list tracker")
print(state.status, state.deployment_metadata["live_url"])
```

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `PIPELINE_LLM` | `mock` | `mock` or `openai` |
| `OPENAI_API_KEY` | – | Required for the `openai` backend |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | Any OpenAI-compatible endpoint |
| `LLM_MODEL` | `gpt-4o-mini` | Model name |
| `TAVILY_API_KEY` | – | Enables live web research; without it the dossier is model-only and marked as such |
| `DEPLOY_MODE` | `local` | `local` process or `command` |
| `DEPLOY_COMMAND` | – | Deploy CLI invocation for `command` mode |
| `MAX_ATTEMPTS` | `3` | Retry cap per stage |

## Tests

```bash
python -m unittest discover -s tests -t . -v
```

Covers the full offline run (including a real server deploy and validation), the
QA→development loop and its attempt cap, `NO_GO` short-circuit, HITL rejection,
failing agent contracts, schema repair, and deploy-file rendering.

## Layout

```
pipeline/
  graph.py        orchestration, routing, HITL, persistence
  state.py        shared state + documented contract
  llm.py          MockLLM / OpenAI-compatible backend with JSON repair
  prompts.py      the seven system prompts + user-prompt builders
  schemas.py      reply validation and repair
  tools.py        workspace sandbox, shell, HTTP client, Tavily search
  templates.py    Dockerfile / compose / CI / env scaffolding
  agents/         one module per agent
  template_app/   offline demo service scaffolded by the development agent
tests/            pipeline + schema tests
runs/             output of each run (state, events, workspace, docs)
```

## Known limits

- Local deployments are background processes on `127.0.0.1`, not a cloud provider;
  use `DEPLOY_MODE=command` with a real CLI for that.
- The in-memory store in the generated demo app loses data on restart by design.
- Research quality depends on the model when no `TAVILY_API_KEY` is configured;
  the run marks `evidence_available: false` in that case.
