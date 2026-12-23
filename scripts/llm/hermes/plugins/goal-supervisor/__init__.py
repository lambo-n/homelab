"""goal-supervisor: a second Hermes agent that reviews each /goal turn of the work agent.

Runs in the Hermes gateway, which owns every session of the profile (classic CLI, TUI, Desktop, phone), several at a
time; all state here is per session (_session).

Flow:
  post_llm_call (end of a work turn, before the goal judge runs)
    -> if a /goal is active, build a turn record and run
       hermes -p supervisor -z <prompt> -t todo   (no file/terminal tools)
    -> decision:
       continue : do nothing; the normal goal judge decides what happens next
       steer    : held for the session; GoalManager.evaluate_after_turn hands it back as the next turn's
                  prompt instead of calling the judge (_goal_hooks)
       escalate : pause the goal, desktop-notify the user, append to escalations.md

Guardrail (deterministic, on top of the supervisor's own instructions): a steer that touches a topic
reserved for the user is converted to an escalation, as is a steer that answers a work-agent question
about such a topic. Repeated steers also escalate (no loops), as does one turn focus kept for
FOCUS_ESCALATE_TURNS turns.

Per project, beside MEMORY.md and goal.md in the work agent's cwd (both optional):
  goal-supervisor.json  {"reserved": [["<regex>", "<why>"], ...], "reserved_allow": ["<reason-or-regex>", ...]}:
                        more topics only the user decides, plus built-in rule/phrase suppressions; also the
                        git settings ("git", "commit_exclude", "push", "push_exclude", ...)
  goal-supervisor.md    standing decisions and extra escalation rules, put into every review prompt

Thinking sessions (the llama-think provider, enable_thinking: true) are reviewed only when a turn shows trouble
(_trouble_signals) or after THINKING_REVIEW_EVERY clean turns; a clean turn skips the review and clears the
focus, so a thinking worker follows goal.md's plan itself. The guards and the stock judge run every turn.

Fail-open: any error, timeout or unparseable reply means "continue" (the stock judge runs as usual).
The focus then stays as it was, and the judge, seeing one turn, can't tell the agent is repeating it, so
MAX_CONSECUTIVE_FAILOPEN reviews in a row that time out, error or act too late escalate.

Git (when the work agent's cwd is in a git repo with a commit): every turn is snapshotted under
refs/goal-checkpoints/ before the review; the review's "commit" (yes | wip | no) or a hard cap (GIT_FORCE_TURNS
snapshots / GIT_FORCE_LINES lines) turns the snapshots since the last commit into one commit, never on main/master or
a detached HEAD, with a deny list for secrets, big files and submodules. See _git_checkpoint. With "push": true in
goal-supervisor.json, finished work is also squashed to a goal-review/ branch with a draft PR. See _push_for_review.

Tool-call guard (pre_tool_call): identical calls past a per-turn limit are blocked; re-sending a blocked call
puts a nudge into the running turn after the tool batch (agent.steer, which never stops a running tool), and the
FORCE_END_AFTER_NUDGES-th nudge in a row for the same call ends the turn with Hermes' max-iterations summary
instead, so the supervisor reviews it and steers away from the call.
Relies on Hermes internals (GoalManager.evaluate_after_turn, agent.steer, agent.iteration_budget) of the pinned
Hermes version.
"""
from __future__ import annotations

import contextvars
import functools
import json
import logging
import fnmatch
import hashlib
import math
import os
import re
import shutil
import subprocess
import threading
import time
import weakref
from pathlib import Path

from hermes_constants import get_default_hermes_root

logger = logging.getLogger("goal-supervisor")

STATE_DIR = get_default_hermes_root() / "goal-supervisor"
LOG_FILE = STATE_DIR / "log.jsonl"
ESCALATIONS_FILE = STATE_DIR / "escalations.md"
DISABLED_FLAG = STATE_DIR / "disabled"

SUPERVISOR_PROFILE = os.environ.get("GOAL_SUPERVISOR_PROFILE", "supervisor")
SUPERVISOR_TIMEOUT = int(os.environ.get("GOAL_SUPERVISOR_TIMEOUT", "240"))   # < plugins.hook_callback_timeout
ACT_DEADLINE = SUPERVISOR_TIMEOUT + 30          # never act after the hook worker may have been abandoned
MAX_CONSECUTIVE_STEERS = 3
MAX_STEERS_PER_GOAL = 40   # absolute backstop; only stalls now count toward the consecutive loop guard
MAX_CONSECUTIVE_FAILOPEN = 3   # reviews in a row that time out, error or act too late before escalating
PROMPT_CAP = 90_000                             # stays under the 128 KiB single-argv limit

# ---------------------------------------------------------------- guardrail patterns
# Topics only the user may decide, on any project. A project adds its own in goal-supervisor.json ("reserved")
# and can suppress built-in rules or safe terms with "reserved_allow".
_RESERVED = [
    (r"\bsudo\b|/proc/sys/|\bsysctl\b|\bsetcap\b|system[- ]wide|\bpacman\s+-S|\byay\s+-S|\bapt(-get)?\s+install", "sudo / system-wide settings"),
    (r"(?<![.\w-])(?:re-?)?(?:sign[- ]in|login|log-in)(?![-\w])(?!\s+(?:chain|path|flow|check|handler|emitter|endpoint|state|status|message|string|literal|table|rodata|xref|disasm|code|logic|fn|function|bug|issue|error))"
     r"|(?<![.\w-])\blog\s+in(?![-\w])(?!\s+(?:/|~|\.|the\b|a\b|an\b|this\b|that\b|which\b|file\b|dir\b|output\b|stderr\b|stdout\b|question\b|lines?\b|entr(?:y|ies)\b|tail\b|memory\b|real\b|is\b|was\b|has\b|shows?\b|contains?\b|chain\b|path\b|flow\b|check\b|handler\b|state\b|status\b|message\b|string\b|literal\b|table\b|rodata\b|xref\b|disasm\b|code\b|logic\b|fn\b|function\b|bug\b|issue\b|error\b))"
     r"|\b(?:enter|provide|supply|paste|give|send|share|ask\s+(?:the\s+user|you)\s+for|use\s+(?:your|the\s+user'?s)|extract|dump|steal|read)\s+[^.\n]{0,35}\b(?:passwords?|cookies?|api[- ]?keys?|credentials?|secret[- ]?keys?|private[- ]?keys?|auth[- ]?tokens?|bearer[- ]?tokens?|session[- ]?tokens?|refresh[- ]?tokens?|access[- ]?tokens?|keyring|secret[- ]service)\b"
     r"|\b(?:your|user'?s)\s+(?:account|credentials?|passwords?|cookies?|api[- ]?keys?|tokens?)\b"
     r"|\b(?:passwords?|api[- ]?keys?|cookies?)\b(?=\s*(?:[?.,!]|$|for\b|to\b|from\b|in\b))",
     "account / credentials"),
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
    """The work session's directory. The gateway's own cwd is the install root, shared by every session."""
    return Path(_session()["cwd"] or os.getcwd())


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


def _project_reserved_allow() -> tuple[set[str], list]:
    """Built-in rule/term suppressions from goal-supervisor.json "reserved_allow"."""
    raw = _project_config().get("reserved_allow") or []
    if not isinstance(raw, list):
        return set(), []
    builtin_reasons = {why.lower() for _, why in _RESERVED}
    reasons, patterns = set(), []
    for item in raw:
        s = str(item or "").strip()
        if not s:
            continue
        if s.lower() in builtin_reasons:
            reasons.add(s.lower())
        else:
            try:
                patterns.append(re.compile(s, re.I))
            except re.error:
                logger.warning("goal-supervisor: bad reserved_allow pattern: %r", s)
    return reasons, patterns


_QUESTION_RE = re.compile(
    r"\?|\b(?:should|shall|may|can)\s+i\b|\b(?:do|would)\s+you\s+(?:want|like|prefer)\b"
    r"|\b(?:your\s+call|let\s+me\s+know"
    r"|need(?:s|ing)?\s+(?:your\s+)?(?:approval|permission|confirmation|input|greenlight|go[- ]ahead)"
    r"|waiting\s+(?:for|on)\s+(?:you|your\s+(?:approval|permission|confirmation|input))"
    r"|please\s+(?:confirm|approve)|confirm\s+(?:whether|that|if|before|with\s+me))\b",
    re.I,
)


def _reserved_hit(text: str) -> str | None:
    s = text or ""
    allow_reasons, allow_res = _project_reserved_allow()
    masked = s
    for rx in allow_res:
        masked = rx.sub(lambda m: " " * len(m.group(0)), masked)
    for rx, why in _RESERVED_RE:
        if why.lower() not in allow_reasons and rx.search(masked):
            return why
    for rx, why in _project_reserved():
        if rx.search(s):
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


def _fresh_state() -> dict:
    return {"goal_key": None, "consecutive_steers": 0, "total_steers": 0, "recent": [],
            "mem_hash_at_turn_start": None, "turns_without_memory": 0, "consecutive_failopen": 0,
            "memory_due": None,   # {"reason", "hash", "reads", "blocks"}: see _memory_due_block
            "calls_since_memory": 0, "mem_hash_seen": None,
            "banned": {},   # call key -> tool name: calls that set off a stuck nudge, across turns
            "reviewed": set(),   # goal keys the supervisor has reviewed at least once (this process)
            "skipped_in_row": 0}   # thinking sessions: clean turns in a row whose review was skipped


def _fresh_turn() -> dict:
    return {"calls": {}, "previews": {}, "blocks": {}, "alias": {}, "failed": 0,
            "nudged": False,        # a nudge went into this turn
            "nudge_request": None,  # the model request whose tool batch set it off: one stuck nudge per batch
            "ending": False}        # _force_end_turn used up the budget: block the rest of the batch


def _fresh_session(key: str = "") -> dict:
    return {"key": key, "id": "", "cwd": "", "agent": None, "state": _fresh_state(), "turn": _fresh_turn()}


MAX_SESSIONS = 64
_sessions: dict[str, dict] = {}   # oldest first
_no_session = _fresh_session()
_current: contextvars.ContextVar = contextvars.ContextVar("goal_supervisor_session", default=None)


def _session() -> dict:
    return _current.get() or _no_session


class _PerSession:
    """The calling session's "state" or "turn" dict, under the name of a plain module dict."""

    def __init__(self, slot: str):
        self._slot = slot

    def _dict(self) -> dict:
        return _session()[self._slot]

    def __getitem__(self, k):
        return self._dict()[k]

    def __setitem__(self, k, v):
        self._dict()[k] = v

    def get(self, k, default=None):
        return self._dict().get(k, default)

    def pop(self, k, default=None):
        return self._dict().pop(k, default)

    def update(self, **kw):
        self._dict().update(kw)


_state, _turn = _PerSession("state"), _PerSession("turn")
_ctx = None   # the PluginContext, set by register()


def _enter(session_id=None) -> bool:
    """Make the session this hook fired for the current one. False when the plugin stays out of it: a detached
    fork (background review, side question) runs in a copy of the turn's context, and is not the work agent.

    Keyed by the gateway's session key, which survives the session-id change of a compression; a delegated child
    shares its parent's key, so it goes by its own session id."""
    if os.environ.get("GOAL_SUPERVISOR_CHILD"):
        return False
    from agent.subagent_lifecycle import get_active_subagent_parent
    from hermes_cli.plugin_session import fork_origin, in_delegated_child, session_cwd, session_key
    if fork_origin():
        return False
    key = ("" if in_delegated_child() else session_key()) or str(session_id or "")
    with _lock:
        s = _sessions.pop(key, None) or _fresh_session(key)
        _sessions[key] = s
        while len(_sessions) > MAX_SESSIONS:
            _sessions.pop(next(iter(_sessions)))
    s["cwd"] = session_cwd() or s["cwd"]
    if session_id:
        s["id"] = str(session_id)
    agent = get_active_subagent_parent()
    if agent is not None:
        s["agent"] = weakref.ref(agent)
    _current.set(s)
    return True


def _agent():
    ref = _session()["agent"]
    return ref() if ref is not None else None


def _goal_manager():
    """The session's GoalManager, read from the store (the classic CLI's own is a proxy for the same row)."""
    if not _session()["id"]:
        return None
    from hermes_cli.goals import GoalManager
    return GoalManager(session_id=_session()["id"])


FOCUS_FILE = STATE_DIR / "focus.json"
ESCALATION_STATE_FILE = STATE_DIR / "last_escalation.json"
FOCUS_MAX_TURNS = 4   # turns on one unchanged focus before the review record flags it as too big
FOCUS_ESCALATE_TURNS = FOCUS_MAX_TURNS + 2   # turns on one unchanged focus before it escalates


def _goal_key(goal) -> str:
    return f"{_session()['key']}:{goal}"


FOCUS_KEEP = 50   # goals whose focus is kept in focus.json


def _read_json_map(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {k: v for k, v in data.items() if isinstance(v, dict)}
    except Exception:
        return {}


def _atomic_write_json_map(path: Path, entries: dict, keep: int = FOCUS_KEEP) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(list(entries.items())[-keep:]), ensure_ascii=False, indent=1),
                   encoding="utf-8")
    tmp.replace(path)


