# Hermes Agent trial — Qwen3.8-27B on the Arc card

> 📦 **Archived 2026-10-15 — trial finished, Hermes adopted.** Hermes Agent
> v2026.9.24 ran as a separate `hermes` user on the dev VM against
> `qwen27-agent`, on a throwaway clone of this repo. It was then moved to the
> `dev` user with the guardrails below. Current state:
> [`../GPU-VM.md`](../GPU-VM.md#consumers).

## Why a trial

`claude-local` was retired as too heavy for a 27B model
([`GPU-VM-BUILD.md`](GPU-VM-BUILD.md#claude-code-wrapper-retired-2026-10-14)).
The question was whether Hermes' own `patch` tool (find-and-replace with nine
matching strategies, re-indentation, a syntax check after each edit) works on
Qwen 27B, or whether Aider has to do the editing.

## Setup findings

- **No wheel install.** `pip install git+…@tag` fails by design
  (`setup.py` blocks `bdist_wheel`); the pinned `scripts/install.sh` from the
  tag with `--branch v2026.9.24` is the supported route.
- **The installer asks for sudo** for ripgrep and the Python build headers,
  even when those are present. With no password on the account it fails
  three times and carries on.
- **`auxiliary.<task>.provider: main`** works at runtime but `hermes doctor`
  resolves it with the main-model resolver and reports it unresolvable. Name
  the provider instead.
- **AGENTS.md was blocked in every session.** Hermes' context-file scanner
  (`tools/threat_patterns.py`) replaces a file with a `[BLOCKED]` notice when an
  HTML comment contains `ignore`, and AGENTS.md carried
  `<!-- doc-history:ignore -->`. The marker became `doc-history:allow`.

## Results (`qwen27-agent`, thinking off, models.ini sampling)

| Task | Outcome | Wall time | Context |
|---|---|---|---|
| SearXNG limits (YAML) | Correct in one patch, lint passed | ~27 s | ~11.8K |
| "Cut the Tool calling section 30% without dropping anything" | No pushback until asked; then a correct analysis (~16–22% possible; a careful manual pass reached 14%) | ~30 min, stopped | ~43K |
| `_is_public` for `64:ff9b::/96` and `::/96` | Half done: read `::/96` as `::ffff:0:0/96`, stated it as fact, and wrote no `::/96` test, so 49 green tests hid the gap. Added and then removed unrequested 6to4/Teredo handling | 17 min | ~37K |

- Of about a dozen `patch` calls, **one** needed a similarity match.
  Editing was not the weak point; judgement was.
- Planning text repeated two or three times in visible output despite
  thinking being off, at ~13 tok/s.
- The correct `_is_public` change landed separately (PR #151).

## What changed for the dev install

| Failure | Change |
|---|---|
| No pushback, guess stated as fact, scope creep | `agent.coding_instructions` (one rule each) and a short `SOUL.md` with the same stance |
| 30-minute runaway | `agent.max_turns: 40` |
| Green tests trusted | `verify_on_stop: auto`, plus AGENTS.md now loading |
| Repeated planning text | Non-thinking sampling in `extra_body`: 0.7 / 0.8 / 20, `presence_penalty` 1.5 (`models.ini` `[*]` carries the thinking-mode 1.0 / 0.95) |
| Secrets in a stored transcript | A never-decrypt rule in both files; `~/.hermes` on its own disk on `sas-pool`, off the boot SSD |

## Rerun of the `_is_public` task under the dev config (2026-10-15)

Same wording, run non-interactively (`hermes chat -q`, so the `clarify` rule
had nobody to ask), on a clone with the pre-fix `fetch.py`:

- **8 min 45 s**, against 17 min in the trial.
- `::/96` came back as a stated scope note and an offer, not a silent
  substitution, but it called `::/96` "6to4" (that is `2002::/16`), and
  `::192.168.50.107` still came out public.
- It kept an unrequested `addr.sixtofour` unwrap, and reported "Work is
  verified" from a probe with no `::/96` case.

Better on speed and on surfacing ambiguity; the domain error and trusting its
own tests remain.

## `clarify` with nobody to answer (2026-10-15)

Prompt: *"In scripts/llm/models.ini, raise the context of the 27B preset."*
(two 27B presets, no target size), run with `hermes chat -q`, where
`clarify` returns "Clarify tool is not available in this execution context."

| Config | Asked? | Then |
|---|---|---|
| four `coding_instructions` | yes: named both presets and asked which, and to what | guessed `qwen27` → 81,920 and edited five files, VOICE.md and the whisper unit among them |
| plus "if clarify is unavailable, stop… don't edit" | yes, and said it needed a call before editing | guessed `qwen27-agent` → 262,144, a context that can't load with MTP, with a comment asserting it fits |

The rules make it ask; nothing in the prompt makes it stop once the tool
refuses. Non-interactive modes are for questions, not edits
(`GPU-VM.md` → *Consumers*).

## `key_cmd` and in-session `/model` (2026-11-21)

After the `neo-coder` presets were renamed `heretic`, switching to
`heretic-agent` with `/model` on a laptop install failed in three layers:

- The local `config.yaml` predated the rename's config change: no
  `providers.llama.models` windows (Hermes fell back to 256,000) and every
  side task pinned to `qwen27-agent`. Fixed by installing the repo copy.
- The `/model` picker still offered `neo-coder` and `neo-coder-agent`,
  read from `~/.hermes/provider_models_cache.json`, written before the
  rename. Deleting the `custom:http://192.168.50.107:8080/v1#…` entry made
  Hermes refetch the real list.
- With the right names, the switch reported "could not reach this custom
  endpoint's model listing" and the first message failed with
  `'CommandTokenSource' object has no attribute 'strip'`. `key_cmd` makes
  the provider key a callable token source. The picker resolves it
  (`hermes_cli/model_switch_providers.py`, `materialize_probe_api_key`),
  but `_validate_switch` (`hermes_cli/model_switch.py`) passes it straight to
  `probe_api_models`, which sends `Bearer <CommandTokenSource …>` and gets
  `401`, and the agent rebuild calls `.strip()` on it. `hermes -m` at
  startup takes a different path and worked throughout.

The config moved to `key_env: LLAMA_API_KEY`, with `install.sh` copying
`~/.config/llama/api-key` into `~/.hermes/.env` (built with the `printf`
builtin, so the key is never in argv). After that, `/model heretic-agent`
switched cleanly and answered. The cost is a second plaintext copy of the key
per machine, in a mode-600 file Hermes already uses for credentials.

## goal-supervisor: tool-free reviews, per-turn focus, tool-timeout interrupts (2026-12-11)

Three additions to the [goal-supervisor plugin](../scripts/llm/hermes/plugins/goal-supervisor/__init__.py).

**Tool-timeout interrupt.** A session launched a game client as a
foreground `terminal` call to test its behaviour. The call held the turn until
Hermes' 420 s tool deadline, and while it held, the agent could not observe the
client it had started. The plugin now classifies a call that reaches the
deadline as a foreground long-running process or a possible hang, and
interrupts the turn with the matching fix. It does not pause the goal.

**Per-turn focus.** The supervisor hands the agent one task per turn under the
unchanged `/goal`, because small local models are most reliable when a task is
narrow. Sources the design drew on:

| Source | Finding used |
|---|---|
| ADaPT (Prasad et al., NAACL 2024 Findings) | Decomposing only when the executor fails beat ReAct by up to 28.3% (ALFWorld), 27% (WebShop), 33% (TextCraft) |
| Plan-and-Act (arXiv 2503.09572) | A static plan gets followed blindly; replanning after each step reached 57.58% on WebArena-Lite |
| Beyond Entangled Planning (arXiv 2601.07577) | Sub-tasks planned on node-relevant context only |
| Chroma, *Context rot* (2025) | Reliability falls as input grows, across 18 models |
| Böckeler, martinfowler.com, local models for coding | Task scope is the biggest factor in whether small local models are viable |

A stronger separate planner model (Aider's architect/editor split) was
rejected. With `--models-max 1`, a second preset evicts the worker's model on
every review.

**Tool-free reviews.** Live reviews of one realistic turn record from a real project on
`qwen3.8-27b-agent` (valid JSON = the plugin could act on the reply):

| Supervisor run | Valid JSON |
|---|---|
| `hermes -p supervisor -t todo`, original plugin and `SOUL.md` | 3/4 |
| Same, with the focus fields | 4/7 |
| Same, plus a "call no tool, not even todo" line | 2/5 |
| Same, with `tools.tool_search.enabled: "off"` in the profile | 0/4 (todo_list called at once) |
| One tool-free request via `auxiliary.goal_judge` | 5/6 (one reply over 200 s) |

Every failure under the agent run was the model looping on `todo_list` or
`tool_call` until Hermes' loop guard stopped it, with no JSON printed. The
"no tool" line and the Tool Search change were reverted. The tool-free request
became the default, with the agent run kept as a fallback for fast errors.

## `/goal` judge on `model.default` instead of the live preset (2026-12-11)

On an `uncensored-4-agent` session (`hermes -m`), `agent.log` showed the
goal-supervisor's review on the live preset but Hermes' own goal judge on
`qwen3.8-27b-agent`, the config's `model.default`
(`Auxiliary goal_judge: using llama (qwen3.8-27b-agent)`). Each verdict
loaded that preset, and the next worker call reloaded `uncensored-4-agent`
and re-read ~244k tokens of history with a cold cache: 687.6 s for one call,
against 5–20 s for the warm calls around it. The earlier 290 s and 505 s
stalls (13:26Z, 14:15Z) were the same swap.

Cause: `set_runtime_main()` stores the live runtime in a ContextVar bound in
the agent's turn thread. The supervisor's `post_llm_call` hook runs inside
that turn; the CLI and TUI goal loops call the judge afterwards, outside it,
so `auxiliary.goal_judge` (provider `llama`, no model) fell through to
config. No config setting fixes it without pinning one preset, so it is a
source patch:
[`patches/goal-judge-live-model.patch`](../scripts/llm/hermes/patches/goal-judge-live-model.patch).
Checked by resolving the aux model with and without the scope (config default
outside, `uncensored-4-agent` inside, default again after).

## goal-supervisor: escalate a focus nobody replaces (2026-12-11)

A `/goal` session repeated the same verification task for six turns. The
supervisor had set that focus, then every review for five turns in a row
timed out at 240 s or finished too late to act. Each fell back to
`continue` and left the focus in place, so the agent kept getting the same
task. The goal judge sees one turn at a time, and with the end goal unmet it
said `continue` every time. The goal-stagnation pause in Hermes compares a
SHA-256 of each reply, and these replies differed in byte counts, run ids and
turn numbers, so it never matched.

The plugin now escalates after three fail-open reviews in a row (timeout,
error or too late to act) and when one focus has run six turns, two past the
review prompt's "make it smaller" warning. On that session's log, the first
rule would have paused the goal on the third failed review instead of
letting it run.

## goal-supervisor: trouble-only reviews for thinking sessions (2026-12-13)

With thinking on (`llama-think`), the question was whether the per-turn
review is still worth its cost: a fresh 6–10k-token request per turn, up to
240 s, which also takes the slot from the worker. No test of a reasoning
worker with a same-model supervisor was found, so the change rests on
related results:

| Source | Finding used |
|---|---|
| Sinha et al., *The Illusion of Diminishing Returns* (ICLR 2026, arXiv 2509.09677) | Models err more once their own mistakes are in context (self-conditioning), and size doesn't fix it; reasoning models largely avoid it (DeepSeek-V3 fails at 4 steps without chain-of-thought, R1 runs 100+) |
| Huang et al., *LLMs Cannot Self-Correct Reasoning Yet* (ICLR 2024, arXiv 2310.01798) | Without outside feedback, self-correction doesn't help and can hurt |
| Wang et al., arXiv 2611.13254 (abstract) | In 72% of failed multi-agent runs the trajectory already held evidence against the error; in 88% of those no agent acted on it |
| Liu et al., arXiv 2611.17167 (abstract) | A model that acts poorly can still judge well after the fact |
| Cemri et al., MAST (arXiv 2503.13657) | Premature termination and missing or wrong verification are a major failure class |
| Cuadron et al., arXiv 2502.08235 | Reasoning models overthink about 3× as often in agent tasks (analysis paralysis, rogue actions, premature disengagement), and overthinking lowers success |
| Self-preference studies (arXiv 2504.03846, 2601.22548, 2604.06996) | A model judging its own output tends to pass it; long reasoning before the verdict helps |

Reading: thinking covers per-step execution, which the per-turn focus was
built to compensate for, so that part is the likely redundancy. It doesn't
cover acting on evidence against itself, checking before claiming success,
or overthinking, so a review still pays on turns that show those. Hence
ADaPT's "decompose only when the executor fails", applied to the review: skip
it on clean turns, review on trouble, and review every fifth turn as a drift
backstop. The guards and the judge are unchanged. The owner tests it on
`llama-think` sessions; the measure is the steer and escalate rate against
`skipped` in `~/.hermes/goal-supervisor/log.jsonl`.

Checked with fake Hermes objects driving the plugin's hooks: a clean thinking
turn skips and clears the focus; a failed tool, no MEMORY.md update, a "goal
is complete" or question in the reply, or a turn with no tool calls each
review; five clean turns give four skips then a review; a non-thinking
session, or no agent object, reviews every turn.

