"""The runner SDK versions are pinned in two places that must agree.

``Dockerfile.runner`` installs them into the image; the root ``package.json``
installs the same versions for the runner tests in CI. A test that passes
against one SDK version says nothing about an image that ships another.
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PINS = {
    "PLAYWRIGHT_VERSION": "playwright",
    "CLAUDE_AGENT_SDK_VERSION": "@anthropic-ai/claude-agent-sdk",
    "OPENAI_VERSION": "openai",
}


def test_runner_image_and_test_pins_agree():
    dockerfile = (ROOT / "Dockerfile.runner").read_text()
    dev_deps = json.loads((ROOT / "package.json").read_text())["devDependencies"]
    for arg, package in PINS.items():
        match = re.search(rf"^ARG {arg}=(\S+)$", dockerfile, re.MULTILINE)
        assert match, f"Dockerfile.runner has no ARG {arg}"
        assert dev_deps.get(package) == match.group(1), (
            f"{package}: package.json pins {dev_deps.get(package)!r}, "
            f"Dockerfile.runner installs {match.group(1)!r}"
        )