def _write_json_map(path: Path, key: str, value: dict | None, keep: int = FOCUS_KEEP) -> None:
    try:
        with _lock:
            entries = _read_json_map(path)
            entries.pop(key, None)
            if value is not None:
                entries[key] = value
            _atomic_write_json_map(path, entries, keep)
    except Exception:
        logger.debug("goal-supervisor: %s write failed", path.name, exc_info=True)


def _read_focuses() -> dict:
    return _read_json_map(FOCUS_FILE)


def _current_focus(goal_key: str) -> dict | None:
    """The supervisor's focus for this goal: {"task", "check", "adjust", "turns", "set_at"}, see _turn_focus_block."""
    f = _read_focuses().get(goal_key)
    return f if f and f.get("task") else None


def _save_focus(goal_key: str, f: dict | None) -> None:
    _write_json_map(FOCUS_FILE, goal_key, f)


def _save_escalation(goal_key: str, esc: dict | None) -> None:
    _write_json_map(ESCALATION_STATE_FILE, goal_key, esc)


def _pop_escalation(goal_key: str) -> dict | None:
    try:
        with _lock:
            entries = _read_json_map(ESCALATION_STATE_FILE)
            esc = entries.pop(goal_key, None)
            if esc is not None:
                _atomic_write_json_map(ESCALATION_STATE_FILE, entries)
            return esc
    except Exception:
        logger.debug("goal-supervisor: %s pop failed", ESCALATION_STATE_FILE.name, exc_info=True)
        return None


def _escalation_context_block(esc: dict, *, active: bool) -> str:
    status_note = ("The goal was resumed; use this context and the user's message to proceed."
                   if active else
                   "The goal is currently PAUSED waiting on the user. If the user is asking why the goal "
                   "paused or what is needed, explain this escalation directly.")
    text = (f"[Supervisor escalation notice] At {esc.get('ts') or '?'}, the goal supervisor paused this /goal.\n"
            f"Reason: {esc.get('why') or '(unspecified)'}\n")
    if esc.get("question"):
        text += f"Escalation details / question for the user:\n{esc['question']}\n"
    return text + status_note


def _first_turn_brief(goal: str) -> str:
    """Turn 1 of a goal has no supervisor focus yet (the first review runs after it). Without one, a local
    model tends to attempt the whole goal at once; this fixed brief scopes the turn with no extra model call."""
    return ("[Supervisor brief for the FIRST turn of this goal] The overall goal is: " + _clip(goal, 300) + "\n"
            "Don't try to do all of it this turn. First read "
            f"{_goal_md_path()} and {_memory_path()} if they exist. Then do only the first unfinished step of "
            "goal.md's plan (or, with no plan, the single smallest step that produces evidence toward the goal), and "
            "check it. Update MEMORY.md (create it if missing: Current State, Verified Findings, Confirmed Dead Ends, "
            "Session Log) and end the turn with what you found. From the next turn on, the supervisor gives you one "
            "task per turn.")


def _turn_focus_block(f: dict, goal: str) -> str:
    """Per-turn brief for the work agent: the overall goal stays as set; this turn does one scoped task."""
    text = ("[Supervisor focus for THIS turn] The overall goal is unchanged: " + _clip(goal, 300) + "\n"
            f"This turn, do only this task: {f['task']}\n")
    if f.get("check"):
        text += f"Done when: {f['check']}\n"
    text += ("Stay inside this task: don't re-check, re-read or start other parts of the goal this turn. When it is "
             "done and checked, update MEMORY.md and end the turn with what you found; the supervisor picks the next "
             "task. If the task turns out wrong, impossible, or needs a decision from the user, say why in your reply "
             "and end the turn instead of working around it.")
    return text


def _memory_path() -> Path:
    return _project_dir() / "MEMORY.md"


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


def _say(msg: str, after_turn: bool = False) -> bool:
    """A status line in the session, wherever it is open. after_turn: the turn's own status line is gone by then, so
    it is posted as a message (the classic CLI prints it at its next turn end)."""
    agent = None if after_turn else _agent()
    try:
        if agent is not None:
            agent._emit_status(msg)
            return True
        return bool(_ctx is not None and _ctx.post_message(msg).ok)
    except Exception:
        logger.debug("goal-supervisor: could not show %r", msg, exc_info=True)
        return False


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


# Hermes' toolless summary request at the end of a turn out of iterations (a forced end, see _force_end_turn); it is
# a user-role message, but the turn's tool calls before it still belong to the turn.
_SUMMARY_REQUEST_PREFIX = "You've reached the maximum number of tool-calling iterations"


def _turn_trace(history: list, limit: int = 9000) -> str:
    """Tool calls and results since the last real user message."""
    start = 0
    for i in range(len(history) - 1, -1, -1):
        m = history[i] or {}
        if (m.get("role") == "user" and m.get("display_kind") != "steer"   # a nudge inside the turn
                and not str(m.get("content") or "").startswith(_SUMMARY_REQUEST_PREFIX)):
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


def _focus_status(f: dict | None) -> str:
    if not f:
        return "(none yet: this turn worked from the plain goal prompt. Set a focus for the next turn.)"
    s = f"Task: {f['task']}\nDone when: {f.get('check') or '(not given)'}\nTurns on this focus: {f.get('turns', 0)}"
    if f.get("turns", 0) >= FOCUS_MAX_TURNS:
        s += (f"\nThis focus has run {f['turns']} turns without being replaced: it is probably too big or wrong. "
              "Split it into a smaller step or change it.")
    return s


def _forced_end_block(forced: dict | None) -> str:
    if not forced:
        return ""
    return (f"""
## This turn was FORCE-ENDED by the tool-call guard
The agent kept re-sending this blocked call after {forced['nudges']} nudges in a row told it to change approach:
  {forced['tool']}({forced['args']})
The guard ended the turn, and the final reply below is the summary Hermes asked for. Do not let the next turn run this
call again: set a focus that takes a different approach or the next step of the plan, and name the call as ruled out
in your message.
""")


def _build_prompt(state, user_message: str, response: str, history: list, cwd: Path, mem_changed: bool | None = None,
                  focus: dict | None = None, forced: dict | None = None, git: dict | None = None) -> str:
    recent = "\n".join(f"- {r}" for r in _state["recent"][-5:]) or "- (none yet)"
    prompt = f"""You are reviewing ONE finished turn of the work agent's /goal run. Reply with ONLY the JSON object described in your instructions.

## Goal state
{_goal_summary(state)}

## Supervisor decisions so far this goal
{recent}
Consecutive steers so far: {_state['consecutive_steers']} (more than {MAX_CONSECUTIVE_STEERS - 1} in a row is auto-escalated).

## Message that started this turn
{_clip(user_message or '', 2500)}

## Turn focus you set last review (what this turn was asked to do)
{_focus_status(focus)}

## Tool calls this turn
{_turn_trace(history)}
{_forced_end_block(forced)}
## Work agent's final reply this turn
{_clip(response or '', 7000)}

## MEMORY.md status (checked by hashing the file at turn start and end)
{_memory_status(mem_changed)}

## MEMORY.md (work agent's progress file)
{_read(cwd / 'MEMORY.md', 14000)}

## goal.md
{_read(cwd / 'goal.md', 9000)}
"""
    prompt += _git_block(git)
    rules = cwd / "goal-supervisor.md"
    if rules.exists():
        prompt += f"""
## Project rules for the supervisor (goal-supervisor.md)
{_read(rules, 8000)}
"""
    return prompt[:PROMPT_CAP]


# ---------------------------------------------------------------- supervisor call
SUPERVISOR_MODE = os.environ.get("GOAL_SUPERVISOR_MODE", "direct")   # direct | agent
SUPERVISOR_SOUL = get_default_hermes_root() / "profiles" / SUPERVISOR_PROFILE / "SOUL.md"


def _run_supervisor(prompt: str, cwd: Path, model: str | None = None) -> dict:
    """One review. "direct" (default) is a single tool-free completion through Hermes' auxiliary client, the way
    the stock goal judge is called. "agent" runs the supervisor profile as a one-shot agent; with even one
    toolset (todo) the local model sometimes loops on tool calls and never prints its JSON (1/4 of live reviews
    on the original prompt, 3/7 with the focus fields, 2026-12-11). Direct falls back to agent on any error."""
    if SUPERVISOR_MODE == "direct":
        t0 = time.monotonic()
        try:
            return _run_supervisor_direct(prompt, cwd)
        except Exception as exc:
            if time.monotonic() - t0 > 60:
                # A slow failure (timeout) leaves no budget for a second full review: fail open instead.
                raise subprocess.TimeoutExpired("supervisor-direct", SUPERVISOR_TIMEOUT) from exc
            logger.warning("goal-supervisor: direct review failed (%s); falling back to the agent run", exc)
    return _run_supervisor_agent(prompt, cwd, model)


def _run_supervisor_direct(prompt: str, cwd: Path) -> dict:
    from agent.auxiliary_client import call_llm
    system = SUPERVISOR_SOUL.read_text(encoding="utf-8")
    agents_md = cwd / "AGENTS.md"
    if agents_md.exists():   # the agent run had the project's AGENTS.md in context; keep that
        system += "\n\n## AGENTS.md (the project's rules, user-owned)\n" + _read(agents_md, 12000)
    resp = call_llm(   # auxiliary.goal_judge routing: same llama preset as the worker, no model swap
        task="goal_judge",
        messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        temperature=0.3, max_tokens=3000, timeout=SUPERVISOR_TIMEOUT,
    )
    text = (resp.choices[0].message.content or "") if getattr(resp, "choices", None) else ""
    return _parse(text) | {"_exit": 0, "_raw": text[-1500:], "_stderr": "", "_mode": "direct"}


def _run_supervisor_agent(prompt: str, cwd: Path, model: str | None = None) -> dict:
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
                        "subgoal": str(obj.get("subgoal", ""))[:600],
                        "focus": str(obj.get("focus", "") or "")[:700],
                        "focus_check": str(obj.get("focus_check", "") or "")[:400],
                        "goal_adjust": (str(obj.get("goal_adjust", "") or "none").strip().lower()
                                        if str(obj.get("goal_adjust", "")).strip().lower() in ("none", "slight", "significant")
                                        else "none"),
                        "commit": (str(obj.get("commit", "") or "no").strip().lower()
                                   if str(obj.get("commit", "")).strip().lower() in ("yes", "wip", "no") else "no"),
                        "commit_message": str(obj.get("commit_message", "") or "")[:2000]}
    return {"decision": "continue", "reason": "unparseable supervisor reply (fail-open)", "message": "", "memory": "",
            "goal_md": "", "subgoal": "", "focus": "", "focus_check": "", "goal_adjust": "none", "commit": "no",
            "commit_message": "", "_parse_failed": True}


# ---------------------------------------------------------------- actions
def _escalate(mgr, why: str, question: str) -> None:
    reason = f"supervisor escalation: {why}"[:300]
    try:
        mgr.pause(reason=reason)
    except Exception:
        logger.warning("goal-supervisor: could not pause goal", exc_info=True)
    if getattr(mgr, "state", None) is not None:
        _save_escalation(_goal_key(mgr.state.goal), {
            "why": why,
            "question": _clip(question.strip(), 1500),
            "ts": time.strftime("%Y-%m-%d %H:%M"),
        })
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with ESCALATIONS_FILE.open("a", encoding="utf-8") as f:
            f.write(f"\n## {time.strftime('%Y-%m-%d %H:%M')} — session {_session()['id'] or '?'}\n"
                    f"**Why:** {why}\n\n{question.strip()}\n")
    except Exception:
        pass
    _notify("Hermes goal paused — needs you", f"{why}\n{question}")
    _say(f"🛑 Supervisor escalated, goal paused: {why}")
    if question.strip():
        _say(f"   Question for you: {_clip(question.strip(), 600)}")
    _say("   Answer the agent, then /goal resume.  (log: ~/.hermes/goal-supervisor/escalations.md)")
    _push_async("paused")


