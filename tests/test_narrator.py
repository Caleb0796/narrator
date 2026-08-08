"""Narrator server tests: state machine, summaries, escaping, turn logic.

Stdlib only. These verify the DOM/data contract; they cannot verify what a
screen reader announces. Run: python3 -m unittest discover tests -v
"""
import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location(
    "narrator_server", os.path.join(HERE, "..", "server", "narrator_server.py"))
ns = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ns)


class Recorder:
    def __init__(self):
        self.sounds = []

    def __call__(self, kind):
        self.sounds.append(kind)


class Base(unittest.TestCase):
    def setUp(self):
        self.sounds = Recorder()
        self._play = ns.play
        ns.play = self.sounds
        ns.SESSIONS.clear()

    def tearDown(self):
        ns.play = self._play
        ns.SESSIONS.clear()


class TestEsc(Base):
    def test_escapes_html_and_quotes(self):
        out = ns.esc('<a href="x">&\'')
        self.assertNotIn("<", out)
        self.assertIn("&lt;a", out)
        self.assertIn("&quot;", out)


class TestPrettyToolName(Base):
    def test_mcp_name(self):
        self.assertEqual(ns.pretty_tool_name("mcp__linear-server__createIssue"),
                         "Create issue")

    def test_plain_name(self):
        self.assertEqual(ns.pretty_tool_name("FooBar"), "Foo bar")


class TestSummarizeTool(Base):
    def test_edit_counts_and_escapes(self):
        sentence, details = ns.summarize_tool(
            "Edit", {"file_path": "/x/a.py"},
            {"filePath": "/x/a.py",
             "structuredPatch": [{"newStart": 5,
                                  "lines": ["+a", "+<b>", "-c", " ctx"]}]})
        self.assertIn("Edited a.py", sentence)
        self.assertIn("+2", sentence)
        self.assertIn("2", sentence)  # +2 −1
        self.assertIn("@@ line 5 @@", details)
        self.assertIn("&lt;b&gt;", details)
        self.assertNotIn("<b>", details)

    def test_write_create(self):
        sentence, details = ns.summarize_tool(
            "Write", {}, {"type": "create", "filePath": "/x/new.txt",
                          "content": "l1\nl2"})
        self.assertIn("Wrote new.txt", sentence)
        self.assertIn("2 lines", sentence)

    def test_bash_caps_and_escapes(self):
        big = "<script>alert(1)</script>" + "x" * (ns.OUTPUT_CAP + 100)
        sentence, details = ns.summarize_tool(
            "Bash", {"command": "echo <script>hi</script>"}, {"stdout": big})
        self.assertIn("Ran command:", sentence)
        self.assertNotIn("<script>", sentence)
        self.assertNotIn("<script>", details)
        self.assertIn("(output truncated)", details)

    def test_unknown_tool_fallback(self):
        sentence, details = ns.summarize_tool("FooBar", {}, {})
        self.assertEqual(sentence, "Ran Foo bar.")
        self.assertIsNone(details)


class TestTurnLogic(Base):
    def test_hook_prompt_creates_turn(self):
        s = ns.Session("s1")
        s.add_user_text("hello", from_hook=True)
        self.assertEqual(s.turn_no, 1)
        self.assertEqual(len(s.turns), 1)

    def test_transcript_duplicate_absorbed(self):
        s = ns.Session("s1")
        s.add_user_text("hello", from_hook=True)
        s.add_user_text("hello")  # transcript echo of the same prompt
        self.assertEqual(s.turn_no, 1)
        self.assertEqual(len(s.turns), 1)

    def test_system_injected_lines_filtered(self):
        s = ns.Session("s1")
        s.add_user_text("<system-reminder>noise</system-reminder>")
        s.add_user_text("[SYSTEM NOTIFICATION] not a person")
        self.assertEqual(s.turn_no, 0)
        self.assertEqual(len(s.turns), 0)

    def test_backlog_creates_turns(self):
        s = ns.Session("s1")
        s.add_user_text("first real prompt")
        s.add_user_text("second real prompt")
        self.assertEqual(s.turn_no, 2)

    def test_turn_list_bounded(self):
        s = ns.Session("s1")
        for i in range(450):
            s.add_user_text(f"prompt {i}", from_hook=True)
        self.assertLessEqual(len(s.turns), 400)
        self.assertLessEqual(len(s.current_articles), 400)


