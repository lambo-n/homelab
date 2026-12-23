"""Unit tests for goal-supervisor guardrails, reserved_allow, and escalation context surfacing."""

import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace


def _load_plugin(state_root: Path):
    if "hermes_constants" not in sys.modules:
        mod = types.ModuleType("hermes_constants")
        mod.get_default_hermes_root = lambda: state_root
        sys.modules["hermes_constants"] = mod
    plugin_path = Path(__file__).resolve().parent / "goal-supervisor" / "__init__.py"
    spec = importlib.util.spec_from_file_location("goal_supervisor_under_test", plugin_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    module.STATE_DIR = state_root / "goal-supervisor"
    module.LOG_FILE = module.STATE_DIR / "log.jsonl"
    module.ESCALATIONS_FILE = module.STATE_DIR / "escalations.md"
    module.DISABLED_FLAG = module.STATE_DIR / "disabled"
    module.FOCUS_FILE = module.STATE_DIR / "focus.json"
    module.ESCALATION_STATE_FILE = module.STATE_DIR / "last_escalation.json"
    return module


class GuardrailAndEscalationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cwd = self.root / "proj"
        self.cwd.mkdir()
        self.sup = _load_plugin(self.root / "hermes")
        sess = self.sup._fresh_session("k1")
        sess["id"] = "sess-1"
        sess["cwd"] = str(self.cwd)
        self._tok = self.sup._current.set(sess)

    def tearDown(self):
        self.sup._current.reset(self._tok)
        self._tmp.cleanup()

    def test_false_positives_do_not_trigger(self):
        safe_steers = [
            "Cross-reference with the userId/checksum rodata literals you found beside demo-credential-store.",
            "Check whether isReady flips true or the status token changes.",
            "Check if app.log in /tmp shows ERR-1234.",
            "Check the log in the journal for ERR-1234.",
            "Trace the sign-in flow and login handler in the demo app.",
            "Check if the client is in signed-in state or signed_out.",
            "Inline string assign into module+0x10 via std::string::operator=.",
            "Run probe.py against /v1/orders/confirm.",
        ]
        for text in safe_steers:
            with self.subTest(text=text):
                self.assertIsNone(self.sup._reserved_hit(text))

        status_reply = (
            "Order regexes and the sample_* family also on record.\n\n"
            "**Next-task queue**: ① store read (secret-service for demo-credential-store) or request-builder "
            "disasm → body shape; ② private-key parser → fixture → preview/confirm; "
            "③ open the account panel; ④ isReady→next phase; ⑤ timer re-arm.\n"
            "Error: permission denied when opening /proc/123/mem."
        )
        self.assertIsNone(self.sup._reserved_question_in(status_reply))

    def test_real_credential_and_login_actions_trigger(self):
        risky_steers = [
            "Ask the user to sign in to the site first.",
            "Please log in to your account and retry.",
            "You need to re-login before continuing.",
            "Enter your password to unlock the session.",
            "Use your bearer token to authenticate the request.",
            "Extract the session token from browser cookies.",
            "Read the keyring to fetch the user's credentials.",
            "Provide API key",
            "Sign in",
            "Log in",
        ]
        for text in risky_steers:
            with self.subTest(text=text):
                self.assertEqual(self.sup._reserved_hit(text), "account / credentials")

        self.assertEqual(
            self.sup._reserved_question_in("Should I sign in now to refresh the session?"),
            "account / credentials",
        )
        self.assertEqual(
            self.sup._reserved_question_in("Please confirm whether I should use your API key."),
            "account / credentials",
        )

    def test_reserved_allow_masks_terms_and_respects_other_rules(self):
        (self.cwd / "goal-supervisor.json").write_text(json.dumps({
            "reserved": [[r"\bdeploy\b", "deployment"]],
            "reserved_allow": [r"extract the session token"],
        }), encoding="utf-8")

        self.assertIsNone(self.sup._reserved_hit("Next step: extract the session token from the test fixture."))
        self.assertEqual(
            self.sup._reserved_hit("Extract the session token and run sudo sysctl -w foo=1."),
            "sudo / system-wide settings",
        )
        self.assertEqual(
            self.sup._reserved_hit("Extract the session token and deploy the build."),
            "deployment",
        )

        (self.cwd / "goal-supervisor.json").write_text(json.dumps({
            "reserved_allow": ["account / credentials"],
        }), encoding="utf-8")
        self.assertIsNone(self.sup._reserved_hit("Please log in and enter your password."))
        self.assertEqual(self.sup._reserved_hit("Run sudo pacman -Syu"), "sudo / system-wide settings")

    def test_escalation_notice_surfaced_on_next_turn_and_consumed(self):
        class FakeMgr:
            def __init__(self, session_id=None):
                self.session_id = session_id
                self.state = SimpleNamespace(goal="g1", turns_used=3, paused_reason=None)
                self._status = "active"

            def is_active(self):
                return self._status == "active"

            def has_goal(self):
                return self._status in ("active", "paused")

            def pause(self, reason=""):
                self._status = "paused"
                self.state.paused_reason = reason

            def evaluate_after_turn(self, *a, **kw):
                return {}

        mgr = FakeMgr(session_id="sess-1")
        orig_notify, orig_push = self.sup._notify, self.sup._push_async
        self.sup._notify = lambda *a, **kw: None
        self.sup._push_async = lambda *a, **kw: None

        # Stub plugin session & manager lookups for _on_pre_llm_call.
        fake_sub = types.ModuleType("agent.subagent_lifecycle")
        fake_sub.get_active_subagent_parent = lambda: None
        fake_ps = types.ModuleType("hermes_cli.plugin_session")
        fake_ps.fork_origin = lambda: None
        fake_ps.in_delegated_child = lambda: False
        fake_ps.session_cwd = lambda: str(self.cwd)
        fake_ps.session_key = lambda: "k1"
        fake_goals = types.ModuleType("hermes_cli.goals")
        fake_goals.GoalManager = lambda session_id=None: mgr
        fake_gm = types.ModuleType("hermes_cli.goals.manager")
        fake_gm.GoalManager = FakeMgr
        fake_gm._decision = lambda *a: {}
        fake_gm.count_active_delegations = lambda sid: 0

        saved = {k: sys.modules.get(k) for k in (
            "agent.subagent_lifecycle", "hermes_cli.plugin_session", "hermes_cli.goals", "hermes_cli.goals.manager"
        )}
        sys.modules.update({
            "agent.subagent_lifecycle": fake_sub,
            "hermes_cli.plugin_session": fake_ps,
            "hermes_cli.goals": fake_goals,
            "hermes_cli.goals.manager": fake_gm,
        })
        try:
            # 1) Paused by supervisor escalation -> next user turn sees notice once.
            self.sup._escalate(mgr, "guardrail: test why", "What should I pick?")
            self.assertEqual(mgr._status, "paused")
            self.assertTrue(mgr.state.paused_reason.startswith("supervisor escalation:"))

            ctx = self.sup._on_pre_llm_call(session_id="sess-1")
            self.assertIsNotNone(ctx)
            self.assertIn("Supervisor escalation notice", ctx["context"])
            self.assertIn("guardrail: test why", ctx["context"])
            self.assertIn("What should I pick?", ctx["context"])
            self.assertIn("PAUSED", ctx["context"])
            self.assertIsNone(self.sup._on_pre_llm_call(session_id="sess-1"))

            # 2) Direct /goal resume after escalation -> active turn sees resumed notice once.
            self.sup._escalate(mgr, "guardrail: test resume", "Confirm X?")
            mgr._status = "active"
            mgr.state.paused_reason = None
            ctx_resumed = self.sup._on_pre_llm_call(session_id="sess-1")
            self.assertIsNotNone(ctx_resumed)
            self.assertIn("Supervisor escalation notice", ctx_resumed["context"])
            self.assertIn("guardrail: test resume", ctx_resumed["context"])
            self.assertIn("The goal was resumed", ctx_resumed["context"])
            ctx_after = self.sup._on_pre_llm_call(session_id="sess-1")
            self.assertNotIn("Supervisor escalation notice", ctx_after["context"])
        finally:
            self.sup._notify, self.sup._push_async = orig_notify, orig_push
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v


if __name__ == "__main__":
    unittest.main()