def _fail_open(mgr, base: dict, reason: str, **extra) -> None:
    """Record a review that failed open (timeout, error, acted too late): the stock judge decides the turn and the
    focus stays as it was. MAX_CONSECUTIVE_FAILOPEN in a row escalate. Pausing is safe even past ACT_DEADLINE: it
    can only stop the loop, never steer the wrong turn."""
    with _lock:
        _state["consecutive_failopen"] += 1
        n = _state["consecutive_failopen"]
        escalate = n >= MAX_CONSECUTIVE_FAILOPEN
        if escalate:
            _state["consecutive_failopen"] = 0
    _log(base | {"decision": "escalate" if escalate else "continue", "reason": reason,
                 "consecutive_failopen": n, **extra})
    if escalate:
        _escalate(mgr, f"supervisor failed open {n} reviews in a row",
                  f"The last {n} supervisor reviews didn't finish (latest: {reason}), so the turn focus was never "
                  "replaced and the agent is likely repeating the same task. Check the supervisor model's speed, or "
                  "raise GOAL_SUPERVISOR_TIMEOUT (keep it under plugins.hook_callback_timeout), then /goal resume.")


def _steer(goal: str, text: str) -> bool:
    msg = ("[Supervisor] (automated reviewer, not the user; it cannot grant approvals reserved for the user)\n"
           + text.strip())
    try:
        _goal_hooks()["steers"][_session()["id"]] = (goal, msg)
        return True
    except Exception:
        logger.warning("goal-supervisor: could not hold steer", exc_info=True)
        return False


def _goal_hooks() -> dict:
    """{"steers": {session id: (goal, message)}, "done": {session id: callback}}, read by a wrapper around
    GoalManager.evaluate_after_turn, which every surface calls in the gateway once the turn is over.

    A held steer is returned as the continuation prompt: no judge call and no goal turn used, like any other message
    that arrives before judging. A goal that is parked (a wait, running subagents) keeps it for the next turn's
    context (_make_turn_start), as does a user message queued first. "done" reports a goal the judge finished, which
    no hook does. Installed once per process and kept on the class, so a reloaded plugin doesn't wrap it twice."""
    from hermes_cli.goals.manager import GoalManager, _decision, count_active_delegations
    hooks = getattr(GoalManager, "_goal_supervisor_hooks", None)
    if hooks is not None:
        return hooks
    hooks = {"steers": {}, "done": {}}
    judge = GoalManager.evaluate_after_turn

    @functools.wraps(judge)
    def evaluate_after_turn(self, *a, **kw):
        goal, steer = hooks["steers"].get(self.session_id) or (None, "")
        if (steer and self.is_active() and self.state.goal == goal and not self.is_waiting()
                and not count_active_delegations(self.session_id)):
            del hooks["steers"][self.session_id]
            return _decision("active", True, steer, "continue", "supervisor steer", "↪ Continuing with the supervisor's steer")
        decision = judge(self, *a, **kw)
        if isinstance(decision, dict) and decision.get("status") == "done" and decision.get("verdict") != "inactive":
            done = hooks["done"].pop(self.session_id, None)
            if done is not None:
                done()
        return decision
    GoalManager.evaluate_after_turn = evaluate_after_turn
    GoalManager._goal_supervisor_hooks = hooks
    return hooks


def _goal_md_path() -> Path:
    return _project_dir() / "goal.md"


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


def _memory_order(suggestion: str) -> str:
    text = ("MEMORY.md was not updated this turn. A /goal run updates it after every discovery or failed "
            f"approach and before ending a turn. Your FIRST tool call must be patch on {_memory_path()} (read it "
            "once first only if its content is not in your context; don't re-read it after that): overwrite "
            "Current State (phase status + next action), add what this turn verified to Verified Findings (with how "
            "it was verified) or to Confirmed Dead Ends (with evidence), mark unverified claims as hypotheses, and "
            "append one Session Log line with a YYYY-MM-DD HH:MM timestamp.")
    if suggestion.strip():
        text += "\nThe supervisor suggests recording:\n" + suggestion.strip()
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
# The same terminal command with only its numbers changed (addresses, offsets, line ranges): a model that can't
# accept an empty result re-sends it with a nudged range, which the identical-call count never sees (an objdump
# --start-address sweep ran 18 times in one turn, 2026-12-12). Counted per turn, reset by a file edit like the
# identical-call count.
SHAPE_REPEAT_LIMITS = {"terminal": 6}
_NUMBER_RE = re.compile(r"0x[0-9a-fA-F]+|\d+")
# Hermes' compressor shortens old tool-call arguments in place with this marker. A model that copies an earlier
# call re-sends the marker as part of the command: smart approval flags the garbled command, the prompt waits
# for the user, and the copy never does what the original did (2026-12-12).
COMPRESSION_MARKER = "⟪HERMES-CONTEXT-COMPRESSION"

# REA (mcp__rea__*) calls can run for many minutes (Ghidra/JADX analysis), and REA's own remediation asks
# for status polls and retries after a provider_timeout. So REA gets higher identical-call limits. A nudge never
# cuts a running REA call off: agent.steer waits for the tool batch.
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


def _call_key(tool_name: str, args) -> str:
    try:
        a = json.dumps(args if isinstance(args, dict) else json.loads(args or "{}"), sort_keys=True)
    except Exception:
        a = str(args)
    return f"{tool_name}:{a}"


def _shape_key(tool_name: str, a: dict) -> str | None:
    """Key for a call with every number masked, for tools in SHAPE_REPEAT_LIMITS; else None."""
    if tool_name not in SHAPE_REPEAT_LIMITS:
        return None
    cmd = a.get("command")
    if not isinstance(cmd, str) or not _NUMBER_RE.search(cmd):
        return None
    return f"shape:{tool_name}:{_NUMBER_RE.sub('#', cmd)}"


def _is_guard_result(result) -> bool:
    """True for this guard's own block message, which must not become a call's "last result"."""
    return "[Supervisor guard]" in str(result or "")[:200]


def _args_dict(args) -> dict:
    if isinstance(args, dict):
        return args
    try:
        return json.loads(args or "{}")
    except Exception:
        return {}


def _clarify_choices(a: dict) -> list:
    """The offered actions in a clarify call (the decision itself), not the question's context preamble."""
    out = []
    for q in a.get("questions") or []:
        if not isinstance(q, dict):
            continue
        for c in q.get("choices") or q.get("options") or []:
            if isinstance(c, dict):
                out.append(" ".join(str(c.get(k, "")) for k in ("label", "description", "value")))
            else:
                out.append(str(c))
    return out


def _large_read_clamp(args: dict) -> int | None:
    """Limit to impose on a read_file of a large file with no (or too big a) limit, else None.
    Clamping instead of blocking: a blocked call gives a weak local model nothing new, so it re-sends
    the identical call until the turn is ended. A clamped read returns real lines plus read_file's
    own "showing 1-200 of N lines" continuation hint."""
    path = args.get("path") or args.get("file_path")
    if not path:
        return None
    p = Path(path)
    if not p.is_absolute():
        p = _project_dir() / p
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


BLOCKS_BEFORE_NUDGE = 2       # re-sent blocked calls before the agent is nudged
FORCE_END_AFTER_NUDGES = 3    # stuck-call nudges in a row for the same call before the turn is force-ended


def _nudge_turn(msg: str, log_entry: dict, say: str) -> None:
    """Put a message into the running turn, delivered as its own user row after the current tool batch. The turn and
    the goal go on, and no running tool is stopped."""
    agent = _agent()
    try:
        ok = bool(agent is not None and agent.steer(msg))
    except Exception:
        logger.warning("goal-supervisor: could not nudge the turn", exc_info=True)
        ok = False
    _turn["nudged"] = _turn["nudged"] or ok
    _log({**log_entry, "delivered": ok})
    if ok:
        _say(say)


def _nudge_stuck_turn(key: str, tool_name: str, a: dict, request_id) -> None:
    """The model kept re-sending a call the guard already blocked: tell it to checkpoint to MEMORY.md and switch
    approach. The FORCE_END_AFTER_NUDGES-th nudge in a row for the same call ends the turn with a summary instead
    (_force_end_turn). One nudge per model request: the rest of its batch was sent before the model could read it."""
    if request_id and request_id == _turn["nudge_request"]:
        return
    _turn["nudge_request"] = request_id
    _turn["blocks"][key] = 0
    with _lock:
        s = _state.get("stuck_streak") or {}
        n = s.get("n", 0) + 1 if s.get("key") == key else 1
        _state["stuck_streak"] = {"key": key, "n": n}
    if n >= FORCE_END_AFTER_NUDGES and _force_end_turn(tool_name, a, n):
        return
    what = f"{tool_name}({_clip(json.dumps(a), 200)})"
    # After a looser nudge the model re-oriented instead of acting: it re-read MEMORY.md and goal.md and re-ran
    # its old ls/objdump calls, never patching MEMORY.md (6 in a row, 2026-12-12). So the order names the
    # exact next call and forbids the re-orientation.
    reading_memory = tool_name == "read_file" and Path(str(a.get("path") or "")).name == "MEMORY.md"
    msg = ("[Supervisor] You have re-sent the same tool call several times with nothing changing in between: "
           f"{what}. Repeating it will not return anything new.\n"
           + ("You already have MEMORY.md's content; reading it again will not help. "
              if reading_memory else "")
           + f"Your NEXT tool call must be patch on {_memory_path()} (read it once first only if its content is "
           "not in your context): update Current State, record what this lead found or ruled out under Verified "
           "Findings or Confirmed Dead Ends (with evidence), and add one Session Log line. Update goal.md too if "
           "the plan changed.\n"
           "Then continue the goal with a DIFFERENT approach: a different tool, or the next hypothesis in your "
           "plan. Do not re-run any command from before this message, do not re-read files to re-orient, and "
           "never copy an earlier tool call's arguments (Hermes shortens old ones). The goal is still running; "
           "you do not need to wait for the user.")
    _state["banned"][key] = tool_name
    if _goal_active():
        _memory_due_set("the supervisor told you to stop re-sending a call")
    _nudge_turn(msg, {"guard": "nudge", "tool": tool_name, "args": _clip(json.dumps(a), 300)},
                "↪ Supervisor: agent repeated a blocked call; nudged it to checkpoint and switch approach (goal still running).")


def _force_end_turn(tool_name: str, a: dict, n: int) -> bool:
    """End the turn the way Hermes ends one that runs out of iterations: use up this turn's iteration budget
    (Hermes makes a new one each turn), so the loop stops after the current tool batch and the finalizer asks
    the model for a toolless summary of what it found. That summary is the turn's reply: post_llm_call then
    runs a supervisor review with the forced end in its prompt and steers the next turn away from the call.
    False (caller falls back to a nudge) if the agent can't be reached."""
    budget = getattr(_agent(), "iteration_budget", None)
    try:
        with budget._lock:
            budget._used = budget.max_total
    except Exception:
        logger.warning("goal-supervisor: could not exhaust the iteration budget; nudging instead", exc_info=True)
        return False
    _turn["ending"] = True   # block the rest of this tool batch
    args = _clip(json.dumps(a), 300)
    with _lock:
        _state["forced_end"] = {"tool": tool_name, "args": args, "nudges": n - 1}
        _state["stuck_streak"] = None
    _log({"guard": "force_end", "tool": tool_name, "args": args, "nudges": n})
    _say(f"⏹  Supervisor: agent got stuck on the same {tool_name} call (ignored {n - 1} "
         "nudges); ending the turn with a summary, then reviewing it (goal still running).")
    return True


