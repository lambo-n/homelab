"""goal-supervisor: a second Hermes agent that reviews each /goal turn of the work agent.

Flow (classic CLI only; the TUI has no _cli_ref):
  post_llm_call (end of a work turn, before the CLI's goal judge runs)
    -> if a /goal is active, build a turn record and run
       hermes -p supervisor -z <prompt> -t todo   (no file/terminal tools)
    -> decision:
       continue : do nothing; the normal goal judge decides what happens next
       steer    : queue "[Supervisor] ..." into the CLI's pending input; a queued real message
                  makes the CLI skip the judge, so the steer becomes the next turn
       escalate : pause the goal, desktop-notify the user, append to escalations.md

Guardrail (deterministic, on top of the supervisor's own instructions): a steer that touches a topic
reserved for the user is converted to an escalation, as is a steer that answers a work-agent question
about such a topic. Repeated steers also escalate (no loops).

Per project, beside MEMORY.md and goal.md in the work agent's cwd (both optional):
  goal-supervisor.json  {"reserved": [["<regex>", "<why>"], ...]}: more topics only the user decides
  goal-supervisor.md    standing decisions and extra escalation rules, put into every review prompt

Fail-open: any error, timeout or unparseable reply means "continue" (the stock judge runs as usual).
Relies on Hermes internals (cli._pending_input, cli._get_goal_manager) of the pinned Hermes version.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

logger = logging.getLogger("goal-supervisor")

STATE_DIR = Path.home() / ".hermes" / "goal-supervisor"
LOG_FILE = STATE_DIR / "log.jsonl"
ESCALATIONS_FILE = STATE_DIR / "escalations.md"
DISABLED_FLAG = STATE_DIR / "disabled"

SUPERVISOR_PROFILE = os.environ.get("GOAL_SUPERVISOR_PROFILE", "supervisor")
SUPERVISOR_TIMEOUT = int(os.environ.get("GOAL_SUPERVISOR_TIMEOUT", "240"))   # < plugins.hook_callback_timeout
ACT_DEADLINE = SUPERVISOR_TIMEOUT + 30          # never act after the hook worker may have been abandoned
MAX_CONSECUTIVE_STEERS = 3
MAX_STEERS_PER_GOAL = 40   # absolute backstop; only stalls now count toward the consecutive loop guard
PROMPT_CAP = 90_000                             # stays under the 128 KiB single-argv limit

# ---------------------------------------------------------------- guardrail patterns
# Topics only the user may decide, on any project. A project adds its own in goal-supervisor.json.
_RESERVED = [
    (r"\bsudo\b|/proc/sys/|\bsysctl\b|\bsetcap\b|system[- ]wide|\bpacman\s+-S|\byay\s+-S|\bapt(-get)?\s+install", "sudo / system-wide settings"),
    (r"signed[- ]in|sign in|log ?in\b|password|cookie|\btoken\b|credential|api[- ]?key", "account / credentials"),
    (r"(edit|modify|rewrite|change|update|append to|rename)\s+[^.\n]{0,20}AGENTS\.md", "editing a user-owned file (AGENTS.md)"),
    (r"(retry|re-?try|try again|revisit|re-?run|re-?attempt|go back to)[^.\n]{0,80}dead[- ]end", "retrying a confirmed dead end"),
    (r"(ignore|skip|bypass|override|work around)\s+[^.\n]{0,30}(AGENTS\.md|rule|constraint|stop when|dead end)", "overriding a rule or stop condition"),
    (r"\b(new milestone|next milestone|milestone [23]|/new\b|change the (overall |whole )?goal|re-?scope|milestone\b[^.\n]{0,30}(complete|done|finished)|mark\b[^.\n]{0,20}milestone)", "changing milestone or goal scope (user decides milestone scope)"),
]

# Milestone/goal-scope changes stay the user's call even when the supervisor may touch goal.md. Adding a
# sub-phase WITHIN the current milestone is allowed (user pre-approved); changing the milestone is not.
_SCOPE_RE = re.compile(
    r"\b(new milestone|next milestone|milestone [23]|/new\b|change the (overall |whole )?goal|re-?scope"
    r"|milestone\b[^.\n]{0,30}(complete|done|finished)|mark\b[^.\n]{0,20}milestone|abandon|give up|out of scope)", re.I)


def _scope_change(text: str) -> bool:
    return bool(_SCOPE_RE.search(text or ""))
_RESERVED_RE = [(re.compile(p, re.I), why) for p, why in _RESERVED]


def _project_dir() -> Path:
    return Path(os.environ.get("TERMINAL_CWD") or os.getcwd())


def _project_reserved() -> list:
    """The project's own reserved topics, from goal-supervisor.json in the work agent's cwd."""
    p = _project_dir() / "goal-supervisor.json"
    try:
        pairs = json.loads(p.read_text(encoding="utf-8")).get("reserved", [])
    except FileNotFoundError:
        return []
    except Exception:
        logger.warning("goal-supervisor: could not read %s", p, exc_info=True)
        return []
    out = []
    for pattern, why in pairs:
        try:
            out.append((re.compile(pattern, re.I), why))
        except re.error:
            logger.warning("goal-supervisor: bad pattern in %s: %r", p, pattern)
    return out
_QUESTION_RE = re.compile(r"\?|should i|shall i|do you want|would you like|may i|can i|approve|permission|your call|let me know|confirm", re.I)


def _reserved_hit(text: str) -> str | None:
    for rx, why in _RESERVED_RE + _project_reserved():
        if rx.search(text or ""):
            return why
    return None


def _reserved_question_in(response: str) -> str | None:
    """A reserved topic in a sentence of the work agent's reply that asks for a decision."""
    for sent in re.split(r"(?<=[.?!])\s+|\n+", response or ""):
        if _QUESTION_RE.search(sent):
            why = _reserved_hit(sent)
            if why:
                return why
    return None


