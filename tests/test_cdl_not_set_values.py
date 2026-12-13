"""A CDL value that is null or not a finite number never reaches SetCDL.

Also: a .drx apply whose target graph cannot be read says it cannot tell,
instead of saying no graph changed.
"""
import unittest
from unittest import mock

from src import server as s
from src.granular import timeline_item as granular
from tests.test_drx_apply_readback import _Graph

GOOD = {"NodeIndex": "1", "Slope": "1.2 1 1", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "1.2"}
BAD = {
    "null saturation": {**GOOD, "Saturation": None},
    "null slope": {**GOOD, "Slope": None},
    "null channel": {**GOOD, "Slope": [1.2, None, 1]},
    "nan": {**GOOD, "Power": [1, float("nan"), 1]},
    "nan text": {**GOOD, "Saturation": "nan"},
    "infinite": {**GOOD, "Offset": "0 inf 0"},
    "two channels": {**GOOD, "Slope": [1.2, 1]},
}


class CdlValuesAreNumbers(unittest.TestCase):
    def test_compound_validator_refuses(self):
        for name, cdl in BAD.items():
            with self.subTest(name):
                validation, err = s._validate_cdl_payload(cdl)
                self.assertIsNone(err)
                self.assertFalse(validation["valid"], validation)
        self.assertTrue(s._validate_cdl_payload(GOOD)[0]["valid"])

    def _granular(self, cdl):
        item = mock.Mock()
        item.SetCDL.return_value = True
        with mock.patch.object(granular, "_get_timeline_item", return_value=(item, None)):
            fn = getattr(granular.ti_set_cdl, "fn", granular.ti_set_cdl)
            fn = getattr(fn, "__wrapped__", fn)
            return fn(cdl), item

    def test_granular_tool_refuses_before_calling_resolve(self):
        for name, cdl in BAD.items():
            with self.subTest(name):
                out, item = self._granular(cdl)
                self.assertIn("error", out)
                item.SetCDL.assert_not_called()

    def test_granular_control_passes_the_values_given(self):
        for cdl in (GOOD, {"saturation": 1.2}):
            out, item = self._granular(cdl)
            self.assertEqual(out, {"success": True})
            self.assertIn("1.2", item.SetCDL.call_args.args[0]["Saturation"])


class UnreadableTargetGraph(unittest.TestCase):
    def _apply(self, readable):
        graph = _Graph([("", "")])
        if not readable:
            graph.GetNumNodes = mock.Mock(side_effect=RuntimeError("gone"))
        return s._apply_drx_with_readback(graph, "clip", "x.drx", 0, {"clip": lambda: graph})

    def test_says_it_cannot_tell(self):
        out = self._apply(readable=False)
        self.assertEqual(out["unreadable_graphs"], ["clip"])
        self.assertFalse(out["verification"]["verified"])
        self.assertIn("cannot tell", out["warning"])
        self.assertNotIn("No graph changed", out["warning"])

    def test_control_readable_graph_keeps_the_old_warning(self):
        self.assertIn("No graph changed", self._apply(readable=True)["warning"])


if __name__ == "__main__":
    unittest.main()