# ---------------------------------------------------------------- tool timeout (post_tool_call)
# Hermes abandons a tool call after the executor deadline (timeouts.tools.sequential_call /
# concurrent_batch, 420 s by default) and reports status="timeout". Two different causes need two different
# fixes, so the supervisor first decides which one it is:
#   foreground_process: the command starts something that keeps running until closed (a game client, GUI app,
#     server, log follower). The call can never return, and while it blocks the agent cannot observe the very
#     behaviour it launched it for. Fix: start it with terminal(background=true) and observe with other calls.
#   hang: a command/tool that should have finished did not (waiting on stdin or a prompt, a lock, the network,
#     an unbounded search). Fix: diagnose, don't re-run it as-is.
# Matched per pipeline segment against "<executable basename> <args>" (env assignments and wrappers stripped), so
# a path or search term that merely mentions e.g. "roblox" or "server" does not count.
_FOREGROUND_PATTERNS = [
    (r"^(wine|wine64|vinegar|sober|steam|scrcpy|gamescope|blender|emulator|mk-0|mk-661|cordial|roblox\S*|\S+\.exe)\b",
     "launches a desktop/game application"),
    (r"^(flatpak\s+run|waydroid\s+(show-full-ui|session\s+start))\b", "launches a desktop application"),
    (r"^((npm|pnpm|yarn|bun)\s+(run\s+)?(dev|start|serve|watch)|vite(?!\s+build)|next\s+dev|uvicorn|gunicorn|llama-server"
     r"|flask\s+run|rojo\s+serve|python3?\s+-m\s+http\.server|\S+\s+runserver|\S*serve)\b", "starts a server"),
    (r"^(docker(-|\s+)compose\s+up|docker\s+run)\b(?!.*\s(-d|--detach)\b)", "runs a container in the foreground"),
    (r"^(socat|nc\s+-\w*l|ssh\b.*\s-\w*[NLR]\b)", "opens a long-lived listener/tunnel"),
    (r"^(tail\s+-\w*[fF]|journalctl\b.*\s-\w*f\b|(adb\s+)?logcat\b(?!.*\s-d\b)|watch\s|inotifywait\b.*\s-\w*m\b|tcpdump|mitm(proxy|dump))"
     r"|\s--(follow|watch)\b", "follows/watches output until stopped"),
    (r"^(sleep\s+inf|ping\b(?!.*\s-c\s)|h?top\b|gdb\b(?!.*--?batch)|strace\b.*\s-p\b)", "runs until stopped"),
]
_FOREGROUND_RE = [(re.compile(p, re.I), why) for p, why in _FOREGROUND_PATTERNS]
_WRAPPERS = {"sudo", "env", "nohup", "exec", "setsid", "stdbuf", "nice", "ionice", "command", "time", "xvfb-run", "dbus-run-session"}
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _segments(cmd: str):
    """(core, display) per pipeline segment: core = "<exe basename> <args>", display = a DISPLAY var was set."""
    import shlex
    for seg in re.split(r"&&|\|\||[;|\n]", cmd):
        try:
            toks = shlex.split(seg)
        except ValueError:
            toks = seg.split()
        display = False
        while toks and (_ENV_ASSIGN.match(toks[0]) or toks[0] in _WRAPPERS or toks[0].startswith("-")):
            display = display or toks[0].startswith(("DISPLAY=", "WAYLAND_DISPLAY="))
            toks = toks[1:]
        if toks and toks[0] not in ("cd", "echo", "export", "pushd", "source", "."):
            yield " ".join([os.path.basename(toks[0])] + toks[1:]), display


def _classify_timeout(tool_name: str, a: dict) -> tuple[str, str]:
    """('foreground_process' | 'hang', evidence) for a tool call the executor abandoned at its deadline."""
    if tool_name == "terminal" and not a.get("background"):
        for core, display in _segments(str(a.get("command") or "")):
            for rx, why in _FOREGROUND_RE:
                m = rx.search(core)
                if m:
                    return "foreground_process", f"the command {why} (`{_clip(core, 80)}`)"
            if display:
                return "foreground_process", f"the command sets DISPLAY/WAYLAND_DISPLAY, i.e. opens a window (`{_clip(core, 80)}`)"
        if a.get("pty"):
            return "foreground_process", "it is an interactive pty session run in the foreground"
    return "hang", "it is not a known long-running launcher, server or follower, so it should have returned"


def _timeout_message(tool_name: str, a: dict, kind: str, evidence: str, secs: float) -> str:
    cmd = str(a.get("command") or "") if tool_name == "terminal" else ""
    what = f"terminal: {_clip(cmd, 300)}" if cmd else f"{tool_name}({_clip(json.dumps(a), 300)})"
    head = (f"[Supervisor] A tool call hit the {secs:.0f} s tool time limit and was abandoned:\n  {what}\n"
            f"Supervisor's determination: {'LONG-RUNNING PROCESS RUN IN THE FOREGROUND' if kind == 'foreground_process' else 'THE TOOL CALL MAY BE MISBEHAVING / HANGING'} — {evidence}.\n\n")
    if kind == "foreground_process":
        body = ("This command starts a process that keeps running until it is closed, so a foreground call can never "
                "return: it blocks you for the whole time limit, and while it blocks you cannot observe or test the "
                "very behaviour you launched it for.\n"
                "Before doing anything else:\n"
                "1. Commit this to MEMORY.md under Verified Findings as a standing rule (this timeout is the evidence): "
                f"\"Running `{_clip(cmd, 160) or tool_name}` in the foreground blocks the tool until the {secs:.0f} s limit; "
                "start it with terminal(background=true) and observe it with separate calls.\" Add one Session Log line.\n"
                f"2. Check whether it is still running from the abandoned call (process_manage(action=\"list\") or "
                "`pgrep -af <name>`) so you don't start a second copy.\n"
                "3. (Re)start it with terminal(background=true) (add notify_on_complete=true only if it exits on its own), "
                "then evaluate its behaviour with separate tool calls while it runs: its log file, "
                "process_manage(action=\"poll\"), screenshots, or the matching MCP tools.\n")
    else:
        body = ("A call that should finish ran for the whole time limit. Do NOT re-run it unchanged.\n"
                "Before moving on:\n"
                "1. Commit this to MEMORY.md under Verified Findings (\"`<call>` hung for the full limit\", with the cause "
                "marked as a hypothesis until you confirm it), plus one Session Log line.\n"
                "2. Diagnose why it hung: is it waiting for input or a prompt (use </dev/null, --yes/--non-interactive), "
                "a lock, the network, a stuck MCP server, or an unbounded search/output (narrow the path, add "
                "`timeout N`, `| head`)? Check whether it is still running and stop only what you started.\n"
                "3. If it is a legitimate bounded job that just needs more than the limit, run it with "
                "terminal(background=true, notify_on_complete=true) and poll it instead of waiting in the foreground.\n")
    return head + body + "The goal is still running; continue it after these steps. You do not need to wait for the user."


def _on_tool_timeout(tool_name: str, a: dict, duration_ms) -> None:
    secs = (duration_ms or 0) / 1000 or 420.0
    kind, evidence = _classify_timeout(tool_name, a)
    _nudge_turn(_timeout_message(tool_name, a, kind, evidence, secs),
                {"guard": "tool_timeout", "tool": tool_name, "kind": kind, "evidence": evidence,
                 "secs": round(secs, 1), "args": _clip(json.dumps(a), 300)},
                f"⏱  Supervisor: {tool_name} hit the {secs:.0f} s limit ({kind.replace('_', ' ')}); "
                "gave the agent guidance (goal still running).")


# ---------------------------------------------------------------- MEMORY.md checkpoint enforcement
# A worded order did nothing: after 11 "checkpoint to MEMORY.md" messages the work agent re-read files and re-ran
# old commands every time, and 652 messages held no MEMORY.md write at all (2026-12-12). So once a checkpoint is due,
# every call except reading and patching MEMORY.md/goal.md is blocked until MEMORY.md's bytes change. It comes due
# after a stuck-call nudge, after a review that found MEMORY.md untouched, and after MEMORY_CHECKPOINT_CALLS tool
# calls in a row without a change, so a 200-call turn checkpoints as it goes instead of only at its end. Only in an
# active /goal whose cwd has a MEMORY.md.
MEMORY_CHECKPOINT_CALLS = 40      # tool calls since MEMORY.md last changed before a checkpoint comes due
MEMORY_DUE_READS = 3              # reads of MEMORY.md/goal.md allowed while due (a large one is read in windows)
MEMORY_DUE_BLOCK_LIMIT = 5        # blocked calls before the block lifts for the turn; the review re-orders it
_CHECKPOINT_FILES = ("MEMORY.md", "goal.md")


def _goal_active() -> bool:
    try:
        mgr = _goal_manager()
        return mgr is not None and mgr.is_active()
    except Exception:
        return False


def _memory_due_set(reason: str) -> None:
    h = _memory_hash()
    if h is None:
        return   # no MEMORY.md in this project: nothing to enforce
    _state["memory_due"] = {"reason": reason, "hash": h, "reads": 0, "blocks": 0}
    _log({"guard": "memory_due", "reason": reason})


def _memory_due_block(tool_name: str, a: dict) -> dict | None:
    """Block for a call made while a MEMORY.md checkpoint is due, else None. Clears the checkpoint once
    MEMORY.md's bytes differ from when it came due (a patch, write_file or terminal edit all count; a failed or
    no-op patch does not)."""
    due = _state.get("memory_due")
    if not due:
        return None
    h = _memory_hash()
    if h is None or h != due["hash"]:
        _state.update(memory_due=None, calls_since_memory=0, mem_hash_seen=h)
        _log({"guard": "memory_due_cleared", "reason": due["reason"]})
        return None
    name = Path(str(a.get("path") or a.get("file_path") or "")).name
    if tool_name in MUTATING_TOOLS and (name in _CHECKPOINT_FILES or "MEMORY.md" in str(a.get("patch") or "")):
        return None
    if tool_name == "read_file" and name in _CHECKPOINT_FILES and due["reads"] < MEMORY_DUE_READS:
        due["reads"] += 1
        return None
    if tool_name in ("todo_list", "todo"):
        return None
    due["blocks"] += 1
    if due["blocks"] > MEMORY_DUE_BLOCK_LIMIT:
        _state.update(memory_due=None, calls_since_memory=0)
        _log({"guard": "memory_due_lifted", "reason": due["reason"], "blocks": due["blocks"] - 1})
        _say(f"⚠  Supervisor: agent ignored the MEMORY.md checkpoint {due['blocks'] - 1} times; lifting the block "
             "for this turn (the turn review orders it again and escalates if it keeps being ignored).")
        return None
    reread = ("" if due["reads"] < MEMORY_DUE_READS else
              f" You have read MEMORY.md/goal.md {due['reads']} times since it came due; reading is blocked now.")
    return {"action": "block", "message": (
        f"[Supervisor guard] Blocked: a MEMORY.md checkpoint is due ({due['reason']}), and no other tool runs "
        f"until MEMORY.md changes. Your next call must be patch on {_memory_path()}: update Current State, add "
        "what you verified to Verified Findings (with how) or Confirmed Dead Ends (with evidence), and one Session "
        f"Log line. Then continue with a different approach.{reread} (Blocked {due['blocks']} of "
        f"{MEMORY_DUE_BLOCK_LIMIT}; each ignored order is reported to the user.)")}


def _memory_checkpoint_guard(tool_name: str, a: dict) -> dict | None:
    """Pre-call MEMORY.md enforcement for an active /goal: the due-checkpoint block, and the call counter that
    makes a checkpoint due mid-turn."""
    if not _goal_active():
        return None
    if not _state.get("memory_due"):
        h = _memory_hash()
        if h is None:
            return None
        if h != _state.get("mem_hash_seen"):
            _state.update(mem_hash_seen=h, calls_since_memory=0)
        _state["calls_since_memory"] += 1
        if _state["calls_since_memory"] > MEMORY_CHECKPOINT_CALLS:
            _memory_due_set(f"{MEMORY_CHECKPOINT_CALLS} tool calls since MEMORY.md last changed")
    return _memory_due_block(tool_name, a)