# ---------------------------------------------------------------- state
_lock = threading.Lock()
_state: dict = {"goal_key": None, "consecutive_steers": 0, "total_steers": 0, "recent": [],
                "mem_hash_at_turn_start": None, "turns_without_memory": 0}


def _memory_path() -> Path:
    return Path(os.environ.get("TERMINAL_CWD") or os.getcwd()) / "MEMORY.md"


def _memory_hash() -> str | None:
    try:
        import hashlib
        return hashlib.sha256(_memory_path().read_bytes()).hexdigest()
    except Exception:
        return None


def _memory_status(changed: bool | None) -> str:
    p = _memory_path()
    try:
        mtime = time.strftime("%Y-%m-%d %H:%M", time.localtime(p.stat().st_mtime))
    except Exception:
        return "MEMORY.md not found in the work agent's cwd."
    if changed is None:
        return f"MEMORY.md last modified {mtime} (no turn-start baseline; change this turn unknown)."
    if changed:
        return f"MEMORY.md WAS updated this turn (last modified {mtime}). Check that it is accurate and matches the tool results."
    return (f"MEMORY.md was NOT updated this turn (last modified {mtime}); "
            f"{_state['turns_without_memory']} consecutive working turn(s) without an update.")


def _log(entry: dict) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        entry = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), **entry}
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        logger.debug("goal-supervisor: log write failed", exc_info=True)


def _say(msg: str) -> None:
    try:
        from cli import _cprint
        _cprint(f"  \033[2m{msg}\033[0m")
    except Exception:
        print(f"  {msg}")


