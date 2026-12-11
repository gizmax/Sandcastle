# Floo cookbook for Anthropic Managed Agents (self-hosted sandboxes)

Sandbox provider for Anthropic Managed Agents backed by
[Floo](https://getfloo.com). Each session runs inside an isolated Floo
sandbox created through the `floo-sandbox` Python SDK, with a per-session
volume mounted at `/workspace` so artefacts persist between turns. A
sandbox's files live in its workspace, so no machine stays attached while
the session is idle; a micro-VM attaches when a command runs.

Follows the sibling Daytona and Modal cookbooks in this directory: the
webhook receiver and work-queue drain match Daytona's, and the image
definition and spawn call match Modal's, since the `floo-sandbox` SDK
mirrors Modal's `App` / `Image` / `Sandbox` / `Volume` surface.

## 5-step walkthrough

### Step 1: Install the Floo sandbox SDK

```bash
pip install floo-sandbox
```

The SDK needs Python 3.10 or later and has no dependencies of its own.
Docs: <https://docs.getfloo.com>

### Step 2: Provision credentials

```bash
cp .env.example .env
# Fill in FLOO_API_KEY + ANTHROPIC_ENVIRONMENT_KEY + ANTHROPIC_ENVIRONMENT_ID
```

Use an **environment key** (`sk-ant-oat-...`) for Anthropic, never an
org-wide API key. For Floo, set `FLOO_API_KEY` to a Floo API key; if the
key belongs to a person rather than one org, also set `FLOO_ORG_ID` to
the org the sandboxes should be created in.

### Step 3: Start the webhook receiver

```bash
uv sync   # or: pip install -e .
uv run uvicorn sandbox_runner:app --host 0.0.0.0 --port 8080
```

There is no snapshot or image to pre-build: the runner describes the
image in code (Python 3.12, Node 22, the `ant` CLI, the Anthropic SDK)
and Floo builds it the first time a sandbox is created on it.

### Step 4: Register the webhook with Anthropic

In Anthropic Console -> Settings -> Webhooks, add the public URL of your
receiver (e.g. via `cloudflared tunnel`) and subscribe to
`session.status_run_started`. Copy the signing secret into
`ANTHROPIC_WEBHOOK_SECRET`.

### Step 5: Trigger a session

```python
from anthropic import Anthropic

c = Anthropic(api_key="sk-ant-...")
session = c.beta.sessions.create(agent="agent_...", environment_id="env_...")
c.beta.sessions.events.send(session.id, events=[{"type": "user.message", ...}])
```

The control plane fires `session.status_run_started`, the receiver
verifies the signature, drains the work queue, and creates one Floo
sandbox per work item on the app named by `FLOO_APP_NAME` (created on
first use), running `ant beta:worker run --once` in `/workspace`.

## How state persists between turns

| Phase                | Sandbox state                              |
| -------------------- | ------------------------------------------ |
| First webhook        | Create sandbox, build image on first use   |
| Worker running       | Micro-VM attached, command executes        |
| Idle between turns   | No machine attached, files kept            |
| Next user turn       | New sandbox, same `/workspace` volume      |

The per-session volume (`workspace-<session_id>`) is what carries
`/workspace` across turns, the same role the volume plays in the Modal
cookbook. Unlike Modal there is no GPU or `idle_timeout` option to set,
and unlike Daytona there is no snapshot to bake or auto-pause interval
to tune: `FLOO_SANDBOX_TIMEOUT` (default 3600s) is the only lifetime
knob, capping a single worker run.