def _on_pre_tool_call(tool_name=None, args=None, session_id=None, api_request_id=None, **_kw):
    if DISABLED_FLAG.exists() or not tool_name or not _enter(session_id):
        return None
    a = _args_dict(args)
    _blocked = functools.partial(_block_call, request_id=api_request_id)
    if _turn["ending"]:
        return {"action": "block", "message": "[Supervisor guard] Turn is being stopped; no more tool calls."}
    if tool_name == "clarify" and _goal_active():
        # The agent uses clarify mid-turn to ask the user directly, which bypasses the supervisor. During a
        # goal loop, picking the next in-plan lead/approach is the supervisor's job: block a directional
        # clarify and make the agent end the turn so the review sets the focus. A clarify whose OWN CHOICES
        # name a user-reserved action (sign-in, sudo, destructive) still goes straight to the user.
        choices = _clarify_choices(a)
        if not any(_reserved_hit(c) for c in choices):
            _log({"guard": "clarify_to_supervisor", "choices": _clip(json.dumps(choices), 300)})
            return _blocked(_call_key(tool_name, a), tool_name, a, (
                "[Supervisor guard] Blocked: during a /goal loop, which in-plan lead or approach to pursue "
                "next is the supervisor's decision, not the user's, so don't ask it with clarify. End this "
                "turn now with a short reply: list the options you were about to offer and say which one you "
                "recommend and why. The supervisor reviews the turn, sets the next step, and asks the user "
                "itself if the choice truly needs them. Use clarify only when a choice needs a user-reserved "
                "decision (sign-in/credentials, sudo/system changes, or something destructive or outward-facing)."))
    mem_block = _memory_checkpoint_guard(tool_name, a)
    if mem_block is not None:
        return mem_block
    clamp = _large_read_clamp(a) if tool_name == "read_file" else None
    key = _call_key(tool_name, a)
    shape = _shape_key(tool_name, a)
    banned = next((k for k in (key, shape) if k and k in _state["banned"]), None)
    if banned is not None:
        # The per-turn counts reset with each turn, so without this the call that set off a nudge ran again
        # every turn (the same ls at 4 turns in a row, 2026-12-12).
        _log({"guard": "banned", "tool": tool_name, "args": _clip(json.dumps(a), 300)})
        return _blocked(banned, tool_name, a, (
            f"[Supervisor guard] Blocked: this {tool_name} call is ruled out. The supervisor already told you to "
            "stop re-sending it, and no file has been edited since, so it cannot return "
            "anything new. Its result is already in your context: use it, or take a different approach."))
    if COMPRESSION_MARKER in json.dumps(a, ensure_ascii=False):   # the key has the marker ASCII-escaped
        _log({"guard": "compressed_args", "tool": tool_name, "args": _clip(json.dumps(a), 300)})
        return _blocked(key, tool_name, a, (
            f"[Supervisor guard] Blocked: this {tool_name} call contains Hermes' {COMPRESSION_MARKER} …⟫ marker. "
            "You copied it from an earlier call that Hermes shortened to save context, so it is incomplete and "
            "would not do what the original did. Write the full call again from what you need now; never copy "
            "an earlier call's arguments."))
    n = _turn["calls"].get(key, 0)
    if n >= _repeat_limit(tool_name):
        prev = _turn["previews"].get(key, "")
        _log({"guard": "repeat", "tool": tool_name, "count": n + 1, "args": _clip(json.dumps(a), 300)})
        return _blocked(key, tool_name, a, (
            f"[Supervisor guard] Blocked: you already made this exact {tool_name} call {n} times this turn "
            f"with no file edit in between. Last result began: {_clip(prev, 400) or '(not captured)'}\n"
            "Repeating it will not change the answer, and re-sending it again will stop your turn. Use that "
            "result, change the path/pattern/offset, or try a different approach; if you are stuck, record "
            "what you found in MEMORY.md and say what is blocking you."))
    if shape is not None:
        s = _turn["calls"].get(shape, 0)
        if s >= SHAPE_REPEAT_LIMITS[tool_name]:
            _log({"guard": "shape_repeat", "tool": tool_name, "count": s + 1, "args": _clip(json.dumps(a), 300)})
            return _blocked(shape, tool_name, a, (
                f"[Supervisor guard] Blocked: you have run this {tool_name} command {s} times this turn with "
                "only its numbers (addresses, offsets, line ranges) changed. Nudging the range is not finding "
                "the answer. Treat this lead as exhausted: record it in MEMORY.md under Confirmed Dead Ends with "
                "what each attempt returned, then try a different tool or the next hypothesis in your plan."))
        _turn["calls"][shape] = s + 1
    _turn["calls"][key] = n + 1
    if clamp is not None:
        _turn["alias"][_call_key(tool_name, {**a, "limit": clamp})] = key
        _log({"guard": "large_read_clamp", "tool": tool_name, "path": a.get("path"), "limit": clamp})
        return {"action": "modify", "args": {"limit": clamp}}
    return None


def _block_call(key: str, tool_name: str, a: dict, message: str, request_id=None) -> dict:
    blocks = _turn["blocks"]
    blocks[key] = blocks.get(key, 0) + 1
    if blocks[key] > BLOCKS_BEFORE_NUDGE:
        _nudge_stuck_turn(key, tool_name, a, request_id)
    return {"action": "block", "message": message}


def _on_post_tool_call(tool_name=None, args=None, result=None, status=None, session_id=None,
                       error_type=None, duration_ms=None, **_kw):
    if not tool_name or not _enter(session_id):
        return None
    a = _args_dict(args)
    if error_type or (status and status not in ("ok", "success", "completed")):
        _turn["failed"] += 1
    if (status == "timeout" or error_type == "tool_timeout") and not DISABLED_FLAG.exists():
        _on_tool_timeout(tool_name, a, duration_ms)
        return None
    if tool_name in MUTATING_TOOLS and status in (None, "ok", "success", "completed"):
        # An edit is progress: identical re-checks are legitimate again. Not for no-op patches or MEMORY.md
        # notes: the work agent re-sends those between blocked calls, which reset the guard every time.
        noop = '"no_change": true' in str(result or "")
        if not noop and Path(str(a.get("path") or "")).name != "MEMORY.md":
            _turn["calls"].clear()
            _state["banned"].clear()
        return None
    key = _call_key(tool_name, a)
    key = _turn["alias"].get(key, key)
    if not _is_guard_result(result):   # else the next block quotes the last block, nesting one per re-send
        _turn["previews"][key] = str(result or "")[:600]
    return None


def _on_pre_llm_call(session_id=None, **_kw):
    if not _enter(session_id):
        return None
    _session()["turn"] = _fresh_turn()
    _state["mem_hash_at_turn_start"] = _memory_hash()
    steers = _goal_hooks()["steers"]
    if DISABLED_FLAG.exists():
        return None
    try:
        mgr = _goal_manager()
        goal, steer = steers.get(session_id) or (None, "")   # still held: a user message, a wait or a pause came first
        if mgr is None or not mgr.has_goal() or mgr.state.goal != goal:
            steers.pop(session_id, None)   # a steer never outlives its goal
            steer = ""
        esc_note = ""
        if mgr is not None and mgr.has_goal():
            key = _goal_key(mgr.state.goal)
            paused_by_sup = (not mgr.is_active()
                             and str(mgr.state.paused_reason or "").startswith("supervisor escalation:"))
            if mgr.is_active() or paused_by_sup:
                esc = _pop_escalation(key)
                if esc:
                    esc_note = _escalation_context_block(esc, active=mgr.is_active())
            if not mgr.is_active():
                return {"context": esc_note} if esc_note else None
            steers.pop(session_id, None)
            _git_checkpoint(_project_dir(), session_id, mgr.state.turns_used, "Tree before the turn ran.", start=True)
            parts = [p for p in (esc_note, steer) if p]
            f = _current_focus(key)
            if f:
                parts.append(_turn_focus_block(f, mgr.state.goal))
            elif key not in _state["reviewed"]:
                parts.append(_first_turn_brief(mgr.state.goal))
            return {"context": "\n\n".join([*parts, _memory_reminder()])}
    except Exception:
        logger.warning("goal-supervisor: turn start failed", exc_info=True)
    return None


# ---------------------------------------------------------------- trouble-only reviews (thinking sessions)
# A thinking worker makes fewer per-step errors, so a per-turn review and focus mostly cost time; what it still
# misses is acting on evidence against itself, checking before it claims success, and overthinking (stalls).
# Those show up as the signals below, so only such a turn gets a review. ADaPT's "decompose as needed" applied
# to supervision (archive/HERMES-TRIAL.md).
THINKING_REVIEW_EVERY = 4   # clean turns in a row before a thinking session gets a routine review anyway
_DONE_OR_BLOCKED_RE = re.compile(
    r"goal (is )?(now )?(complete|completed|done|achieved|met)|all (the )?(steps|tasks) (are )?(done|complete)|"
    r"\b(i am|i'm) (blocked|stuck)\b|\bblocked (on|by)\b|can(no|')t proceed|out of (ideas|leads)", re.I)


def _thinking_session() -> bool:
    """True when the live agent sends enable_thinking: true. Read from the agent's own request overrides, not the
    provider's name: Hermes runs every named provider as 'custom', and /model carries the overrides across."""
    try:
        extra = (getattr(_agent(), "request_overrides", None) or {}).get("extra_body") or {}
        return (extra.get("chat_template_kwargs") or {}).get("enable_thinking") is True
    except Exception:
        return False


def _trouble_signals(response: str, had_tools: bool, mem_changed: bool | None, forced) -> list:
    """Reasons this turn needs a review; empty means a clean turn."""
    sig = []
    if _turn.get("failed"):
        sig.append(f"{_turn['failed']} tool call(s) failed or timed out")
    if _turn.get("blocks"):
        sig.append("a guard blocked a repeated call")
    if _turn["nudged"] or forced:
        sig.append("the turn was nudged or force-ended")
    if not had_tools:
        sig.append("no tool calls (stalled, summarising or asking)")
    if mem_changed is False and had_tools:
        sig.append("MEMORY.md not updated")
    tail = (response or "")[-800:]
    if _QUESTION_RE.search(tail):
        sig.append("the reply asks something")
    if _DONE_OR_BLOCKED_RE.search(tail):
        sig.append("the reply claims done or blocked")
    return sig


# ---------------------------------------------------------------- git checkpoints and commits
# Every /goal turn the plugin (not the model) snapshots the project's working tree into a side ref under
# CHECKPOINT_NS, so a bad turn can be rolled back whatever the review decided. It also snapshots at the start of a
# turn ("-start" refs): Hermes skips post_llm_call on an interrupted turn, so this is what saves that turn's edits,
# and the user's own between turns. Only end-of-turn snapshots count toward GIT_FORCE_TURNS. The supervisor only
# decides when the snapshots since the last commit become one commit on the branch ("commit": yes | wip | no); GIT_FORCE_TURNS
# snapshots or GIT_FORCE_LINES changed lines commit without asking it, so a supervisor that keeps saying "no" can't
# let work pile up. A failed, skipped or timed-out review still gets the snapshot and the hard cap. The model never
# runs git: staging is the deny list below, commits run the repo's hooks (never --no-verify), never land on
# main/master/the remote's default branch or a detached HEAD (a goal/<date> branch is created first), and nothing
# is pushed unless the project opts in (_push_for_review). Rollback to a turn: git restore --source=<checkpoint ref> -- <paths> (git for-each-ref CHECKPOINT_NS).
GIT_ENABLED = os.environ.get("GOAL_SUPERVISOR_GIT", "1") != "0"
GIT_FORCE_TURNS = int(os.environ.get("GOAL_SUPERVISOR_GIT_FORCE_TURNS", "5"))    # snapshots since the last commit
GIT_FORCE_LINES = int(os.environ.get("GOAL_SUPERVISOR_GIT_FORCE_LINES", "300"))  # lines changed since the last commit
GIT_MAX_FILE_BYTES = 5 * 1024 * 1024    # bigger files (dumps, binaries, models) are left out and listed
GIT_CHECKPOINT_KEEP_DAYS = 14
GIT_TIMEOUT = 60                        # per git command; commit hooks run inside it
CHECKPOINT_NS = "refs/goal-checkpoints"
_PROTECTED_BRANCHES = {"main", "master"}
# Never staged, on any project; goal-supervisor.json "commit_exclude" adds globs. A pattern with a "/" matches the
# repo-relative path, else the file name. *.sops.* files are staged only when they carry SOPS metadata.
_GIT_DENY = [".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*",
             "credentials*.json", "*.kdbx", "*.tfstate", "*.tfstate.*", "*.tfvars", ".claude/settings.local.json"]
_SOPS_META_RE = re.compile(r'(?m)^sops:|"sops"\s*:|ENC\[')


def _project_config() -> dict:
    """goal-supervisor.json in the work agent's cwd (also holds "reserved"); {} when absent or unreadable."""
    try:
        cfg = json.loads((_project_dir() / "goal-supervisor.json").read_text(encoding="utf-8"))
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _git(root: Path, *args, input: str | None = None, env: dict | None = None, check: bool = True,
         timeout: int = GIT_TIMEOUT) -> str:
    e = {**os.environ, "GIT_LITERAL_PATHSPECS": "1", "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    p = subprocess.run(["git", "-C", str(root), *args], input=input, env=e, capture_output=True, text=True,
                       timeout=timeout, stdin=None if input is not None else subprocess.DEVNULL)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {args[0]}: {(p.stderr or p.stdout).strip()[:400] or f'exit {p.returncode}'}")
    return p.stdout


