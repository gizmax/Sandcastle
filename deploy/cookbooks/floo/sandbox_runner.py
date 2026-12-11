"""Floo sandbox runner for Anthropic Managed Agents (self-hosted sandboxes).

Pattern based on the sibling Daytona and Modal cookbooks in this directory:
a FastAPI webhook receiver verifies `session.status_run_started`, drains the
environment work queue, and spawns one sandbox per work item.

The sandbox itself runs on Floo through the `floo-sandbox` Python SDK
(https://pypi.org/project/floo-sandbox/), whose `App`, `Image`, `Sandbox`,
and `Volume` surface mirrors Modal's, so the image definition below follows
`deploy/cookbooks/modal/image.py` and the spawn call follows
`deploy/cookbooks/modal/sandbox_runner.py`. Differences from Modal: there is
no GPU or `idle_timeout` option, the app is referenced with
`App.lookup(..., create_if_missing=True)`, and authentication is a Floo API
key in `FLOO_API_KEY` (plus `FLOO_ORG_ID` when the key belongs to a person
rather than one org). A sandbox's files live in its workspace, so the
per-session volume mounted at `/workspace` keeps artefacts between turns
without a machine staying attached while the session is idle.

Run:
    uvicorn sandbox_runner:app --host 0.0.0.0 --port 8080
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any

import floo_sandbox
from anthropic import Anthropic
from fastapi import FastAPI, Header, HTTPException, Request

log = logging.getLogger("floo-runner")
logging.basicConfig(level=logging.INFO)

# -- env contract (identical to `ant beta:worker poll --on-work`) --
ENV_KEY = os.environ["ANTHROPIC_ENVIRONMENT_KEY"]
ENV_ID = os.environ["ANTHROPIC_ENVIRONMENT_ID"]
WEBHOOK_SECRET = os.environ["ANTHROPIC_WEBHOOK_SECRET"]

# Floo app the per-session sandboxes are created on. Created on first use.
APP_NAME = os.environ.get("FLOO_APP_NAME", "cma-self-hosted-sandboxes")

# Hard cap on one worker run, matching the Daytona cookbook's exec timeout.
SANDBOX_TIMEOUT = int(os.environ.get("FLOO_SANDBOX_TIMEOUT", "3600"))

ANT_VERSION = "v1.17.0"
ANT_RELEASE_VERSION = ANT_VERSION.removeprefix("v")

# Same layer order as deploy/cookbooks/modal/image.py: base OS deps, Node 22,
# the `ant` CLI, then the Python SDK. Floo builds the image from this
# description the first time a sandbox is created on it.
IMAGE = (
    floo_sandbox.Image.debian_slim(python_version="3.12")
    .apt_install(
        "curl",
        "ca-certificates",
        "git",
        "tini",
        "ripgrep",
        "jq",
        "build-essential",
    )
    .run_commands(
        "curl -fsSL https://deb.nodesource.com/setup_22.x | bash -",
        "apt-get install -y --no-install-recommends nodejs",
        "node --version && npm --version",
    )
    .run_commands(
        (
            "set -eux; "
            'case "$(uname -m)" in '
            'x86_64) ANT_ARCH="amd64" ;; '
            'aarch64|arm64) ANT_ARCH="arm64" ;; '
            '*) echo "Unsupported ant arch: $(uname -m)"; exit 1 ;; '
            "esac; "
            "mkdir -p /tmp/ant; "
            "curl -fsSL -o /tmp/ant/ant.tar.gz "
            f"https://github.com/anthropics/anthropic-cli/releases/download/{ANT_VERSION}/"
            f"ant_{ANT_RELEASE_VERSION}_linux_${{ANT_ARCH}}.tar.gz; "
            "tar -xzf /tmp/ant/ant.tar.gz -C /tmp/ant; "
            "install -m 0755 /tmp/ant/ant /usr/local/bin/ant; "
            "rm -rf /tmp/ant"
        ),
        "ant --version",
        "mkdir -p /workspace/outputs",
    )
    .pip_install(
        "anthropic>=0.45",
        "anthropic[beta]",
        "standardwebhooks>=1.0",
    )
    .env(
        {
            "PYTHONUNBUFFERED": "1",
            "ANT_HOME": "/opt/ant",
        }
    )
)

app = FastAPI(title="floo-sandbox-runner")
client = Anthropic(api_key=ENV_KEY)


@app.post("/webhook")
async def webhook(
    request: Request,
    webhook_id: str = Header(..., alias="webhook-id"),
    webhook_timestamp: str = Header(..., alias="webhook-timestamp"),
    webhook_signature: str = Header(..., alias="webhook-signature"),
) -> dict[str, Any]:
    """Handle `session.status_run_started` from the Anthropic control plane."""

    raw = await request.body()
    try:
        event = client.beta.webhooks.unwrap(
            body=raw,
            headers={
                "webhook-id": webhook_id,
                "webhook-timestamp": webhook_timestamp,
                "webhook-signature": webhook_signature,
            },
            secret=WEBHOOK_SECRET,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("webhook verification failed: %s", exc)
        raise HTTPException(status_code=401, detail="invalid signature") from exc

    if event.type != "session.status_run_started":
        log.info("ignoring event type=%s", event.type)
        return {"status": "ignored"}

    # Drain work items synchronously; each item gets its own sandbox.
    spawned: list[str] = []
    async with client.beta.environments.work.poller(
        environment_id=ENV_ID,
        drain=True,
        auto_stop=False,
    ) as poller:
        async for item in poller:
            sandbox_id = await _spawn_sandbox(item.session_id, item.id)
            spawned.append(sandbox_id)

    return {"status": "ok", "spawned": spawned}


async def _spawn_sandbox(session_id: str, work_item_id: str) -> str:
    """Create a Floo sandbox for the session and run the worker in it."""

    def _run() -> str:
        floo_app = floo_sandbox.App.lookup(APP_NAME, create_if_missing=True)

        # Per-session volume, as in the Modal cookbook, so /workspace
        # artefacts survive between turns.
        volume = floo_sandbox.Volume.from_name(
            f"workspace-{re.sub(r'[^a-zA-Z0-9-]', '-', session_id)}",
            create_if_missing=True,
        )

        sandbox = floo_sandbox.Sandbox.create(
            "bash",
            "-lc",
            "mkdir -p /workspace/outputs && cd /workspace && ant beta:worker run --once",
            app=floo_app,
            image=IMAGE,
            volumes={"/workspace": volume},
            timeout=SANDBOX_TIMEOUT,
            env={
                "ANTHROPIC_ENVIRONMENT_KEY": ENV_KEY,
                "ANTHROPIC_ENVIRONMENT_ID": ENV_ID,
                "SESSION_ID": session_id,
                "WORK_ITEM_ID": work_item_id,
            },
        )
        log.info("created sandbox=%s session=%s", sandbox.object_id, session_id)

        # The sandbox runs the worker as its own command and finishes when
        # the command does; wait for that exit before reporting back.
        sandbox.wait(raise_on_termination=False)
        log.info(
            "worker exit=%s session=%s",
            sandbox.poll(),
            session_id,
        )
        return sandbox.object_id

    return await asyncio.to_thread(_run)


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
