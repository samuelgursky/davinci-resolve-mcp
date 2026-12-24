"""The decision and privacy rules use fake UIA elements, even on Windows."""
import unittest
from unittest import mock

from src.utils import resolve_ui_state_windows as win


class TestWindowsSnapshot(unittest.TestCase):
    def setUp(self):
        self.windows = {1: True}
        self.front = False
        self.elements = {1: (50032, None)}
        self.children = {}
        self.foreign = set()
        self.modal = {1: False}
        self.api = mock.MagicMock()
        self.api.window.side_effect = lambda hwnd: hwnd
        self.api.process.side_effect = lambda item: 999 if item in self.foreign else 42
        self.api.modal.side_effect = self.modal.get
        self.api.role.side_effect = lambda item: self.elements[item][0]
        self.api.name.side_effect = self.name
        self.api.child.side_effect = lambda _, item: next(iter(self.children.get(item, ())), None)
        self.api.sibling.side_effect = self.sibling
        self.api.password.return_value = False
        self.api.offscreen.return_value = False

    def name(self, item):
        value = self.elements[item][1]
        self.assertIsNotNone(value, f"should not read the name of element {item}")
        return value

    def sibling(self, _, item):
        group = next(items for items in self.children.values() if item in items)
        index = group.index(item) + 1
        return group[index] if index < len(group) else None

    def read(self, after=None):
        initial = (self.windows, self.front)
        with mock.patch.object(win, "_windows", side_effect=[initial, after or initial]), \
                mock.patch.object(win, "Automation") as api:
            api.return_value.__enter__.return_value = self.api
            return win.snapshot(42)

    def test_a_second_nonmodal_window_is_not_a_dialog(self):
        self.windows[2] = True
        self.modal[2] = False
        self.assertEqual(self.read(), {"windows": 2, "frontmost": False, "dialogs": [], "focus_role": None})
        self.api.name.assert_not_called()
        self.api.focus.assert_not_called()

    def test_disabled_project_manager_behind_create_project_is_not_read(self):
        self.windows = {1: False, 2: True}
        self.modal.update({1: True, 2: True})
        self.elements.update({
            2: (50032, "Create New Project"), 3: (50026, None), 4: (50020, "Name"),
            5: (50004, None), 6: (50000, "Cancel"), 7: (50000, "Create"),
            8: (50020, None), 9: (50020, None), 10: (50020, None), 11: (50037, None),
        })
        self.children = {2: [3, 11], 3: [4, 5, 6, 7, 8, 9, 10]}
        self.foreign.add(8)
        self.api.offscreen.side_effect = lambda item: item == 9
        self.api.password.side_effect = lambda item: item == 10
        self.front = True
        self.api.focus.return_value = 5
        out = self.read()
        self.api.window.assert_called_once_with(2)
        self.assertEqual(out["focus_role"], "Edit")
        self.assertEqual(out["dialogs"], [{
            "title": "Create New Project", "texts": ["Name"], "buttons": ["Cancel", "Create"],
            "truncated": False,
        }])

    def test_no_visible_window_or_no_usable_modal_flag_is_unknown(self):
        self.windows = {}
        self.assertIn("reason", self.read())
        self.windows = {1: False}
        self.assertIn("reason", self.read())
        self.windows = {1: True}
        self.modal.clear()
        self.assertIn("reason", self.read())

    def test_too_many_windows_stops_before_querying_elements(self):
        self.windows = dict.fromkeys(range(win.MAX_WINDOWS + 1), True)
        self.assertIn("Too many", self.read()["reason"])
        self.api.window.assert_not_called()

    def test_window_disappeared_or_was_reused(self):
        self.assertIn("reason", self.read(after=({}, False)))
        self.foreign.add(1)
        self.assertIn("reason", self.read())
        self.api.name.assert_not_called()

    def test_focus_does_not_follow_a_switch_to_another_process(self):
        self.front = True
        self.api.focus.return_value = 1
        self.assertIsNone(self.read(after=(self.windows, False))["focus_role"])
        self.foreign.add(3)
        self.api.focus.return_value = 3
        self.assertIsNone(self.read()["focus_role"])

    def test_unavailable_focus_does_not_lose_an_open_dialog(self):
        self.front = True
        self.modal[1] = True
        self.elements[1] = (50032, "Project Manager")
        self.api.focus.side_effect = OSError("focus changed")
        out = self.read()
        self.assertIsNone(out["focus_role"])
        self.assertEqual(out["dialogs"][0]["title"], "Project Manager")

    def test_inspection_budget_marks_an_incomplete_dialog(self):
        self.elements = {1: (50032, "Message"), 2: (50020, "First"), 3: (50020, None)}
        self.modal[1] = True
        self.children = {1: [2, 3]}
        with mock.patch.object(win, "MAX_CONTROLS", 1):
            dialog = self.read()["dialogs"][0]
        self.assertEqual(dialog["texts"], ["First"])
        self.assertTrue(dialog["truncated"])