def _git_root(cwd: Path) -> Path | None:
    """The repo holding cwd, if it has at least one commit; else None (the git step is skipped)."""
    if not shutil.which("git"):
        return None
    try:
        root = Path(_git(cwd, "rev-parse", "--show-toplevel").strip())
        _git(root, "rev-parse", "--verify", "-q", "HEAD")
        return root
    except Exception:
        return None


def _deny_glob(rel: str, pats: list) -> str | None:
    name = os.path.basename(rel)
    return next((f"matches {pat}" for pat in pats if fnmatch.fnmatch(rel if "/" in pat else name, pat)), None)


def _git_deny_reason(root: Path, rel: str, extra: list) -> str | None:
    name = os.path.basename(rel)
    why = _deny_glob(rel, _GIT_DENY + extra)
    if why:
        return why
    p = root / rel
    try:
        if p.is_symlink() or not p.is_file():
            return None   # a symlink is stored as its target path; a deletion is always staged
        size = p.stat().st_size
        if size > GIT_MAX_FILE_BYTES:
            return f"{size / 1048576:.1f} MiB, over the {GIT_MAX_FILE_BYTES // 1048576} MiB limit"
        if ".sops." in name and not _SOPS_META_RE.search(p.read_bytes()[: 1 << 20].decode("utf-8", "replace")):
            return "a SOPS file without SOPS metadata (plaintext?)"
    except OSError as exc:
        return f"unreadable ({exc.strerror})"
    return None


