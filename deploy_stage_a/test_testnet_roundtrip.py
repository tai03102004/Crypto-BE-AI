"""The testnet round-trip script must pass end-to-end on the DRY_RUN simulator and refuse unsafe setups."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

DEPLOY_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DEPLOY_DIR))

import testnet_roundtrip as rt  # noqa: E402


class RoundtripScriptTest(unittest.TestCase):
    def test_dry_run_passes_long_and_short(self):
        with tempfile.TemporaryDirectory() as d, mock.patch("sys.stdout"):
            self.assertEqual(rt.main(["--dry-run", "--report-dir", d]), 0)
            report = json.loads(next(Path(d).glob("*.json")).read_text())
        self.assertEqual(report["verdict"], "PASS")
        self.assertEqual([r["side"] for r in report["results"]], ["LONG", "SHORT"])

    def test_refuses_missing_or_shared_keys(self):
        with self.assertRaises(rt.RoundtripError):
            rt.build_executor(False, {})
        with self.assertRaises(rt.RoundtripError):
            rt.build_executor(False, {rt.KEY_VAR: "k", rt.SECRET_VAR: "s", rt.STAGE2_KEY_VAR: "k"})

    def test_stage2_account_only_while_stage2_stopped(self):
        env = {rt.STAGE2_KEY_VAR: "k", rt.STAGE2_SECRET_VAR: "s"}
        with self.assertRaises(rt.RoundtripError):
            rt.build_executor(False, env, use_stage2_account=True, stage2_running_fn=lambda: True)
        with mock.patch.object(rt, "BinanceExecutor") as ex_cls:
            ex_cls.return_value.base_url = "https://testnet.binancefuture.com"
            rt.build_executor(False, env, use_stage2_account=True, stage2_running_fn=lambda: False)
        self.assertEqual(ex_cls.call_args.kwargs["api_key"], "k")
        self.assertEqual(ex_cls.call_args.kwargs["mode"], "TESTNET")

    def test_refuses_non_flat_account(self):
        ex = rt.build_executor(True, {})
        ex.mock_positions["BTCUSDT"] = {"symbol": "BTCUSDT", "side": "LONG", "amount": 0.01}
        with self.assertRaises(rt.RoundtripError):
            rt.preflight(ex)

    def test_notional_cap(self):
        ex = rt.build_executor(True, {})
        ex.symbol_filters["BTCUSDT"]["min_notional"] = 1000.0
        with self.assertRaises(rt.RoundtripError):
            rt.order_qty(ex, "BTCUSDT", 100000.0, max_notional=300.0)


if __name__ == "__main__":
    unittest.main()
