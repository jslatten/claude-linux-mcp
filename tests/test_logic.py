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


class CloseAndLaunchReports(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main
        cls.main = main

    def close(self, after, dialogs=()):
        editor = win(1, "Editor", focused=True)
        snapshots = iter([[editor]])
        with mock.patch.object(self.main.windows, "find_window", return_value=editor), \
                mock.patch.object(self.main.windows, "close",
                                  return_value="Closed window: Editor"), \
                mock.patch.object(self.main, "_snapshot",
                                  side_effect=lambda: next(snapshots, after)), \
                mock.patch.object(self.main, "_inspect", return_value=list(dialogs)), \
                mock.patch.object(self.main, "CLOSE_WAIT", 0.2):
            return self.main._close_and_verify("Editor")

    def test_closed(self):
        self.assertEqual(self.close([]), "Closed window: Editor")

    def test_blocked_by_dialog(self):
        text = self.close([win(1, "Editor")], [{"title": "Save Changes?"}])
        self.assertIn("still open", text)
        self.assertIn("Save Changes?", text)

    def test_still_open_without_a_dialog(self):
        self.assertIn("still open after", self.close([win(1, "Editor")]))

    def test_shot_is_of_the_named_window_not_the_focused_one(self):
        wins = [win(1, "Terminal", focused=True), win(2, "Editor", stack=1)]
        with mock.patch.object(self.main, "_snapshot", return_value=wins), \
                mock.patch.object(self.main, "_window_shot",
                                  side_effect=lambda act, after: (
                                      [{"type": "text",
                                        "text": ws.focused_of(after)["title"]}], None)):
            result = self.main._with_shot("Launched", "window", settle_ms=0,
                                          show=wins[1])
        self.assertEqual(result[-1]["text"], "Editor")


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


class Strokes(unittest.TestCase):
    def test_interpolated_path_has_no_big_gaps_and_enough_events(self):
        from backends import input as inp
        route = inp._interpolate([(0, 0), (100, 0)], 8, 12.0)
        self.assertEqual(route[0], (0, 0))
        self.assertEqual(route[-1], (100, 0))
        gaps = [abs(b[0] - a[0]) for a, b in zip(route, route[1:])]
        self.assertLessEqual(max(gaps), 12)
        short = inp._interpolate([(0, 0), (10, 0)], 8, 12.0)
        self.assertGreaterEqual(len(short) - 1, 8)

    def test_spline_passes_through_every_point(self):
        from backends import input as inp
        pts = [(0, 0), (50, 40), (100, 0), (150, 40)]
        curve = inp.catmull_rom(pts)
        for p in pts:
            self.assertIn(p, curve)
        self.assertGreater(len(curve), len(pts))

    def test_path_presses_once_and_releases_at_the_end(self):
        from backends import input as inp
        events = []

        class Fake:
            def move(self, x, y): events.append(("move", x, y))
            def button(self, b, down): events.append(("down" if down else "up", b))
        with mock.patch.object(inp, "get_backend", return_value=Fake()), \
                mock.patch.object(inp.time, "sleep"):
            sent = inp.path([(0, 0), (30, 0), (30, 30)])
        self.assertEqual(events[0], ("move", 0, 0))
        self.assertEqual(events[1], ("down", "left"))
        self.assertEqual(events[-1], ("up", "left"))
        self.assertEqual(events[-2], ("move", 30, 30))
        self.assertEqual(sent, sum(1 for e in events if e[0] == "move") - 1)


class Takeover(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main
        import takeover
        from backends import input as inp
        cls.main, cls.t, cls.inp = main, takeover, inp

    def setUp(self):
        self.t.resume()
        self.t.end()
        self.addCleanup(self.t.resume)
        self.addCleanup(self.t.end)

    @staticmethod
    def event(etype, code, value, at=1.0):
        import takeover
        return takeover._EVENT.pack(int(at), int(at % 1 * 1e6), etype, code, value)

    def devices(self, *activity):
        """Watch a user who does the given things, one per look."""
        fake = mock.MagicMock()
        fake.__bool__.return_value = True
        steps = iter(activity)
        fake.activity.side_effect = lambda: next(steps, None)
        self.t._state.update(devices=fake, seen=None, sent=None)

    def reader(self):
        with mock.patch.object(self.t.glob, "glob", return_value=[]):
            return self.t.Devices()

    def test_key_presses_count_and_releases_do_not(self):
        d = self.reader()
        self.assertIsNone(d.interpret(self.event(1, 30, 0)))
        self.assertIn("key", d.interpret(self.event(1, 30, 1)))
        self.assertIn("button", d.interpret(self.event(1, 0x110, 1)))

    def test_a_bump_is_not_a_movement(self):
        d = self.reader()
        self.assertIsNone(d.interpret(self.event(2, 0, 10)))
        self.assertIsNone(d.interpret(self.event(2, 0, 35, at=5.0)), "old motion is forgotten")
        self.assertIn("moved", d.interpret(self.event(2, 1, -10, at=5.1)))

    def test_only_physical_devices_are_the_users(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            root = os.path.realpath(root)

            def device(event, where, rel="0", key="0"):
                caps = f"{root}/devices/{where}/capabilities"
                os.makedirs(caps)
                os.makedirs(f"{root}/class/{event}")
                os.symlink(f"{root}/devices/{where}", f"{root}/class/{event}/device")
                for name, mask in (("rel", rel), ("key", key)):
                    with open(f"{caps}/{name}", "w") as fh:
                        fh.write(mask)
                return self.t.is_users(event, f"{root}/class")
            self.assertTrue(device("event1", "pci0/usb1/input1", rel="903"))
            self.assertTrue(device("event2", "pci0/usb1/input2", key="fffffffffffffffe"))
            self.assertTrue(device("event3", "virtual/misc/uhid/input3", rel="3"))
            self.assertFalse(device("event4", "virtual/input/input4", rel="3"))
            self.assertFalse(device("event5", "platform/pwr/input5", key="8000 10000000000000 0"))

    def test_stepping_in_mid_drag_releases_the_button(self):
        events = []

        class Fake(self.inp.InputBackend):
            def move(self, x, y): events.append("move")
            def button(self, name, down): events.append("down" if down else "up")
        self.devices(None, None, None, "the user moved the mouse")
        with mock.patch.object(self.inp, "_backend", self.inp.WatchedBackend(Fake())), \
                mock.patch.object(self.inp.time, "sleep"):
            with self.assertRaises(self.t.UserTookOver):
                self.inp.path([(0, 0), (100, 0)])
        self.assertEqual(events[:4], ["move", "down", "move", "up"])
        self.assertNotIn("move", events[4:])

    def test_stepping_in_mid_typing_releases_shift(self):
        down = set()

        class Fake(self.inp.InputBackend):
            def key_down(self, code): down.add(code)
            def key_up(self, code): down.discard(code)
        self.devices(None, "the user pressed a key")
        with mock.patch.object(self.inp, "_backend", self.inp.WatchedBackend(Fake())), \
                mock.patch.object(self.inp.time, "sleep"):
            with self.assertRaises(self.t.UserTookOver):
                self.inp.type_text("A")
        self.assertEqual(down, set())

    def test_batch_pauses_then_refuses_until_resumed(self):
        self.devices(None, "the user pressed a key")
        ctx = {"lines": [], "ran": 0, "num": "", "indent": "", "point": None,
               "act": mock.MagicMock(), "origin": (0, 0), "named": set()}
        moves = [{"action": "move", "x": i, "y": 0} for i in range(3)]
        with mock.patch.object(self.main.input_backend, "move") as move, \
                mock.patch.object(self.main.devices, "engage"), \
                mock.patch.object(self.main.devices, "check_pointer"):
            with self.assertRaises(self.main._BatchPaused) as caught:
                self.main._run_steps(moves, ctx)
        self.assertEqual(move.call_count, 1)
        self.assertIn("step 2", str(caught.exception))
        self.t.end()
        for call in (lambda: self.main.tool_click(1, 1),
                     lambda: self.main.tool_type_element("x", "y"),
                     lambda: self.main.tool_control_window("x", "close")):
            with self.assertRaisesRegex(self.main.ToolError, "PAUSED"):
                call()
        self.assertEqual(self.t.resume(), "the user pressed a key")
        self.t.require()

    def test_background_steps_ignore_work_in_other_windows(self):
        self.devices("the user pressed a key")
        self.t.check_background(lambda: False)
        self.assertIsNone(self.t.paused())
        with self.assertRaises(self.t.UserTookOver):
            self.t.check_background(lambda: True)

    def test_timing_is_used_only_without_devices(self):
        self.devices()
        #: GNOME registered the server's event 80 ms late, which is not input
        #: from anyone else; a later event is.
        self.t._state.update(sent=100.0, registered=100.08)
        with mock.patch.object(self.t, "_last_input", return_value=101.0):
            self.t.check_step()
            self.t._state["devices"].__bool__.return_value = False
            with self.assertRaises(self.t.UserTookOver):
                self.t.check_step()
        self.t.resume()
        with mock.patch.object(self.t, "_last_input", return_value=100.081):
            self.t.check_step()

    def test_timing_waits_for_the_servers_own_event(self):
        self.devices()
        self.t._state["devices"].__bool__.return_value = False
        self.t._state["sent"] = 100.0
        with mock.patch.object(self.t, "_last_input", side_effect=[90.0, 90.0, 100.05]), \
                mock.patch.object(self.t.time, "sleep"):
            self.t.finish_step()
        self.assertEqual(self.t._state["registered"], 100.05)


class BatchOrigin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main
        cls.main = main

    def test_every_coordinate_field_is_shifted(self):
        step = {"action": "drag", "from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4,
                "points": [[5, 6]], "region": {"x": 7, "y": 8, "width": 9, "height": 9}}
        out = self.main._to_desktop(step, (100, 200))
        self.assertEqual((out["from_x"], out["from_y"], out["to_x"], out["to_y"]),
                         (101, 202, 103, 204))
        self.assertEqual(out["points"], [[105, 206]])
        self.assertEqual((out["region"]["x"], out["region"]["y"]), (107, 208))
        self.assertEqual(step["from_x"], 1, "the caller's step is not modified")

    def test_no_origin_is_a_no_op(self):
        step = {"action": "click", "x": 1, "y": 2}
        self.assertIs(self.main._to_desktop(step, (0, 0)), step)

    def test_results_show_relative_points(self):
        self.assertEqual(self.main._xy({"origin": (100, 50)}, 130, 70), "(30, 20)")

    def test_repeated_landing_text_is_shortened(self):
        ctx = {}
        first = self.main._brief_landed(ctx, ' - on "Calc" (calc)')
        self.assertEqual(first, ' - on "Calc" (calc)')
        self.assertEqual(self.main._brief_landed(ctx, ' - on "Calc" (calc)'), " - same window")


class ChangedAreas(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main
        cls.main = main

    def test_far_apart_changes_are_separate_areas(self):
        if not self.main.stability.HAVE_PIL:
            self.skipTest("needs Pillow")
        from PIL import Image, ImageDraw
        mask = Image.new("L", (400, 300), 0)
        draw = ImageDraw.Draw(mask)
        draw.rectangle([10, 10, 40, 30], fill=255)
        draw.rectangle([300, 250, 320, 260], fill=255)
        boxes = sorted(self.main._change_clusters(mask, 16))
        self.assertEqual(len(boxes), 2)
        self.assertEqual(boxes[0], (10, 10, 41, 31))
        self.assertEqual(boxes[1], (300, 250, 321, 261))

    def test_nearby_changes_are_one_area(self):
        if not self.main.stability.HAVE_PIL:
            self.skipTest("needs Pillow")
        from PIL import Image, ImageDraw
        mask = Image.new("L", (400, 300), 0)
        draw = ImageDraw.Draw(mask)
        draw.rectangle([10, 10, 20, 20], fill=255)
        draw.rectangle([30, 10, 40, 20], fill=255)
        self.assertEqual(len(self.main._change_clusters(mask, 16)), 1)

    def test_covering_window_is_found(self):
        target = win(1, "Calc", x=100, y=100, w=200, h=200, stack=1, pid=1)
        cover = win(2, "Big", x=0, y=0, w=1000, h=1000, stack=2, pid=2)
        beside = win(3, "Side", x=500, y=0, w=100, h=100, stack=3, pid=3)
        self.assertIs(self.main._covering([target, cover, beside], target), cover)
        self.assertIsNone(self.main._covering([target, beside], target))


class ElementListings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main
        cls.main = main

    def test_since_reports_only_differences(self):
        m = self.main
        w = win(9, "App")
        a = {"role": "button", "name": "OK", "x": 1, "y": 1, "width": 5, "height": 5,
             "_path": (0,), "actions": ["click"]}
        b = dict(a, name="Cancel", _path=(1,))
        token = m._remember_listing(w, [a, b])
        c = dict(a, name="Apply", _path=(2,))
        b2 = dict(b, states=["disabled"])
        text = m._listing_changes(w, [a, b2, c], token, "L999", [])
        self.assertIn("1 added, 0 removed, 1 changed", text)
        self.assertIn('+ 2 button "Apply"', text)
        self.assertIn('~ 1 button "Cancel"', text)
        self.assertNotIn('"OK"', text)

    def test_unknown_token_is_refused(self):
        with self.assertRaises(self.main.ToolError):
            self.main._listing_changes(win(9, "App"), [], "nope", "L1", [])


class MenuLabels(unittest.TestCase):
    def test_labels_match_as_typed(self):
        from backends import atspi
        self.assertEqual(atspi._menu_norm("Resize / Scale..."), "resize / scale")
        self.assertEqual(atspi._menu_norm("&Save As…"), "save as")
        self.assertEqual(atspi._menu_norm("_Open\tCtrl+O"), "open")