class TestIngestTranscript(Base):
    def test_assistant_text_appends(self):
        s = ns.Session("s1")
        s.add_user_text("q", from_hook=True)
        ns.ingest_transcript_line(
            s, {"type": "assistant",
                "message": {"content": [{"type": "text", "text": "answer"}]}})
        html = "".join(t["html"] for t in s.render_turns())
        self.assertIn("answer", html)
        self.assertIn("Turn 1: Claude", html)

    def test_tool_use_then_result_renders_edit(self):
        s = ns.Session("s1")
        s.add_user_text("q", from_hook=True)
        ns.ingest_transcript_line(
            s, {"type": "assistant",
                "message": {"content": [{"type": "tool_use", "id": "t1",
                                          "name": "Edit",
                                          "input": {"file_path": "/x/f.py"}}]}})
        ns.ingest_transcript_line(
            s, {"type": "user",
                "message": {"content": [{"type": "tool_result",
                                          "tool_use_id": "t1"}]},
                "toolUseResult": {"filePath": "/x/f.py",
                                  "structuredPatch": [{"newStart": 1,
                                                       "lines": ["+x"]}]}})
        html = "".join(t["html"] for t in s.render_turns())
        self.assertIn("Edited f.py", html)
        self.assertNotIn("t1", s.pending_tools)

    def test_unknown_and_malformed_lines_ignored(self):
        s = ns.Session("s1")
        ns.ingest_transcript_line(s, {"type": "queue-operation"})
        ns.ingest_transcript_line(s, {"type": "assistant",
                                      "message": {"content": "just a string"}})
        ns.ingest_transcript_line(s, {"type": "user", "message": {}})
        self.assertEqual(len(s.turns), 0)


class TestStateMachine(Base):
    def ev(self, name, sid="s1", **kw):
        e = {"hook_event_name": name, "session_id": sid}
        e.update(kw)
        ns.handle_event(e)
        return ns.SESSIONS[sid]

    def test_prompt_sets_working_no_announce(self):
        s = self.ev("UserPromptSubmit", prompt="hi")
        self.assertEqual(s.status, "Working")
        self.assertEqual(s.announce_seq, 0)
        self.assertEqual(self.sounds.sounds, [])

    def test_stop_announces_once_with_message(self):
        self.ev("UserPromptSubmit", prompt="hi")
        s = self.ev("Stop", last_assistant_message="All tests pass.")
        self.assertEqual(s.status, "Done")
        self.assertEqual(s.announce_seq, 1)
        self.assertIn("All tests pass.", s.announce_text)
        self.assertEqual(self.sounds.sounds, ["done"])

    def test_double_stop_bumps_twice(self):
        self.ev("Stop")
        s = self.ev("Stop")
        self.assertEqual(s.announce_seq, 2)

    def test_permission_prompt_needs_input(self):
        s = self.ev("Notification", notification_type="permission_prompt",
                    message="Allow rm?")
        self.assertEqual(s.status, "Needs input")
        self.assertEqual(s.announce_seq, 1)
        self.assertIn("Permission needed", s.announce_text)
        self.assertEqual(self.sounds.sounds, ["needs"])

    def test_auth_success_silent(self):
        s = self.ev("Notification", notification_type="auth_success")
        self.assertEqual(s.announce_seq, 0)
        self.assertEqual(self.sounds.sounds, [])

    def test_elicitation_complete_resumes_silently(self):
        self.ev("Notification", notification_type="permission_prompt",
                message="q")
        s = self.ev("Notification", notification_type="elicitation_complete")
        self.assertEqual(s.status, "Working")
        self.assertEqual(s.announce_seq, 1)  # only the earlier prompt announced

    def test_unknown_notification_with_message(self):
        s = self.ev("Notification", message="Something happened")
        self.assertIn("Notice:", s.announce_text)
        self.assertEqual(self.sounds.sounds, [])

    def test_permission_classified_from_message_text(self):
        s = self.ev("Notification", message="Claude needs permission to edit")
        self.assertEqual(s.status, "Needs input")

    def test_posttooluse_changes_nothing(self):
        self.ev("UserPromptSubmit", prompt="hi")
        s = self.ev("PostToolUse", tool_name="Bash")
        self.assertEqual(s.status, "Working")
        self.assertEqual(s.announce_seq, 0)

    def test_session_end(self):
        s = self.ev("SessionEnd", reason="logout")
        self.assertEqual(s.status, "Ended")
        self.assertIn("Session ended", s.announce_text)

    def test_stalled_recovery_returns_to_working(self):
        self.ev("UserPromptSubmit", prompt="hi")
        s = ns.SESSIONS["s1"]
        s.status = "Stalled"
        s.stalled_announced = True
        s = self.ev("PostToolUse", tool_name="Bash")
        self.assertEqual(s.status, "Working")
        self.assertIn("activity resumed", s.announce_text)
        self.assertFalse(s.stalled_announced)


if __name__ == "__main__":
    unittest.main()