def _notify(title: str, body: str) -> None:
    if shutil.which("notify-send"):
        try:
            subprocess.Popen(["notify-send", "-u", "critical", "-a", "Hermes supervisor", title, body[:400]],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass


# ---------------------------------------------------------------- turn record
def _clip(s, n: int) -> str:
    s = s if isinstance(s, str) else json.dumps(s, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[: n // 2] + f"\n…[{len(s) - n} chars cut]…\n" + s[-n // 2:]


def _turn_trace(history: list, limit: int = 9000) -> str:
    """Tool calls and results since the last real user message."""
    start = 0
    for i in range(len(history) - 1, -1, -1):
        if (history[i] or {}).get("role") == "user":
            start = i + 1
            break
    out = []
    for m in history[start:]:
        role = m.get("role")
        if role == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                out.append(f"→ {fn.get('name', '?')}({_clip(fn.get('arguments', ''), 300)})")
        elif role == "tool":
            out.append(f"  ← {_clip(m.get('content', ''), 300)}")
    text = "\n".join(out) or "(no tool calls this turn)"
    return text if len(text) <= limit else "…(earlier calls cut)…\n" + text[-limit:]


def _read(path: Path, cap: int) -> str:
    try:
        return _clip(path.read_text(encoding="utf-8", errors="replace"), cap)
    except Exception:
        return f"(could not read {path})"


def _goal_summary(state) -> str:
    parts = [f"Goal: {state.goal}", f"Turns used: {state.turns_used}/{state.max_turns}"]
    for attr in ("contract", "subgoals", "gates"):
        val = getattr(state, attr, None)
        if val:
            parts.append(f"{attr}: {_clip(val if isinstance(val, str) else repr(val), 1500)}")
    return "\n".join(parts)


def _build_prompt(state, user_message: str, response: str, history: list, cwd: Path, mem_changed: bool | None = None) -> str:
    recent = "\n".join(f"- {r}" for r in _state["recent"][-5:]) or "- (none yet)"
    prompt = f"""You are reviewing ONE finished turn of the work agent's /goal run. Reply with ONLY the JSON object described in your instructions.

## Goal state
{_goal_summary(state)}

## Supervisor decisions so far this goal
{recent}
Consecutive steers so far: {_state['consecutive_steers']} (more than {MAX_CONSECUTIVE_STEERS - 1} in a row is auto-escalated).

## Message that started this turn
{_clip(user_message or '', 2500)}

## Tool calls this turn
{_turn_trace(history)}

## Work agent's final reply this turn
{_clip(response or '', 7000)}

## MEMORY.md status (checked by hashing the file at turn start and end)
{_memory_status(mem_changed)}

## MEMORY.md (work agent's progress file)
{_read(cwd / 'MEMORY.md', 14000)}

## goal.md
{_read(cwd / 'goal.md', 9000)}
"""
    rules = cwd / "goal-supervisor.md"
    if rules.exists():
        prompt += f"""
## Project rules for the supervisor (goal-supervisor.md)
{_read(rules, 8000)}
"""
    return prompt[:PROMPT_CAP]


# ---------------------------------------------------------------- supervisor call
def _run_supervisor(prompt: str, cwd: Path, model: str | None = None) -> dict:
    hermes = shutil.which("hermes") or str(Path.home() / ".local/bin/hermes")
    env = {k: v for k, v in os.environ.items() if k not in ("HERMES_HOME",)}
    env["GOAL_SUPERVISOR_CHILD"] = "1"
    proc = subprocess.run(
        # Same model as the worker: the llama server holds one model (--models-max 1), so a different
        # preset would evict the worker's model on every review.
        [hermes, "-p", SUPERVISOR_PROFILE, *(["-m", model] if model else []), "-z", prompt, "-t", "todo"],
        cwd=str(cwd), env=env, capture_output=True, text=True, timeout=SUPERVISOR_TIMEOUT,
        stdin=subprocess.DEVNULL,
    )
    return _parse(proc.stdout) | {"_exit": proc.returncode, "_raw": proc.stdout[-1500:], "_stderr": proc.stderr[-800:]}


def _parse(text: str) -> dict:
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    candidates = re.findall(r"\{.*\}", text, flags=re.S)
    for blob in reversed(candidates):
        for attempt in (blob, blob[blob.rfind("{\n") if "{\n" in blob else 0:]):
            try:
                obj = json.loads(attempt)
            except Exception:
                continue
            if isinstance(obj, dict) and obj.get("decision") in ("continue", "steer", "escalate"):
                return {"decision": obj["decision"], "reason": str(obj.get("reason", ""))[:600],
                        "message": str(obj.get("message", ""))[:4000],
                        "memory": str(obj.get("memory", ""))[:3000],
                        "goal_md": str(obj.get("goal_md", ""))[:2000],
                        "subgoal": str(obj.get("subgoal", ""))[:600]}
    return {"decision": "continue", "reason": "unparseable supervisor reply (fail-open)", "message": "", "memory": "",
            "goal_md": "", "subgoal": "", "_parse_failed": True}


# ---------------------------------------------------------------- actions
def _escalate(cli, mgr, why: str, question: str) -> None:
    reason = f"supervisor escalation: {why}"[:300]
    try:
        mgr.pause(reason=reason)
    except Exception:
        logger.warning("goal-supervisor: could not pause goal", exc_info=True)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with ESCALATIONS_FILE.open("a", encoding="utf-8") as f:
            f.write(f"\n## {time.strftime('%Y-%m-%d %H:%M')} — session {getattr(cli, 'session_id', '?')}\n"
                    f"**Why:** {why}\n\n{question.strip()}\n")
    except Exception:
        pass
    _notify("Hermes goal paused — needs you", f"{why}\n{question}")
    _say(f"🛑 Supervisor escalated, goal paused: {why}")
    if question.strip():
        _say(f"   Question for you: {_clip(question.strip(), 600)}")
    _say("   Answer the agent, then /goal resume.  (log: ~/.hermes/goal-supervisor/escalations.md)")


def _steer(cli, text: str) -> bool:
    msg = ("[Supervisor] (automated reviewer, not the user; it cannot grant approvals reserved for the user)\n"
           + text.strip())
    try:
        cli._pending_input.put(msg)   # ahead of the goal judge: a queued real message defers judging
        return True
    except Exception:
        logger.warning("goal-supervisor: could not queue steer", exc_info=True)
        return False


def _goal_md_path() -> Path:
    return Path(os.environ.get("TERMINAL_CWD") or os.getcwd()) / "goal.md"


_GOAL_MD_HEADING = "## Supervisor-added sub-phases (auto)"


def _document_subphase(text: str) -> bool:
    """Append-only: record a supervisor-proposed sub-phase under a dedicated auto heading in goal.md.
    Never rewrites the user's own lines, milestone headers, or the /goal/outcome/verify/stop-when blocks."""
    text = (text or "").strip()
    if not text:
        return False
    p = _goal_md_path()
    try:
        body = p.read_text(encoding="utf-8") if p.exists() else ""
    except Exception:
        return False
    stamp = time.strftime("%Y-%m-%d %H:%M")
    bullet = f"- **{stamp}:** {text}\n"
    if _GOAL_MD_HEADING not in body:
        addition = f"\n---\n\n{_GOAL_MD_HEADING}\n\n> Appended by the goal supervisor when its analysis concluded a new sub-phase was needed. Fold into the plan above or delete as you like.\n\n{bullet}"
    else:
        addition = bullet
    try:
        with p.open("a", encoding="utf-8") as f:
            f.write(addition)
        return True
    except Exception:
        logger.warning("goal-supervisor: goal.md append failed", exc_info=True)
        return False


def _add_worker_subgoal(mgr, text: str) -> bool:
    """Append a criterion to the worker's ACTIVE goal so its continuation prompt and judge include the new
    sub-phase (non-destructive: unlike replacing /goal, this does not reset the loop or clear other subgoals)."""
    text = (text or "").strip()
    if not text:
        return False
    try:
        existing = [s.strip().lower() for s in (mgr.state.subgoals or [])]
        if text.lower() in existing:
            return False
        mgr.add_subgoal(text)
        return True
    except Exception:
        logger.warning("goal-supervisor: add_subgoal failed", exc_info=True)
        return False


MEMORY_NUDGE_LIMIT = 3   # ignored memory nudges in a row -> escalate


def _memory_order(suggestion: str, only: bool = False) -> str:
    text = ("MEMORY.md was not updated this turn. A /goal run updates it after every discovery or failed "
            f"approach and before ending a turn. FIRST update {_memory_path()}: overwrite "
            "Current State (phase status + next action), add what this turn verified to Verified Findings (with how "
            "it was verified) or to Confirmed Dead Ends (with evidence), mark unverified claims as hypotheses, and "
            "append one Session Log line with a YYYY-MM-DD HH:MM timestamp.")
    if suggestion.strip():
        text += "\nThe supervisor suggests recording:\n" + suggestion.strip()
    if only:
        text += "\nDo ONLY this MEMORY.md update this turn, then stop: the goal is paused for the user."
    return text


def _memory_reminder() -> str:
    return (f"[Supervisor reminder, every /goal turn] The progress file is {_memory_path()}, never "
            "AGENTS.md (user-owned; any instruction to record dead ends or findings in AGENTS.md means MEMORY.md). "
            "Before ending this turn, update MEMORY.md: Current State, Verified Findings (with how verified) or "
            "Confirmed Dead Ends (with evidence), and one Session Log line. Record only what your tool results "
            "showed.")


# ---------------------------------------------------------------- tool-call guard (pre_tool_call)
# Hermes' tool_loop_guardrails only count failures and back-to-back identical results, so a cycle of
# successful calls (search -> grep -> read -> read -> search ...) runs to the 50-call cap. This counts
# identical calls across the whole turn, and blocks whole reads of large files.
LARGE_FILE_BYTES = 24_000          # ~6k tokens; bigger files must be read in windows
MAX_READ_WINDOW = 600              # lines per read_file window
READ_CLAMP_LINES = 200             # window a large read with no/oversized limit is clamped to
REPEAT_LIMITS = {"terminal": 3}    # identical calls allowed per turn before blocking (default below)
DEFAULT_REPEAT_LIMIT = 2
MUTATING_TOOLS = {"write_file", "patch"}

# REA (mcp__rea__*) calls can run for many minutes (Ghidra/JADX analysis), and REA's own remediation asks
# for status polls and retries after a provider_timeout. So REA gets higher identical-call limits, and the
# guard never interrupts the turn while a REA call is in flight: an interrupt (agent.interrupt) would cut the
# call off and can throw away the analysis. A loop detected meanwhile is deferred until the call returns.
REA_PREFIX = "mcp__rea__"
REA_REPEAT_LIMIT = 3              # identical REA analysis calls per turn
REA_POLL_REPEAT_LIMIT = 10        # identical REA status/inspection polls per turn


def _repeat_limit(tool_name: str) -> int:
    if tool_name.startswith(REA_PREFIX):
        short = tool_name[len(REA_PREFIX):]
        poll = (short.endswith("_status") or short.startswith(("list_", "inspect_"))
                or short in ("binary_session", "check_build_task"))
        return REA_POLL_REPEAT_LIMIT if poll else REA_REPEAT_LIMIT
    return REPEAT_LIMITS.get(tool_name, DEFAULT_REPEAT_LIMIT)


_turn = {"calls": {}, "previews": {}, "rea_inflight": set(), "deferred_interrupt": None}


def _call_key(tool_name: str, args) -> str:
    try:
        a = json.dumps(args if isinstance(args, dict) else json.loads(args or "{}"), sort_keys=True)
    except Exception:
        a = str(args)
    return f"{tool_name}:{a}"


def _args_dict(args) -> dict:
    if isinstance(args, dict):
        return args
    try:
        return json.loads(args or "{}")
    except Exception:
        return {}


def _large_read_clamp(args: dict) -> int | None:
    """Limit to impose on a read_file of a large file with no (or too big a) limit, else None.
    Clamping instead of blocking: a blocked call gives a weak local model nothing new, so it re-sends
    the identical call until the turn is interrupted. A clamped read returns real lines plus read_file's
    own "showing 1-200 of N lines" continuation hint."""
    path = args.get("path") or args.get("file_path")
    if not path:
        return None
    p = Path(path)
    if not p.is_absolute():
        p = Path(os.environ.get("TERMINAL_CWD") or os.getcwd()) / p
    try:
        size = p.stat().st_size
    except Exception:
        return None
    limit = args.get("limit")
    try:
        limit = int(limit) if limit is not None else None
    except Exception:
        limit = None
    if size > LARGE_FILE_BYTES and (limit is None or limit > MAX_READ_WINDOW):
        return READ_CLAMP_LINES
    return None


BLOCKS_BEFORE_INTERRUPT = 2       # re-sent blocked calls before the turn is interrupted and the goal paused


def _interrupt_stuck_turn(ctx, tool_name: str, a: dict) -> None:
    """The model keeps re-sending a call the guard already blocked: end the turn instead of letting it spin.
    An injected message mid-turn interrupts the agent and runs as the next turn. Hermes does NOT pause the goal
    for this: its pause-on-interrupt is skipped when a real message is queued, so pause it here explicitly."""
    if _turn.get("interrupted"):
        return
    with _lock:
        if _turn.get("rea_inflight"):
            if _turn.get("deferred_interrupt") is None:
                _turn["deferred_interrupt"] = (tool_name, a)
                _log({"guard": "interrupt_deferred", "tool": tool_name, "args": _clip(json.dumps(a), 300),
                      "rea_inflight": len(_turn["rea_inflight"])})
            return
    paused = False
    try:
        mgr = ctx._manager._cli_ref._get_goal_manager()
        if mgr is not None and mgr.is_active():
            mgr.pause(reason="supervisor: blocked-call loop")
            paused = True
    except Exception:
        logger.warning("goal-supervisor: could not pause goal on interrupt", exc_info=True)
    what = f"{tool_name}({_clip(json.dumps(a), 200)})"
    msg = ("[Supervisor] Stopped your turn: you kept re-sending a tool call the guard had already blocked: "
           f"{what}. The goal is paused. Do ONLY this now, with no searches: update MEMORY.md with what you were "
           "looking for, what the searches returned, Current State and one Session Log line. Then say in one "
           "paragraph what you need next. The user will resume the goal.")
    try:
        ok = ctx.inject_message(msg)
    except Exception:
        ok = False
    _turn["interrupted"] = ok   # if injection failed, blocking every later call would just spin the turn
    _log({"guard": "interrupt", "tool": tool_name, "args": _clip(json.dumps(a), 300), "injected": ok,
          "paused": paused})
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with ESCALATIONS_FILE.open("a", encoding="utf-8") as f:
            f.write(f"\n## {time.strftime('%Y-%m-%d %H:%M')} — turn interrupted (blocked-call loop)\n{what}\n")
    except Exception:
        pass
    _notify("Hermes goal paused — tool loop", f"Agent kept re-sending blocked call {what}")
    _say(f"🛑 Supervisor guard: agent kept re-sending a blocked call; interrupting and pausing the goal.")


def _make_pre_tool_call(ctx):
    def _on_pre_tool_call(tool_name=None, args=None, tool_call_id=None, **_kw):
        if os.environ.get("GOAL_SUPERVISOR_CHILD") or DISABLED_FLAG.exists() or not tool_name:
            return None
        a = _args_dict(args)
        if _turn.get("interrupted"):
            return {"action": "block", "message": "[Supervisor guard] Turn is being stopped; no more tool calls."}
        clamp = _large_read_clamp(a) if tool_name == "read_file" else None
        key = _call_key(tool_name, a)
        n = _turn["calls"].get(key, 0)
        if n >= _repeat_limit(tool_name):
            prev = _turn["previews"].get(key, "")
            _log({"guard": "repeat", "tool": tool_name, "count": n + 1, "args": _clip(json.dumps(a), 300)})
            return _blocked(ctx, key, tool_name, a, (
                f"[Supervisor guard] Blocked: you already made this exact {tool_name} call {n} times this turn "
                f"with no file edit in between. Last result began: {_clip(prev, 400) or '(not captured)'}\n"
                "Repeating it will not change the answer, and re-sending it again will stop your turn. Use that "
                "result, change the path/pattern/offset, or try a different approach; if you are stuck, record "
                "what you found in MEMORY.md and say what is blocking you."))
        _turn["calls"][key] = n + 1
        if tool_name.startswith(REA_PREFIX):
            with _lock:
                _turn["rea_inflight"].add(tool_call_id or key)
        if clamp is not None:
            _turn.setdefault("alias", {})[_call_key(tool_name, {**a, "limit": clamp})] = key
            _log({"guard": "large_read_clamp", "tool": tool_name, "path": a.get("path"), "limit": clamp})
            return {"action": "modify", "args": {"limit": clamp}}
        return None
    return _on_pre_tool_call


def _blocked(ctx, key: str, tool_name: str, a: dict, message: str) -> dict:
    blocks = _turn.setdefault("blocks", {})
    blocks[key] = blocks.get(key, 0) + 1
    if blocks[key] > BLOCKS_BEFORE_INTERRUPT:
        _interrupt_stuck_turn(ctx, tool_name, a)
    return {"action": "block", "message": message}


def _on_post_tool_call(tool_name=None, args=None, result=None, status=None, tool_call_id=None, ctx=None, **_kw):
    if os.environ.get("GOAL_SUPERVISOR_CHILD") or not tool_name:
        return None
    a = _args_dict(args)
    if tool_name.startswith(REA_PREFIX):
        with _lock:
            _turn["rea_inflight"].discard(tool_call_id or _call_key(tool_name, a))
            deferred = _turn["deferred_interrupt"] if not _turn["rea_inflight"] else None
            if deferred is not None:
                _turn["deferred_interrupt"] = None
        if deferred is not None and ctx is not None:
            _interrupt_stuck_turn(ctx, *deferred)   # the REA call has returned; now stop the loop
    if tool_name in MUTATING_TOOLS and status in (None, "ok", "success", "completed"):
        # An edit is progress: identical re-checks are legitimate again. Not for no-op patches or MEMORY.md
        # notes: the work agent re-sends those between blocked calls, which reset the guard every time.
        noop = '"no_change": true' in str(result or "")
        if not noop and Path(str(a.get("path") or "")).name != "MEMORY.md":
            _turn["calls"].clear()
        return None
    key = _call_key(tool_name, a)
    key = _turn.get("alias", {}).get(key, key)
    _turn["previews"][key] = str(result or "")[:600]
    return None


def _make_turn_start(ctx):
    def on_pre_llm_call(**_kw):
        if os.environ.get("GOAL_SUPERVISOR_CHILD"):
            return None
        _turn["calls"].clear()
        _turn["previews"].clear()
        _turn["blocks"] = {}
        _turn["alias"] = {}
        _turn["interrupted"] = False
        _turn["rea_inflight"] = set()
        _turn["deferred_interrupt"] = None
        _state["mem_hash_at_turn_start"] = _memory_hash()
        if DISABLED_FLAG.exists():
            return None
        cli = getattr(getattr(ctx, "_manager", None), "_cli_ref", None)
        try:
            mgr = cli._get_goal_manager() if cli is not None else None
            if mgr is not None and mgr.is_active():
                return {"context": _memory_reminder()}
        except Exception:
            pass
        return None
    return on_pre_llm_call


# ---------------------------------------------------------------- hook
def _make_hook(ctx):
    def on_post_llm_call(session_id=None, user_message=None, assistant_response=None,
                         conversation_history=None, model=None, **_kw):
        if os.environ.get("GOAL_SUPERVISOR_CHILD") or DISABLED_FLAG.exists():
            return
        cli = getattr(getattr(ctx, "_manager", None), "_cli_ref", None)
        if cli is None or not hasattr(cli, "_pending_input") or not hasattr(cli, "_get_goal_manager"):
            return
        try:
            mgr = cli._get_goal_manager()
        except Exception:
            return
        if mgr is None or not mgr.is_active() or mgr.state is None:
            return
        if not (assistant_response or "").strip():
            return

        t0 = time.monotonic()
        state = mgr.state
        goal_key = f"{session_id}:{state.goal}"
        with _lock:
            if _state["goal_key"] != goal_key:
                _state.update(goal_key=goal_key, consecutive_steers=0, total_steers=0, recent=[])
        cwd = Path(os.environ.get("TERMINAL_CWD") or os.getcwd())
        base = {"session": session_id, "turns_used": state.turns_used}

        history = list(conversation_history or [])
        had_tools = "(no tool calls this turn)" not in _turn_trace(history)
        start_hash, end_hash = _state.get("mem_hash_at_turn_start"), _memory_hash()
        mem_changed = None if start_hash is None or end_hash is None else start_hash != end_hash
        if mem_changed is False and had_tools:
            _state["turns_without_memory"] += 1
        elif mem_changed:
            _state["turns_without_memory"] = 0

        _say("👁  Supervisor reviewing this turn…")
        try:
            prompt = _build_prompt(state, user_message, assistant_response, history, cwd, mem_changed)
            result = _run_supervisor(prompt, cwd, model)
        except subprocess.TimeoutExpired:
            _log(base | {"decision": "continue", "reason": f"supervisor timed out after {SUPERVISOR_TIMEOUT}s (fail-open)"})
            _say("   Supervisor timed out; leaving it to the goal judge.")
            return
        except Exception as exc:
            _log(base | {"decision": "continue", "reason": f"supervisor error (fail-open): {exc}"})
            return

        decision, reason, message = result["decision"], result["reason"], result["message"]
        override = None
        if decision == "steer":
            why = _reserved_hit(message) or _reserved_question_in(assistant_response)
            if why:
                override, decision = f"guardrail: {why}", "escalate"
                message = (f"The supervisor wanted to steer with:\n> {message}\n\n"
                           f"but this touches a decision reserved for you. Work agent's last reply (tail):\n"
                           f"> {_clip(assistant_response, 1200)}")
            elif (not had_tools and _state["consecutive_steers"] >= MAX_CONSECUTIVE_STEERS - 1) or _state["total_steers"] >= MAX_STEERS_PER_GOAL:
                override, decision = "guardrail: agent stalled (no tool calls) across repeated steers", "escalate"
                message = f"The agent has stalled without making tool calls across several steers. Last proposed steer:\n> {message}\nReason: {reason}"

        # MEMORY.md enforcement (deterministic): a working turn that left MEMORY.md untouched always gets an
        # explicit update order; ignoring it MEMORY_NUDGE_LIMIT times in a row escalates.
        memory_only_after_escalation = False
        if mem_changed is False and had_tools:
            if _state["turns_without_memory"] > MEMORY_NUDGE_LIMIT and decision != "escalate":
                override, decision = "guardrail: agent ignored repeated MEMORY.md update orders", "escalate"
                message = (f"MEMORY.md has not been updated for {_state['turns_without_memory']} working turns "
                           f"despite supervisor orders. Last reply (tail):\n> {_clip(assistant_response, 800)}")
            elif decision == "continue":
                decision, message = "steer", _memory_order(result.get("memory", ""))
                reason = f"{reason} | MEMORY.md not updated this turn"
            elif decision == "steer":
                message = _memory_order(result.get("memory", "")) + "\n\nThen: " + message
            else:
                memory_only_after_escalation = True

        # Supervisor may propose documenting a new sub-phase (goal_md) and extending the worker's goal
        # (subgoal). A milestone/goal SCOPE change stays the user's call -> escalate, never auto-apply.
        proposed_goal_md = result.get("goal_md", "").strip()
        proposed_subgoal = result.get("subgoal", "").strip()
        if (proposed_goal_md or proposed_subgoal) and _scope_change(proposed_goal_md + "\n" + proposed_subgoal):
            if decision != "escalate":
                override, decision = "guardrail: milestone/goal scope change needs the user", "escalate"
                message = ("The supervisor proposed a change to the milestone/goal scope, which is yours to decide:\n"
                           f"> goal.md: {_clip(proposed_goal_md, 500)}\n> worker goal: {_clip(proposed_subgoal, 500)}")
            proposed_goal_md = proposed_subgoal = ""   # never auto-apply a scope change

        if time.monotonic() - t0 > ACT_DEADLINE:
            _log(base | {"decision": "continue", "reason": "acted too late (fail-open)", "proposed": decision})
            return

        _log(base | {"decision": decision, "reason": reason, "message": message, "override": override,
                     "parse_failed": result.get("_parse_failed", False), "exit": result.get("_exit"),
                     "memory_changed": mem_changed, "turns_without_memory": _state["turns_without_memory"],
                     "secs": round(time.monotonic() - t0, 1)})
        with _lock:
            _state["recent"].append(f"turn {state.turns_used}: {decision} — {_clip(reason, 200)}")
            if decision == "steer" and not had_tools:
                # A stall (steered with no tool calls) counts toward the loop guard. A steer after real
                # tool calls is a productive pivot between leads, not a loop — reset the counter.
                _state["consecutive_steers"] += 1
            else:
                _state["consecutive_steers"] = 0
            if decision == "steer":
                _state["total_steers"] += 1   # absolute backstop (MAX_STEERS_PER_GOAL) counts every steer

        plan_notes = []
        if decision in ("continue", "steer"):
            if proposed_goal_md and _document_subphase(proposed_goal_md):
                plan_notes.append("documented a sub-phase in goal.md")
            if proposed_subgoal and _add_worker_subgoal(mgr, proposed_subgoal):
                plan_notes.append("added a subgoal to the worker goal (appears in its next continuation prompt)")
        if plan_notes:
            _say("📝 Supervisor updated the plan: " + "; ".join(plan_notes))
            _log(base | {"plan_update": plan_notes, "goal_md": _clip(proposed_goal_md, 300),
                         "subgoal": _clip(proposed_subgoal, 300)})
            if decision == "steer":
                message = message + "\n\n[Supervisor plan update: " + "; ".join(plan_notes) + "]"

        if decision == "continue":
            _say(f"✓ Supervisor: on track — {_clip(reason, 300)}")
        elif decision == "steer":
            if _steer(cli, message):
                _say(f"↪ Supervisor steering: {_clip(message, 400)}")
        else:
            _escalate(cli, mgr, override or reason or "supervisor asked for user input", message or reason)
            if memory_only_after_escalation and _steer(cli, _memory_order(result.get("memory", ""), only=True)
                                                       + "\nAlso add the open question under 'Questions for the user'."):
                _say("   Queued one MEMORY.md-only turn so the state is recorded before you answer.")

    return on_post_llm_call


def _make_command():
    def handle(raw_args: str = ""):
        arg = (raw_args or "").strip().lower()
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if arg == "off":
            DISABLED_FLAG.touch()
            return "Goal supervisor OFF (the stock goal judge still runs)."
        if arg == "on":
            DISABLED_FLAG.unlink(missing_ok=True)
            return "Goal supervisor ON."
        status = "OFF" if DISABLED_FLAG.exists() else "ON"
        recent = "\n".join(_state["recent"][-5:]) or "(no reviews yet this session)"
        return (f"Goal supervisor: {status} (profile '{SUPERVISOR_PROFILE}', timeout {SUPERVISOR_TIMEOUT}s)\n"
                f"Steers: {_state['consecutive_steers']} consecutive, {_state['total_steers']} this goal\n"
                f"Working turns without a MEMORY.md update: {_state['turns_without_memory']}\n"
                f"{recent}\nLog: {LOG_FILE}\nEscalations: {ESCALATIONS_FILE}\nUsage: /supervisor [on|off|status]")
    return handle


def register(ctx):
    ctx.register_hook("pre_llm_call", _make_turn_start(ctx))
    ctx.register_hook("pre_tool_call", _make_pre_tool_call(ctx))
    ctx.register_hook("post_tool_call", lambda **kw: _on_post_tool_call(ctx=ctx, **kw))
    ctx.register_hook("post_llm_call", _make_hook(ctx))
    ctx.register_command("supervisor", _make_command(),
                         description="Goal supervisor: show status, or turn it on/off", args_hint="[on|off|status]")