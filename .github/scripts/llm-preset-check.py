#!/usr/bin/env python3
"""Check that every model preset is wired into each place that has to know it.

scripts/llm/models.ini is the list of presets VM 105's router serves. Nothing
else is derived from it, so adding, renaming or resizing one leaves the clients
behind silently: Hermes assumes a 256,000-token window for a preset it has no
entry for and overflows the real one. runbooks/ADD-LOCAL-MODEL.md is the
procedure; this is the part of it a machine can check.

    python3 .github/scripts/llm-preset-check.py

It also checks that every unit that puts a model on the GPU (ExecStart through
llama-oneapi) is exempt from needrestart, which would otherwise restart it
mid-request after a library update.

Exits 1 and names the file to edit. Grafana needs no entry: its model list comes
from the metrics of whatever presets the router reports.
"""
import pathlib
import re
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
INI = "scripts/llm/models.ini"
LLM_CLI = "scripts/llm/extra-openai-models.yaml"
HERMES = "scripts/llm/hermes/config.yaml"
AIDER = "scripts/llm/aider/aider.model.settings.yml"
MODE = "scripts/llm/llm-mode"
DOC = "GPU-VM.md"
NEEDRESTART = "scripts/llm/needrestart-llm.conf"
UNIT_DIRS = ("scripts/llm", "scripts/voice")

# Hermes refuses a model with a smaller window (MINIMUM_CONTEXT_LENGTH).
HERMES_MIN_CTX = 64000
# Served by their own units (llama-fast, llama-humanizer), not the router,
# so not in models.ini.
NOT_ROUTER = {"fast", "humanizer"}
# (preset, file) pairs that are left out on purpose, with the reason.
EXEMPT: dict[tuple[str, str], str] = {
    ("qwen4-35b-humanizer", AIDER): "only drives humanize; qwen4-35b is faster for code",
}


def read(path):
    return (ROOT / path).read_text()


def presets():
    """{preset: ctx-size} from models.ini, without the [*] defaults."""
    found, name = {}, None
    for line in read(INI).splitlines():
        if m := re.match(r"\[(.+)\]\s*$", line):
            name = m[1]
            if name != "*":
                found[name] = None
        elif name in found and (m := re.match(r"ctx-size\s*=\s*(\d+)", line)):
            found[name] = int(m[1])
    return found


def main():
    ctx = presets()
    errors = []

    def err(path, msg):
        errors.append((path, msg))

    def compare(path, listed):
        for p in ctx:
            if p not in listed and (p, path) not in EXEMPT:
                err(path, f"preset `{p}` is missing")
        for p in sorted(set(listed) - set(ctx) - NOT_ROUTER):
            err(path, f"`{p}` is not a preset in {INI}")

    for p, size in ctx.items():
        if size is None:
            err(INI, f"preset `{p}` has no ctx-size")

    compare(LLM_CLI, [m["model_id"] for m in yaml.safe_load(read(LLM_CLI))])
    compare(AIDER, [m["name"].removeprefix("openai/") for m in yaml.safe_load(read(AIDER))])

    hermes = yaml.safe_load(read(HERMES))
    windows = {
        p: (v or {}).get("context_length")
        for p, v in hermes["providers"]["llama"]["models"].items()
    }
    windows[hermes["model"]["default"]] = hermes["model"]["context_length"]
    for p, size in ctx.items():
        if size is None or size < HERMES_MIN_CTX or (p, HERMES) in EXEMPT:
            continue
        if p not in windows:
            err(HERMES, f"preset `{p}` is missing: add context_length: {size}")
        elif windows[p] != size:
            err(HERMES, f"`{p}` has context_length {windows[p]}, {INI} has ctx-size {size}")
    for p in sorted(set(windows) - set(ctx)):
        err(HERMES, f"`{p}` is not a preset in {INI}")

    # Presets that need the card alone are named *-agent. `llm-mode normal` has
    # to unload each one, or llama-fast cannot load beside it.
    mode, doc = read(MODE), read(DOC)
    for p in ctx:
        if p.endswith("-agent") and not re.search(rf"^\s*unload {re.escape(p)}$", mode, re.M):
            err(MODE, f"`llm-mode normal` does not unload `{p}`")
        if f"| `{p}` |" not in doc:
            err(DOC, f"preset `{p}` is missing from the router presets table")

    # needrestart's override_rc keys are Perl regexes; this one is also valid
    # Python. A unit on the card that it misses gets restarted mid-request.
    m = re.search(r"\{qr\((.+)\)\}\s*=\s*0;", read(NEEDRESTART))
    if not m:
        err(NEEDRESTART, "no override_rc qr(...) = 0 line found")
    else:
        exempt = re.compile(m[1])
        for d in UNIT_DIRS:
            for unit in sorted((ROOT / d).glob("*.service")):
                if re.search(r"^ExecStart=\S*llama-oneapi\b", unit.read_text(), re.M) \
                        and not exempt.search(unit.name):
                    err(NEEDRESTART, f"`{unit.name}` runs a model and is not exempt")

    for path, msg in errors:
        print(f"::error file={path}::{msg}")
    if errors:
        print("See runbooks/ADD-LOCAL-MODEL.md", file=sys.stderr)
        return 1
    print(f"{len(ctx)} presets wired in everywhere: {', '.join(ctx)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