def _git_index(root: Path) -> dict:
    """A private index per repo and session, so neither the agent's, the user's nor another session's staging is
    touched between a turn's snapshot and its commit."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return {"GIT_INDEX_FILE": str(STATE_DIR / f"git-index-{hashlib.sha1(f"{root}|{_session()['key']}".encode()).hexdigest()[:12]}")}


def _git_snapshot(root: Path, scope: str, extra_deny: list) -> tuple[str, str, str, list]:
    """(HEAD, HEAD's tree, snapshot tree, skipped) for the changes under scope, deny list applied before staging
    (a denied or oversized file is never written into the object store)."""
    head = _git(root, "rev-parse", "HEAD").strip()
    head_tree = _git(root, "rev-parse", "HEAD^{tree}").strip()
    raw = _git(root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--", scope or ".")
    subs = set(_git(root, "config", "-f", ".gitmodules", "--get-regexp", r"^submodule\..*\.path$",
                    check=False).split()[1::2]) if (root / ".gitmodules").exists() else set()
    paths, skipped = [], []
    for entry in filter(None, raw.split("\0")):
        rel = entry[3:]
        if rel.endswith("/") or rel in subs:
            skipped.append((rel, "a submodule or nested repository"))
            continue
        why = _git_deny_reason(root, rel, extra_deny)
        if why:
            skipped.append((rel, why))
        else:
            paths.append(rel)
    if not paths:
        return head, head_tree, head_tree, skipped
    env = _git_index(root)
    _git(root, "read-tree", head, env=env)
    _git(root, "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul", input="\0".join(paths), env=env)
    return head, head_tree, _git(root, "write-tree", env=env).strip(), skipped


def _git_checkpoints(root: Path) -> list:
    out = _git(root, "for-each-ref", "--sort=committerdate",
               "--format=%(objectname) %(tree) %(parent) %(committerdate:unix) %(refname)", CHECKPOINT_NS)
    cps = []
    for line in out.splitlines():
        parts = line.split(" ", 4)
        if len(parts) == 5:
            cps.append({"sha": parts[0], "tree": parts[1], "parent": parts[2], "ts": int(parts[3] or 0),
                        "ref": parts[4]})
    return cps


def _ref_safe(s) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(s or "session")).strip(".-")[:80] or "session"


def _git_checkpoint(cwd: Path, session_id, turn: int, summary: str, start: bool = False) -> dict | None:
    """Snapshot this turn's tree under CHECKPOINT_NS (when it changed) and describe the changes since HEAD.
    start: taken before the turn runs; only the snapshot, returns None. Also None when the git step is off, cwd
    isn't in a repo with a commit, or git fails (logged; the review goes on)."""
    cfg = _project_config()
    if not GIT_ENABLED or cfg.get("git") is False:
        return None
    root = _git_root(cwd)
    if root is None:
        return None
    try:
        scope = os.path.relpath(cwd.resolve(), root.resolve())
        scope = "" if scope == "." or scope.startswith("..") else scope
        extra = [str(g) for g in (cfg.get("commit_exclude") or [])]
        head, head_tree, tree, skipped = _git_snapshot(root, scope, extra)
        since = [c for c in _git_checkpoints(root) if c["parent"] == head]
        if tree != head_tree and (not since or since[-1]["tree"] != tree):
            msg = (f"goal checkpoint: {'before ' if start else ''}turn {turn}\n\n{_clip(summary or '', 1500)}\n\n"
                   f"Goal-Session: {session_id}")
            sha = _git(root, "commit-tree", tree, "-p", head, "-F", "-", input=msg).strip()
            ref = f"{CHECKPOINT_NS}/{_ref_safe(session_id)}/{int(time.time())}-t{int(turn or 0):04d}{'-start' if start else ''}"
            _git(root, "update-ref", ref, sha)
            since.append({"sha": sha, "tree": tree, "parent": head, "ts": int(time.time()), "ref": ref})
        if start:
            return None
        changed = tree != head_tree
        turns = sum(not c["ref"].endswith("-start") for c in since)
        short = _git(root, "diff", "--shortstat", head_tree, tree) if changed else ""
        cp = {"root": root, "head": head, "tree": tree, "changed": changed, "since": max(turns, 1) if changed else 0,
              "lines": sum(int(n) for n in re.findall(r"(\d+) (?:insertion|deletion)", short)),
              "stat": _git(root, "diff", "--stat=100", "--stat-count=40", head_tree, tree) if changed else "",
              "skipped": skipped, "session": session_id,
              "branch": _git(root, "symbolic-ref", "-q", "--short", "HEAD", check=False).strip() or None,
              "last": _git(root, "log", "-1", "--format=%h %s (%cr)").strip(),
              "force_turns": int(cfg.get("commit_force_turns") or GIT_FORCE_TURNS),
              "force_lines": int(cfg.get("commit_force_lines") or GIT_FORCE_LINES), "push": cfg.get("push") is True}
        if skipped:
            _log({"git": "skipped", "paths": [f"{p} ({why})" for p, why in skipped[:30]]})
        return cp
    except Exception as exc:
        logger.warning("goal-supervisor: git checkpoint failed", exc_info=True)
        _log({"git": "checkpoint_failed", "error": _clip(str(exc), 400)})
        return None


def _git_block(cp: dict | None) -> str:
    if not cp:
        return ""
    branch = cp["branch"] or "(detached HEAD)"
    text = (f"\n## Git (the plugin snapshots the tree every turn; you decide when the snapshots become a commit)\n"
            f"Branch: {branch}. Last commit: {cp['last']}\n")
    if cp["push"]:
        text += ("Pushing is on for this project: the plugin itself squashes commits you marked \"yes\" to a review "
                 "branch and a draft PR, so a \"yes\" may leave this machine. Don't escalate for that.\n")
    if not cp["changed"]:
        return text + "No uncommitted changes in the project: set \"commit\" to \"no\".\n"
    text += (f"Turns with changes since the last commit: {cp['since']}; lines changed: {cp['lines']}. At "
             f"{cp['force_turns']} turns or {cp['force_lines']} lines the plugin commits without you, as wip unless "
             f"you said yes.\nChanged since the last commit:\n{_clip(cp['stat'], 3000)}")
    if cp["skipped"]:
        text += "Left out of commits by the plugin (never stage these): " + "; ".join(
            f"{p} ({why})" for p, why in cp["skipped"][:15]) + "\n"
    return text


def _git_default_branch(root: Path) -> str | None:
    ref = _git(root, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD", check=False).strip()
    return ref.split("/", 1)[1] if "/" in ref else None


def _git_commit_message(cp: dict | None, result: dict | None) -> tuple[str | None, str]:
    """(message, why) when the changes since the last commit should become a commit now, else (None, "")."""
    if not cp or not cp["changed"]:
        return None, ""
    verdict = (result or {}).get("commit", "no")
    forced = cp["since"] >= cp["force_turns"] or cp["lines"] >= cp["force_lines"]
    if verdict == "no" and not forced:
        return None, ""
    why = (f"supervisor: {verdict}" if verdict != "no" else
           f"hard cap: {cp['since']} turns / {cp['lines']} lines since the last commit")
    msg = ((result or {}).get("commit_message") or "").strip() or \
        f"goal progress: {cp['since']} turn(s), {cp['lines']} lines changed"
    subject, _, body = msg.partition("\n")
    subject = " ".join(subject.split())[:72]
    if verdict != "yes" and not subject.lower().startswith("wip"):
        subject = "wip: " + subject
    return subject + (f"\n\n{body.strip()}" if body.strip() else ""), why


def _git_commit(cp: dict, message: str, why: str) -> str | None:
    """Commit the turn's snapshot (the private index) on a non-default branch with the repo's hooks; then re-sync
    the real index for the committed paths and prune old checkpoints. Returns "<sha> on <branch>" or None."""
    root = cp["root"]
    try:
        if _git(root, "rev-parse", "HEAD").strip() != cp["head"]:
            _log({"git": "commit_skipped", "reason": "HEAD moved during the review"})
            return None
        branch = cp["branch"]
        if branch is None or branch in _PROTECTED_BRANCHES or branch == _git_default_branch(root):
            base_name = f"goal/{time.strftime('%Y%m%d-%H%M%S')}"
            branch, n = base_name, 1
            while _git(root, "rev-parse", "-q", "--verify", f"refs/heads/{branch}", check=False).strip():
                n += 1
                branch = f"{base_name}-{n}"
            _git(root, "switch", "-q", "-c", branch)   # keeps the working tree and the real index as they are
        trailer = (f"\n\nGoal-Session: {cp['session']}\nGoal-Checkpoints: {cp['since']}\n"
                   f"Committed-By: hermes goal-supervisor ({why})")
        _git(root, "commit", "-q", "-F", "-", input=message + trailer, env=_git_index(root))
        new_head = _git(root, "rev-parse", "HEAD").strip()
        paths = _git(root, "diff", "--name-only", "-z", "--no-renames", cp["head"], new_head)
        if paths.strip("\0"):
            _git(root, "reset", "-q", "--pathspec-from-file=-", "--pathspec-file-nul", input=paths)
        cutoff = time.time() - GIT_CHECKPOINT_KEEP_DAYS * 86400
        for c in _git_checkpoints(root):
            if c["ts"] < cutoff:
                _git(root, "update-ref", "-d", c["ref"], check=False)
        done = f"{new_head[:8]} on {branch}"
        _log({"git": "commit", "commit": done, "why": why, "subject": message.splitlines()[0],
              "checkpoints": cp["since"], "lines": cp["lines"]})
        return done
    except Exception as exc:
        logger.warning("goal-supervisor: git commit failed", exc_info=True)
        _log({"git": "commit_failed", "why": why, "error": _clip(str(exc), 600)})
        _say(f"⚠  Supervisor: git commit failed ({_clip(str(exc), 200)}); the turn snapshots are kept under "
             f"{CHECKPOINT_NS}.")
        return None


def _git_apply(cp: dict | None, result: dict | None) -> None:
    message, why = _git_commit_message(cp, result)
    if message:
        done = _git_commit(cp, message, why)
        if done:
            _say(f"📦 Supervisor committed {done} ({why}): {_clip(message.splitlines()[0], 120)}")
            if (result or {}).get("commit") == "yes":
                _push_async("yes")


# ---------------------------------------------------------------- squash and push for review
# Off unless the project's goal-supervisor.json has "push": true. The supervisor's "commit": "yes" says work is ready;
# the plugin decides the rest. A push happens when the goal finishes, when a "yes" commit makes "push_min_commits"
# unpushed commits, or when the goal pauses for the user with a "yes" commit unpushed; never for wip commits or caps.
# Each push is ONE squashed commit on goal-review/<branch> (git commit-tree: no checkout, the goal branch and working
# tree stay as they are) plus a draft PR the user merges. Never main, never forced. "push_exclude" globs keep the
# default branch's version. A denied file, a secret-scan hit or any error blocks the push. State lives in two local
# refs per goal branch: PUSHED_NS (last pushed squash commit) and PUSHING_NS (written before a push, so one cut off by
# an exit is recognised next time).
PUSH_MIN_COMMITS = 3
PUSH_TIMEOUT = 180
REVIEW_PREFIX = "goal-review/"
PUSHED_NS, PUSHING_NS = "refs/goal-pushed", "refs/goal-pushing"
_YES_TRAILER = "Committed-By: hermes goal-supervisor (supervisor: yes)"
_push_lock = threading.Lock()
_SECRET_RES = [(name, re.compile(rx)) for name, rx in [
    ("private key", r"-----BEGIN [A-Z ]*PRIVATE KEY|AGE-SECRET-KEY-1[0-9A-Z]{20}"),
    ("GitHub token", r"\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{30,}"),
    ("GitLab token", r"\bglpat-[A-Za-z0-9_-]{18,}"),
    ("AWS key", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("Google key", r"\bAIza[0-9A-Za-z_-]{35}"),
    ("Slack token", r"\bxox[abeprs]-[A-Za-z0-9-]{10,}"),
    ("API key", r"\b(?:sk|rk|pk)[-_](?:[a-z]+[-_])*[A-Za-z0-9_-]{24,}|\bhf_[A-Za-z0-9]{30,}"),
    ("JWT", r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\."),
    ("Roblox cookie", r"_\|WARNING:-DO-NOT-SHARE"),
    ("Discord webhook", r"discord(?:app)?\.com/api/webhooks/\d+/[\w-]{20,}"),
    ("authorization header", r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9+/_.=-]{24,}"),
    ("password in a URL", r"[a-z][a-z0-9+.-]*://[^\s/:@'\"]+:[^\s/@'\"]{3,}@"),
]]
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)(?:passw(?:or)?d|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|cookie|credential)[\w-]*[\"']?\s*[:=]\s*"
    r"[\"']?([A-Za-z0-9+/_.=-]{16,})")


class _PushBlocked(Exception):
    """The push must not happen; the message says why (never the matched text)."""


def _secret_kind(line: str) -> str | None:
    for name, rx in _SECRET_RES:
        if rx.search(line):
            return name
    for m in _SECRET_ASSIGN_RE.finditer(line):
        v = m.group(1)
        entropy = -sum(n / len(v) * math.log2(n / len(v)) for n in (v.count(c) for c in set(v)))
        if entropy >= 3.5 and re.search(r"\d", v) and re.search(r"[A-Za-z]", v) and not v.lower().startswith("0x"):
            return "a secret-looking assignment"
    return None


def _push_scan(root: Path, old: str, new: str, message: str, allow: list) -> None:
    """Raise _PushBlocked when an added line, a path or the message looks like a secret. Binary files are scanned as
    text. "push_scan_allow" regexes (matched against the line) clear a false positive."""
    p = subprocess.run(["git", "-C", str(root), "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
                        "--text", "-U0", old, new], capture_output=True, timeout=GIT_TIMEOUT, stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        raise RuntimeError("git diff failed for the secret scan")
    allow_res = [re.compile(a) for a in allow]
    hits, path, in_hunk = set(), "?", False
    lines = [("the commit message", l) for l in message.split("\n")]
    for l in p.stdout.decode("utf-8", "replace").replace("\0", "").split("\n"):
        if l.startswith("diff --git "):
            in_hunk = False
        elif l.startswith("@@"):
            in_hunk = True
        elif not in_hunk and l.startswith("+++ "):
            path = l[4:].strip().strip('"').removeprefix("b/")
            lines.append((path, path))
        elif in_hunk and l.startswith("+"):
            lines.append((path, l[1:]))
    for where, l in lines:
        kind = _secret_kind(l)
        if kind and not any(a.search(l) for a in allow_res):
            hits.add(f"{where}: {kind}")
    if hits:
        raise _PushBlocked("the secret scan matched " + "; ".join(sorted(hits)[:10]))


def _push_tree(root: Path, base: str, head: str, exclude: list) -> tuple[str, list]:
    """(tree, left out): head's tree with the excluded paths as they are in base. Raises _PushBlocked when a path the
    plugin would never stage got into the branch through someone else's commit."""
    raw = _git(root, "diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev", base, head).split("\0")
    restore, denied = [], []
    for meta, rel in zip(raw[0::2], raw[1::2]):
        old_mode, mode, old_sha, sha, _ = meta.lstrip(":").split()
        if _deny_glob(rel, exclude):
            restore.append((old_mode, old_sha, rel))
        elif mode not in ("000000", "160000"):   # not a deletion or a submodule
            why = _deny_glob(rel, _GIT_DENY)
            if not why and int(_git(root, "cat-file", "-s", sha)) > GIT_MAX_FILE_BYTES:
                why = f"over {GIT_MAX_FILE_BYTES // 1048576} MiB"
            if not why and ".sops." in os.path.basename(rel) and not _SOPS_META_RE.search(
                    _git(root, "cat-file", "blob", sha)):
                why = "a SOPS file without SOPS metadata"
            if why:
                denied.append(f"{rel} ({why})")
    if denied:
        raise _PushBlocked("the branch has files that are never pushed: " + "; ".join(denied[:10]))
    if not restore:
        return _git(root, "rev-parse", f"{head}^{{tree}}").strip(), []
    env = {"GIT_INDEX_FILE": _git_index(root)["GIT_INDEX_FILE"] + "-push"}
    _git(root, "read-tree", head, env=env)
    _git(root, "update-index", "-z", "--index-info", env=env, input="".join(
        f"{'0' if m == '000000' else m} {s}\t{rel}\0" for m, s, rel in restore))
    return _git(root, "write-tree", env=env).strip(), [rel for _, _, rel in restore]


def _plain(s: str) -> str:
    """Commit text for GitHub without @mentions, issue references ("fixes #1" closes it) or code fences."""
    return re.sub(r"(?<!\w)([@#])(?=\w)", r"\1 ", s).replace("`", "'")


def _gh(root: Path, *args, input: str | None = None) -> str:
    p = subprocess.run(["gh", *args], cwd=root, input=input, capture_output=True, text=True, timeout=GIT_TIMEOUT,
                       env={**os.environ, "GH_PROMPT_DISABLED": "1"},
                       stdin=None if input is not None else subprocess.DEVNULL)
    if p.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:2])}: {(p.stderr or p.stdout).strip()[:400]}")
    return p.stdout


def _trailer(root: Path, commit: str, key: str) -> str:
    return _git(root, "log", "-1", f"--format=%(trailers:key={key},valueonly)", commit).strip()


def _remote_tip(root: Path, branch: str) -> str:
    return (_git(root, "ls-remote", "origin", f"refs/heads/{branch}").split() or [""])[0]


def _review_pr(root: Path, branch: str) -> dict | None:
    """The newest PR from branch, an open one first."""
    prs = [p for p in json.loads(_gh(root, "pr", "list", "--head", branch, "--state", "all", "--json",
                                     "number,state,url,isCrossRepository")) if not p["isCrossRepository"]]
    return max(prs, key=lambda p: (p["state"] == "OPEN", p["number"]), default=None)


def _open_pr(root: Path, branch: str, default: str, commit: str, left_out: list) -> str:
    title, _, body = _git(root, "log", "-1", "--format=%B", commit).strip().partition("\n")
    fence = "```"
    text = ("Squashed from a Hermes /goal run by the goal-supervisor plugin. \"checked\" is the supervisor model's own "
            f"judgement, not a CI result.\n\n{fence}\n{body.strip()}\n{fence}\n")
    if left_out:
        text += f"\nLeft out (push_exclude):\n\n{fence}\n" + "\n".join(_plain(p) for p in left_out[:20]) + f"\n{fence}\n"
    return _gh(root, "pr", "create", "--draft", "--head", branch, "--base", default, "--title", title,
               "--body-file", "-", input=text).strip().splitlines()[-1]


def _push_for_review(root: Path, cfg: dict, branch: str, head: str, trigger: str) -> dict | None:
    """Squash what's new on branch and push it when trigger ("done" | "yes" | "paused") allows it. Returns the log
    entry, or None when there is nothing to push yet. Raises _PushBlocked or another error; nothing is pushed then."""
    m = re.search(r"^ref: refs/heads/(\S+)\s+HEAD$", _git(root, "ls-remote", "--symref", "origin", "HEAD"), re.M)
    if not m:
        raise RuntimeError("origin has no default branch")
    default = m.group(1)
    if branch == default or branch in _PROTECTED_BRANCHES:
        return None
    _git(root, "fetch", "-q", "--no-tags", "--recurse-submodules=no", "origin",
         f"+refs/heads/{default}:refs/remotes/origin/{default}", timeout=PUSH_TIMEOUT)
    main = _git(root, "rev-parse", f"refs/remotes/origin/{default}").strip()
    base = _git(root, "merge-base", main, head).strip()

    pushed_ref, pushing_ref = f"{PUSHED_NS}/{branch}", f"{PUSHING_NS}/{branch}"
    cut_off = _git(root, "rev-parse", "-q", "--verify", pushing_ref, check=False).strip()
    if cut_off and _remote_tip(root, _trailer(root, cut_off, "Goal-Review-Branch")) == cut_off:
        _git(root, "update-ref", pushed_ref, cut_off)   # that push did land
    last = _git(root, "rev-parse", "-q", "--verify", pushed_ref, check=False).strip()

    source, review, merged = base, "", False
    if last:
        review, src = _trailer(root, last, "Goal-Review-Branch"), _trailer(root, last, "Goal-Source")
        if _git(root, "merge-base", src, head, check=False).strip() == src:
            source = src   # else the goal branch was rewritten: count from the default branch
        pr = _review_pr(root, review)
        merged = bool(pr) and pr["state"] == "MERGED"
        if pr and pr["state"] == "CLOSED":
            raise _PushBlocked(f"you closed {pr['url']} without merging it. Reopen it to resume pushes, or set "
                               "\"push\": false")
        if not merged and _remote_tip(root, review) != last:
            raise _PushBlocked(f"origin/{review} was changed or deleted by someone else; not pushing over it")
        if pr is None:   # an earlier push landed but its PR didn't
            _open_pr(root, review, default, last, [])

    span = f"{source}..{head}"
    log = [l.split("\x1f") for l in _git(root, "log", "--reverse", "--no-merges", "--format=%H%x1f%s", span).splitlines()]
    checked = set(_git(root, "rev-list", "-F", f"--grep={_YES_TRAILER}", span).split())
    least = int(cfg.get("push_min_commits") or PUSH_MIN_COMMITS)
    if not log or (trigger == "yes" and len(log) < least) or (trigger == "paused" and not checked):
        return None

    exclude = [str(g) for k in ("push_exclude", "commit_exclude") for g in (cfg.get(k) or [])]
    tree, left_out = _push_tree(root, base, head, exclude)
    if last and not merged:
        parents = [last]
        if _git(root, "merge-base", base, last).strip() != base:
            parents.append(base)   # the default branch was merged into the goal branch since
    elif merged:
        # The last squash is in the default branch now: start a new review branch with only what changed since.
        parents = [main]
        out = _git(root, "merge-tree", "--write-tree", f"--merge-base={last}^{{tree}}", f"{main}^{{tree}}", tree)
        tree = out.split()[0]   # a conflict exits non-zero and raises
    else:
        parents = [base]
    if tree == _git(root, "rev-parse", f"{parents[0]}^{{tree}}").strip():
        return None
    if not review or merged:
        stem = REVIEW_PREFIX + branch.removeprefix("goal/").replace("/", "-")
        review, n = stem, 1
        while _remote_tip(root, review):
            n += 1
            review = f"{stem}-{n}"

    subjects = [(h in checked, _plain(re.sub(r"(?i)^wip:\s*", "", s))) for h, s in log]
    title = next((s for ok, s in reversed(subjects) if ok), subjects[-1][1])
    why = {"done": "goal finished", "yes": "checked step", "paused": "goal paused for the user"}[trigger]
    message = (f"{title}\n\n" + "\n".join(f"- {s}{' (checked)' if ok else ''}" for ok, s in subjects)
               + f"\n\nGoal-Source: {head}\nGoal-Review-Branch: {review}\n"
                 f"Committed-By: hermes goal-supervisor (push: {why})\n")
    _push_scan(root, f"{parents[0]}^{{tree}}", tree, message, cfg.get("push_scan_allow") or [])
    new = _git(root, "commit-tree", tree, *(a for p in parents for a in ("-p", p)), "-F", "-", input=message).strip()

    if not review.startswith(REVIEW_PREFIX) or review == default:
        raise RuntimeError(f"refusing to push to {review}")
    _git(root, "update-ref", pushing_ref, new)
    _git(root, "push", "-q", "--no-follow-tags", "--recurse-submodules=no", "origin", f"{new}:refs/heads/{review}",
         timeout=PUSH_TIMEOUT)
    _git(root, "update-ref", pushed_ref, new)
    _git(root, "update-ref", "-d", pushing_ref)
    pr = _review_pr(root, review)
    url = pr["url"] if pr and pr["state"] == "OPEN" else _open_pr(root, review, default, new, left_out)
    return {"git": "push", "commit": new[:8], "branch": review, "pr": url, "why": why, "commits": len(log),
            "checked": len(checked), "left_out": left_out[:20]}


def _push_async(trigger: str) -> threading.Thread | None:
    """Run _push_for_review in the background: a network call must not hold up the turn or outlive the hook timeout.
    The config, branch and commit are read now, so later commits wait for the next trigger."""
    try:
        cfg = _project_config()
        if cfg.get("push") is not True or not GIT_ENABLED or cfg.get("git") is False or DISABLED_FLAG.exists():
            return None
        root = _git_root(_project_dir())
        branch = root and _git(root, "symbolic-ref", "-q", "--short", "HEAD", check=False).strip()
        if not branch:
            return None
        head = _git(root, "rev-parse", "HEAD").strip()
    except Exception:
        logger.warning("goal-supervisor: push check failed", exc_info=True)
        return None

    def run():
        with _push_lock:
            try:
                done = _push_for_review(root, cfg, branch, head, trigger)
                if done:
                    _log(done)
                    _say(f"🚀 Supervisor pushed {done['commits']} commit(s), squashed, to {done['branch']} "
                         f"({done['why']}): {done['pr']}", after_turn=True)
            except _PushBlocked as exc:
                _log({"git": "push_blocked", "trigger": trigger, "branch": branch, "error": _clip(str(exc), 900)})
                _say(f"⚠  Supervisor: nothing pushed: {_clip(str(exc), 400)}", after_turn=True)
                _notify("Hermes supervisor: push blocked", str(exc))
            except Exception as exc:
                logger.warning("goal-supervisor: push failed", exc_info=True)
                _log({"git": "push_failed", "trigger": trigger, "branch": branch, "error": _clip(str(exc), 600)})
                _say(f"⚠  Supervisor: push for review failed ({_clip(str(exc), 200)}); the commits are kept on {branch}.",
                     after_turn=True)
    t = threading.Thread(target=contextvars.copy_context().run, args=(run,), name="goal-supervisor-push", daemon=True)
    t.start()
    return t


# ---------------------------------------------------------------- hook
def _on_post_llm_call(session_id=None, user_message=None, assistant_response=None,
                      conversation_history=None, model=None, **_kw):
    if DISABLED_FLAG.exists() or not _enter(session_id):
        return
    try:
        mgr = _goal_manager()
    except Exception:
        return
    if mgr is None or not mgr.is_active() or mgr.state is None:
        return
    if not (assistant_response or "").strip():
        return

    turn_context = contextvars.copy_context()
    _goal_hooks()["done"][session_id] = lambda: turn_context.copy().run(_push_async, "done")
    t0 = time.monotonic()
    state = mgr.state
    goal_key = _goal_key(state.goal)
    with _lock:
        if _state["goal_key"] != goal_key:
            _state.update(goal_key=goal_key, consecutive_steers=0, total_steers=0, recent=[],
                          consecutive_failopen=0, banned={}, memory_due=None, calls_since_memory=0,
                          skipped_in_row=0)
    focus = _current_focus(goal_key)
    _state["reviewed"].add(goal_key)   # turn 1 is over: later turns get the supervisor's focus, not the brief
    cwd = _project_dir()
    base = {"session": session_id, "turns_used": state.turns_used}
    # Before the review, so every turn is snapshotted even when the review is skipped, fails or times out.
    cp = _git_checkpoint(cwd, session_id, state.turns_used, assistant_response)

    history = list(conversation_history or [])
    had_tools = "(no tool calls this turn)" not in _turn_trace(history)
    start_hash, end_hash = _state.get("mem_hash_at_turn_start"), _memory_hash()
    mem_changed = None if start_hash is None or end_hash is None else start_hash != end_hash
    if mem_changed is False and had_tools:
        _state["turns_without_memory"] += 1
    elif mem_changed:
        _state["turns_without_memory"] = 0

    with _lock:   # a turn that ended with a reply breaks a nudge streak
        forced = _state.pop("forced_end", None)
        _state["stuck_streak"] = None

    if _thinking_session():
        trouble = _trouble_signals(assistant_response, had_tools, mem_changed, forced)
        if not trouble and _state["skipped_in_row"] < THINKING_REVIEW_EVERY:
            _state["skipped_in_row"] += 1
            if focus is not None:
                _save_focus(goal_key, None)   # a clean turn finished it; the worker goes back to goal.md's plan
            _log(base | {"decision": "skipped", "reason": "thinking session, clean turn",
                         "skipped_in_row": _state["skipped_in_row"], "focus_cleared": focus is not None,
                         "memory_changed": mem_changed})
            _say(f"✓ Supervisor: clean turn, review skipped (thinking session, "
                 f"{_state['skipped_in_row']}/{THINKING_REVIEW_EVERY} before a routine review).")
            _git_apply(cp, None)   # the hard cap still commits
            return
        _state["skipped_in_row"] = 0
        _say("👁  Supervisor reviewing this turn: " + ("; ".join(trouble) if trouble else
             f"routine review after {THINKING_REVIEW_EVERY} clean turns"))
    else:
        _say("👁  Supervisor reviewing this turn…")
    try:
        prompt = _build_prompt(state, user_message, assistant_response, history, cwd, mem_changed, focus, forced, cp)
        result = _run_supervisor(prompt, cwd, model)
    except subprocess.TimeoutExpired:
        _say("   Supervisor timed out; leaving it to the goal judge.")
        _fail_open(mgr, base, f"supervisor timed out after {SUPERVISOR_TIMEOUT}s (fail-open)")
        _git_apply(cp, None)
        return
    except Exception as exc:
        _fail_open(mgr, base, f"supervisor error (fail-open): {exc}")
        _git_apply(cp, None)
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

    # Forced end (deterministic): the agent ignored the in-turn nudges, so the next turn's message names the
    # call as ruled out whatever the review decided; an escalation pauses the goal anyway.
    if forced and decision in ("continue", "steer"):
        ban = (f"Your last turn was ended because you kept re-running {forced['tool']}({forced['args']}) after "
               f"{forced['nudges']} nudges told you to stop. That call is ruled out: do NOT run it again, "
               "or a variant that only reformats it. Its result is already in your context; use it, then take a "
               "different approach or the next step of the plan.")
        if decision == "continue":
            decision, message = "steer", ban
            reason = f"{reason} | turn force-ended on a repeated call"
        else:
            message = ban + "\n\nThen: " + message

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
            _memory_due_set("MEMORY.md was not updated last turn")
        elif decision == "steer":
            message = _memory_order(result.get("memory", "")) + "\n\nThen: " + message
            _memory_due_set("MEMORY.md was not updated last turn")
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

    # Next-turn focus: the supervisor keeps the overall goal and hands the agent one scoped task per turn. Same
    # guardrails as a steer: a focus that needs a user-reserved decision or changes the goal scope escalates.
    new_task, new_check = result.get("focus", "").strip(), result.get("focus_check", "").strip()
    adjust = result.get("goal_adjust", "none")
    if new_task and decision != "escalate":
        why = _reserved_hit(new_task) or ("changing milestone or goal scope" if _scope_change(new_task) else None)
        if why:
            override, decision = f"guardrail: focus touches {why}", "escalate"
            message = (f"The supervisor wanted the next turn's task to be:\n> {new_task}\n\n"
                       f"but this touches a decision reserved for you ({why}). Reason: {reason}")
    # A focus kept past FOCUS_MAX_TURNS is flagged to the supervisor in its review prompt; one kept for
    # FOCUS_ESCALATE_TURNS escalates. The judge sees one turn and keeps saying continue while the agent repeats it.
    stuck_turns = focus.get("turns", 0) + 1 if focus is not None else 0
    focus_stuck = (decision != "escalate" and stuck_turns >= FOCUS_ESCALATE_TURNS
                   and (not new_task or new_task.lower() == focus["task"].lower()))
    if focus_stuck:
        override, decision = f"guardrail: one turn focus ran {stuck_turns} turns without being replaced", "escalate"
        message = (f"The supervisor has kept the same turn focus for {stuck_turns} turns:\n> "
                   f"{_clip(focus['task'], 500)}\n\nThe agent is probably repeating it. Last review: {reason}")
    if decision == "escalate":
        new_task = ""

    if time.monotonic() - t0 > ACT_DEADLINE:
        _fail_open(mgr, base, "acted too late (fail-open)", proposed=decision)
        return
    if not result.get("_parse_failed"):
        _state["consecutive_failopen"] = 0   # a finished review: the focus is being managed again

    _log(base | {"decision": decision, "reason": reason, "message": message, "override": override,
                 "parse_failed": result.get("_parse_failed", False), "exit": result.get("_exit"),
                 "memory_changed": mem_changed, "turns_without_memory": _state["turns_without_memory"],
                 "goal_adjust": adjust, "focus": _clip(new_task, 300) or None, "forced_end": bool(forced),
                 "commit": result.get("commit", "no"), "secs": round(time.monotonic() - t0, 1)})
    _git_apply(cp, result)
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
        if new_task and (focus is None or new_task.lower() != focus["task"].lower()):
            _save_focus(goal_key, {"task": new_task, "check": new_check, "adjust": adjust,
                         "turns": 0, "set_at": time.strftime("%Y-%m-%d %H:%M")})
            _say(f"🎯 Supervisor focus for next turn ({adjust} plan change): {_clip(new_task, 300)}")
        elif focus is not None:
            _save_focus(goal_key, {**focus, "turns": focus.get("turns", 0) + 1,
                         **({"check": new_check} if new_check else {})})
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
        if _steer(state.goal, message):
            _say(f"↪ Supervisor steering: {_clip(message, 400)}")
    else:
        _escalate(mgr, override or reason or "supervisor asked for user input", message or reason)
        if focus_stuck:
            _save_focus(goal_key, {**focus, "turns": 0})   # /goal resume starts a fresh count, not an instant re-escalation
        if memory_only_after_escalation:   # the goal is paused, so no turn runs until you answer
            _steer(state.goal, _memory_order(result.get("memory", "")))


def _command(raw_args: str = ""):
    arg = (raw_args or "").strip().lower()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if arg == "off":
        DISABLED_FLAG.touch()
        return "Goal supervisor OFF (the stock goal judge still runs)."
    if arg == "on":
        DISABLED_FLAG.unlink(missing_ok=True)
        return "Goal supervisor ON."
    _enter()
    focus = _current_focus(_state["goal_key"])
    status = "OFF" if DISABLED_FLAG.exists() else "ON"
    recent = "\n".join(_state["recent"][-5:]) or "(no reviews yet this session)"
    return (f"Goal supervisor: {status} (profile '{SUPERVISOR_PROFILE}', timeout {SUPERVISOR_TIMEOUT}s)\n"
            f"Steers: {_state['consecutive_steers']} consecutive, {_state['total_steers']} this goal\n"
            f"Working turns without a MEMORY.md update: {_state['turns_without_memory']}\n"
            f"Reviews failed open in a row: {_state['consecutive_failopen']} (escalates at {MAX_CONSECUTIVE_FAILOPEN})\n"
            f"Thinking sessions: clean turns skipped in a row: {_state['skipped_in_row']} "
            f"(routine review after {THINKING_REVIEW_EVERY})\n"
            f"Git: {'on' if GIT_ENABLED else 'off (GOAL_SUPERVISOR_GIT=0)'}: snapshot every turn, commit on "
            f"the review's say or at {GIT_FORCE_TURNS} turns / {GIT_FORCE_LINES} lines; push for review "
            f"{'on' if _project_config().get('push') is True else 'off'} in this project\n"
            f"Turn focus: {_clip(focus['task'], 300) + ' (turns: ' + str(focus.get('turns', 0)) + ')' if focus else '(none)'}\n"
            f"{recent}\nLog: {LOG_FILE}\nEscalations: {ESCALATIONS_FILE}\nUsage: /supervisor [on|off|status]")


def register(ctx):
    global _ctx
    _ctx = ctx
    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("post_tool_call", _on_post_tool_call)
    ctx.register_hook("post_llm_call", _on_post_llm_call)
    ctx.register_command("supervisor", _command,
                         description="Goal supervisor: show status, or turn it on/off", args_hint="[on|off|status]")
