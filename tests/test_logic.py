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


class PickedClicks(unittest.TestCase):
    """What a result says a click reached, when the compositor picked it."""

    def setUp(self):
        self.calc = win(1, "Calculator", x=100, y=100, w=300, h=500, stack=5, app="Calculator")
        self.editor = win(2, "notes - Text Editor", x=0, y=0, w=1280, h=700, stack=1,
                          app="TextEditor", focused=True, maximized=True)
        self.wins = [self.calc, self.editor]

    def test_pick_overrides_a_wrong_stacking_list(self):
        # The list says Calculator is on top; the compositor says the editor.
        text = ws.click_context(self.wins, 200, 200, hit={"id": "2"})
        self.assertIn('on "notes - Text Editor"', text)
        self.assertIn("above \"Calculator\"", text)

    def test_shell_and_empty_picks(self):
        self.assertIn("GNOME Shell (panel)",
                      ws.click_context(self.wins, 5, 5, hit={"shell": "panel"}))
        self.assertIn("empty desktop", ws.click_context(self.wins, 5, 5, hit={}))

    def test_covered_text_names_the_coverer(self):
        text = ws.covered_text(self.calc, {"id": 2}, self.wins, 200, 200)
        self.assertIn("covered at (200, 200) by", text)
        self.assertIn("Text Editor", text)

    def test_covered_by_own_dialog(self):
        dialog = win(3, "Save?", stack=9, transient_for=1, window_type=4)
        text = ws.covered_text(self.calc, {"id": 3}, self.wins + [dialog], 200, 200)
        self.assertIn("its own dialog", text)


class StaleTitles(unittest.TestCase):
    def test_header_showing_only_the_app_name_means_stale(self):
        self.assertTrue(ws.stale_title("hello (Draft) - Text Editor", "Text Editor"))
        self.assertTrue(ws.stale_title("a — b — Files", "Files"))

    def test_other_headers_are_not_stale(self):
        self.assertFalse(ws.stale_title("hello (Draft) - Text Editor", "hello"))
        self.assertFalse(ws.stale_title("Settings", "Wi-Fi"))
        self.assertFalse(ws.stale_title("Calculator", "Basic"))

    def test_shown_title_is_matched(self):
        self.assertTrue(ws.matches(win(1, "old - Text Editor", shown_title="Fresh"), "fresh"))


class CompactOutput(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main
        cls.main = main

    def test_window_keeps_true_flags_and_drops_the_rest(self):
        w = win(7, "Doc", focused=True, minimized=False, pid=42, wm_class="x",
                workspace=0, transient_for=None, on_active_workspace=False)
        out = self.main._compact_window(w)
        self.assertTrue(out["focused"])
        self.assertTrue(out["other_workspace"])
        for gone in ("minimized", "pid", "wm_class", "workspace", "transient_for",
                     "window_type"):
            self.assertNotIn(gone, out)

    def test_element_line(self):
        el = {"role": "button", "name": "3", "x": 3180, "y": 958, "width": 64,
              "height": 44, "actions": ["click"]}
        self.assertEqual(self.main._element_line(el, 12), '12 button "3" 3180,958 64x44')
        el2 = dict(el, actions=[], states=["disabled"])
        self.assertEqual(self.main._element_line(el2, 0),
                         '0 button "3" 3180,958 64x44 [disabled] [no action]')
        el3 = dict(el, actions=["click", "expand"])
        self.assertIn("actions: click, expand", self.main._element_line(el3, 0))

    def test_duplicates_merge_keeping_the_pressable_one(self):
        a = {"role": "toggle button", "name": "Basic", "x": 1, "y": 2, "width": 3, "height": 4}
        b = dict(a, role="button", _action=0)
        c = dict(a, name="Other")
        out = self.main._dedupe([a, b, c])
        self.assertEqual([e["name"] for e in out], ["Basic", "Other"])
        self.assertIn("_action", out[0])

    def test_json_is_raw_utf8(self):
        from mcp_server import dumps
        self.assertEqual(dumps({"t": "÷ ✓"}), '{"t":"÷ ✓"}')


class UserMovedPointer(unittest.TestCase):
    def test_stops_only_when_moved(self):
        import devices
        devices.begin_call()
        devices.placed((100, 100))
        with mock.patch.object(devices, "pointer_position", return_value=(102, 99)):
            devices.check_pointer()
        with mock.patch.object(devices, "pointer_position", return_value=(400, 300)):
            with self.assertRaises(devices.UserMoved) as cm:
                devices.check_pointer()
        self.assertIn("expected 100,100, found 400,300", str(cm.exception))

    def test_nothing_expected_at_start_of_call(self):
        import devices
        devices.begin_call()
        with mock.patch.object(devices, "pointer_position", return_value=(1, 1)):
            devices.check_pointer()


class Popups(unittest.TestCase):
    def test_own_menu_is_not_a_cover_but_a_dialog_is(self):
        target = win(1, "App", pid=10)
        menu = {"id": "5", "pid": 10, "window_type": 9, "transient_for": "1", "app": "App"}
        dialog = {"id": "6", "pid": 10, "window_type": 4, "transient_for": "1"}
        other = {"id": "7", "pid": 99, "window_type": 9}
        self.assertTrue(ws.part_of(menu, target))
        self.assertFalse(ws.part_of(dialog, target))
        self.assertFalse(ws.part_of(other, target))

    def test_click_on_menu_is_described_as_such(self):
        target = win(1, "App", pid=10)
        menu = {"id": "5", "pid": 10, "window_type": 9, "transient_for": "1", "app": "App"}
        self.assertIn('menu/popup of "App"', ws.click_context([target], 5, 5, hit=menu))
