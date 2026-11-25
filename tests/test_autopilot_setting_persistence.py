"""
AutoPilot used to drop to STANDBY on every server start, so a restart silently
stopped automated entries. The dashboard toggle is now remembered and restored
at start -- but only for the broker mode it was saved in (paper <-> live always
starts in STANDBY), and never from internal set_enabled() calls or test runs.
"""
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(BASE_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from al_sangmoo.domain.risk import autopilot_trader as ap
from al_sangmoo.infrastructure.persistence import load_autopilot_setting


class TestAutopilotSettingPersistence(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._env = patch.dict(os.environ, {"AL_SANGMOO_DB_PATH": os.path.join(self._tmp.name, "ap.db")})
        self._env.start()
        self._mode = patch.object(ap.default_kis_broker, "mode_str", "vps")
        self._mode.start()

    def tearDown(self):
        self._mode.stop()
        self._env.stop()
        self._tmp.cleanup()

    def _restore_outside_pytest(self, trader):
        with patch.dict(os.environ):
            os.environ.pop("PYTEST_CURRENT_TEST", None)
            return trader.restore_enabled_setting()

    def test_operator_choice_survives_a_restart(self):
        ap.AutoPilotTrader().set_enabled_by_operator(True)
        restarted = ap.AutoPilotTrader()
        self.assertFalse(restarted.is_enabled)
        res = self._restore_outside_pytest(restarted)
        self.assertEqual(res["reason"], "RESTORED")
        self.assertTrue(restarted.is_enabled)

    def test_operator_off_stays_off(self):
        ap.AutoPilotTrader().set_enabled_by_operator(False)
        restarted = ap.AutoPilotTrader()
        res = self._restore_outside_pytest(restarted)
        self.assertEqual(res["reason"], "RESTORED")
        self.assertFalse(restarted.is_enabled)

    def test_broker_mode_change_starts_in_standby(self):
        ap.AutoPilotTrader().set_enabled_by_operator(True)  # saved under paper (vps)
        restarted = ap.AutoPilotTrader()
        with patch.object(ap.default_kis_broker, "mode_str", "prod"):
            res = self._restore_outside_pytest(restarted)
        self.assertEqual(res["reason"], "BROKER_MODE_CHANGED")
        self.assertFalse(restarted.is_enabled)

    def test_first_start_without_a_saved_choice_is_standby(self):
        restarted = ap.AutoPilotTrader()
        res = self._restore_outside_pytest(restarted)
        self.assertEqual(res["reason"], "NO_SAVED_SETTING")
        self.assertFalse(restarted.is_enabled)

    def test_internal_set_enabled_is_not_remembered(self):
        ap.AutoPilotTrader().set_enabled(True)
        self.assertIsNone(load_autopilot_setting())

    def test_test_runs_never_restore(self):
        ap.AutoPilotTrader().set_enabled_by_operator(True)
        restarted = ap.AutoPilotTrader()
        res = restarted.restore_enabled_setting()  # PYTEST_CURRENT_TEST is set here
        self.assertEqual(res["reason"], "TEST_RUN")
        self.assertFalse(restarted.is_enabled)


class TestToggleRouteRemembersChoice(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._env = patch.dict(os.environ, {"AL_SANGMOO_DB_PATH": os.path.join(self._tmp.name, "ap.db")})
        self._env.start()

    def tearDown(self):
        ap.default_autopilot.set_enabled(False)
        self._env.stop()
        self._tmp.cleanup()

    def test_dashboard_toggle_is_saved(self):
        from fastapi.testclient import TestClient
        from server import app

        res = TestClient(app, raise_server_exceptions=False).post("/api/autopilot/toggle", json={"enabled": True})
        self.assertEqual(res.status_code, 200)
        saved = load_autopilot_setting()
        self.assertIsNotNone(saved)
        self.assertTrue(saved["enabled"])
        self.assertEqual(saved["broker_mode"], ap.default_kis_broker.mode_str)


if __name__ == "__main__":
    unittest.main()
