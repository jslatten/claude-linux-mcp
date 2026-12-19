"""Unit tests for the parts that need no desktop: window logic, batch engine,
the gdbus text fallback, and stability helpers.

Run from the repository root:  python3 -m unittest discover -s tests -t .
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))

import windowstate as ws  # noqa: E402
import stability  # noqa: E402
from backends import gnome_helper  # noqa: E402


def win(wid, title, x=0, y=0, w=500, h=400, stack=0, **extra):
    d = {"id": wid, "title": title, "app": extra.pop("app", "org.example.App"),
         "x": x, "y": y, "width": w, "height": h, "stack_index": stack,
         "focused": False, "window_type": 0}
    d.update(extra)
    return ws.annotate(d)


class WindowLogic(unittest.TestCase):
    def setUp(self):
        self.back = win(1, "Calculator", stack=0, app="Calculator")
        self.front = win(2, "Doc - Text Editor", stack=1, app="TextEditor", focused=True)
        self.wins = [self.back, self.front]

    def test_title_round_trips_unicode(self):
        title = "Foo — Bar ✳ 日本語 🎉"
        self.assertEqual(win(3, title)["title"], title)

    def test_unsaved_hint_only_at_ends(self):
        self.assertTrue(ws.unsaved_hint("• notes.txt"))
        self.assertTrue(ws.unsaved_hint("notes.txt *"))
        self.assertFalse(ws.unsaved_hint("Cats • Dogs - Browser"))

    def test_kwin_stack_key_is_normalised(self):
        w = ws.annotate({"id": 1, "title": "a", "stack": 4})
        self.assertEqual(w["stack_index"], 4)
        self.assertNotIn("stack", w)

    def test_topmost_wins_overlap(self):
        hit, under = ws.topmost_at(self.wins, 100, 100)
        self.assertIs(hit, self.front)
        self.assertEqual(len(under), 2)

    def test_unknown_stacking_is_not_guessed(self):
        for w in self.wins:
            w["stack_index"] = -1
        hit, under = ws.topmost_at(self.wins, 100, 100)
        self.assertIsNone(hit)
        self.assertEqual(len(under), 2)

    def test_click_context_names_covering_window(self):
        text = ws.click_context(self.wins, 100, 100)
        self.assertIn("Doc - Text Editor", text)
        self.assertIn("above", text)
        self.assertIn("Calculator", text)

    def test_guard_refuses_covered_window(self):
        with self.assertRaises(ws.GuardError) as cm:
            ws.check_pointer(self.wins, self.back, 100, 100)
        self.assertIn("topmost", str(cm.exception))

    def test_guard_allows_topmost(self):
        ws.check_pointer(self.wins, self.front, 100, 100)

    def test_guard_refuses_point_outside_window(self):
        with self.assertRaises(ws.GuardError):
            ws.check_pointer(self.wins, self.front, 900, 900)

    def test_modal_dialog_blocks_parent(self):
        dlg = win(3, "Save?", x=200, y=200, w=100, h=80, stack=2, window_type=4,
                  transient_for=2)
        with self.assertRaises(ws.GuardError) as cm:
            ws.check_pointer(self.wins + [dlg], self.front, 10, 10)
        self.assertIn("modal", str(cm.exception))

    def test_focus_guard(self):
        ws.check_focus(self.wins, self.front)
        with self.assertRaises(ws.GuardError):
            ws.check_focus(self.wins, self.back)

    def test_resolve_prefers_topmost_on_ambiguity(self):
        a = win(10, "Notes - Text Editor", stack=3)
        b = win(11, "Todo - Text Editor", stack=5)
        self.assertIs(ws.resolve([a, b], "Text Editor"), b)

    def test_resolve_refuses_when_stacking_unknown(self):
        a = win(10, "Notes - Text Editor", stack=-1)
        b = win(11, "Todo - Text Editor", stack=-1)
        with self.assertRaises(ws.GuardError):
            ws.resolve([a, b], "Text Editor")

    def test_resolve_exact_title_beats_substring(self):
        a = win(10, "Calculator")
        b = win(11, "Calculator history")
        self.assertIs(ws.resolve([a, b], "calculator"), a)

    def test_state_text_reports_focus_change_and_new_dialog(self):
        after = [dict(self.back, focused=True), dict(self.front, focused=False),
                 win(9, "Open File", stack=2, window_type=3, transient_for=2)]
        text = ws.state_text(self.wins, after)
        self.assertIn("CHANGED", text)
        self.assertIn("New dialog", text)

    def test_state_text_unchanged(self):
        self.assertIn("unchanged", ws.state_text(self.wins, [dict(w) for w in self.wins]))


class GdbusText(unittest.TestCase):
    def test_argument_quoting(self):
        self.assertEqual(gnome_helper._gvariant_arg("it's \\ ok"), "'it\\'s \\\\ ok'")
        self.assertEqual(gnome_helper._gvariant_arg(True), "true")
        self.assertEqual(gnome_helper._gvariant_arg(7), "7")

    def test_reply_parsing_keeps_utf8_and_quotes(self):
        raw = "('Foo — Bar ✳ 日本語 🎉 \\'q\\'',)"
        (value,) = gnome_helper._parse_gdbus_reply(raw, "(s)")
        self.assertEqual(value, "Foo — Bar ✳ 日本語 🎉 'q'")

    def test_unsupported_reply_type_is_an_error(self):
        with self.assertRaises(gnome_helper.HelperError):
            gnome_helper._parse_gdbus_reply("(1,)", "(i)")


class Stability(unittest.TestCase):
    def test_quiet_is_clamped(self):
        self.assertEqual(stability.clamp_quiet(10), 150)
        self.assertEqual(stability.clamp_quiet(99999), 2000)
        self.assertEqual(stability.clamp_quiet(500), 500)


class BatchEngine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main
        cls.main = main

    def run_steps(self, steps, wins):
        ctx = {"lines": [], "ran": 0, "num": "", "indent": "", "point": None}
        with mock.patch.object(self.main.windows, "list_windows", return_value=wins):
            self.main._run_steps(steps, ctx)
        return ctx

    def test_assert_passes(self):
        wins = [win(1, "Calculator", focused=True)]
        ctx = self.run_steps([{"action": "assert", "focused": "Calculator"}], wins)
        self.assertIn("ok", ctx["lines"][0])

    def test_assert_fails_fast_with_reason(self):
        wins = [win(1, "Calculator", stack=0), win(2, "Editor", stack=1, focused=True)]
        step = {"action": "assert", "focused": "Calculator", "timeout_seconds": 0}
        with self.assertRaises(self.main._BatchStop) as cm:
            self.run_steps([step], wins)
        self.assertIn("Editor", str(cm.exception))

    def test_assert_needs_a_condition(self):
        with self.assertRaises(self.main._BatchStop):
            self.run_steps([{"action": "assert"}], [])

    def test_if_window_takes_matching_branch(self):
        wins = [win(1, "Save changes?", window_type=4)]
        steps = [{"action": "if_window", "value": "Save changes",
                  "then": [{"action": "assert", "window_exists": "Save changes"}],
                  "else": [{"action": "assert", "window_exists": "NOPE",
                            "timeout_seconds": 0}]}]
        ctx = self.run_steps(steps, wins)
        self.assertTrue(any("-> then" in line for line in ctx["lines"]))

    def test_if_window_else_branch(self):
        steps = [{"action": "if_window", "value": "Dialog", "else": []}]
        ctx = self.run_steps(steps, [win(1, "Other")])
        self.assertTrue(any("-> else" in line for line in ctx["lines"]))

    def test_if_window_depth_limit(self):
        inner = {"action": "if_window", "value": "x", "else": []}
        for _ in range(self.main.MAX_BATCH_DEPTH + 1):
            inner = {"action": "if_window", "value": "x", "else": [inner]}
        with self.assertRaises(self.main._BatchStop):
            self.run_steps([inner], [])

    def test_unknown_field_is_reported(self):
        with self.assertRaises(self.main._BatchStop) as cm:
            self.run_steps([{"action": "click"}], [])
        self.assertIn("missing field", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
