"""Cross-language verification: ensures Solidity AutoStreamController constants match FIP-0118 & Python."""

from pathlib import Path
import re
import unittest

from swa_sim.f02_engine import (
    DENOM,
    GATE_STEPS,
    MAX_RECIPIENTS,
    MAX_STREAMS,
    MAX_TOMBSTONE_ROWS,
    SWA_TIMELOCK_MAINNET,
    W2_STEP,
)
from swa_sim.signals import (
    DEFAULT_DELTA_W_MAX,
    DEFAULT_W_MAX,
    MIN_LIFETIME_EPOCHS,
    REBALANCE_PERIOD_EPOCHS,
)

SOL_PATH = Path(__file__).resolve().parent.parent / "contracts" / "AutoStreamController.sol"


class TestSoliditySpecSync(unittest.TestCase):
    def test_solidity_constants_match_python_and_fip0118(self) -> None:
        src = SOL_PATH.read_text(encoding="utf-8")

        def parse_const(name: str) -> int:
            m = re.search(rf"constant\s+{name}\s*=\s*([0-9_e]+);", src)
            self.assertIsNotNone(m, f"Missing Solidity constant {name}")
            assert m is not None
            raw = m.group(1).replace("_", "")
            if "e" in raw:
                base, exp = raw.split("e")
                return int(base) * (10 ** int(exp))
            return int(raw)

        self.assertEqual(parse_const("DENOM"), DENOM)
        self.assertEqual(parse_const("MAX_STREAMS"), MAX_STREAMS)
        self.assertEqual(parse_const("MAX_AUTO_STREAMS"), MAX_STREAMS - 2)
        self.assertEqual(parse_const("MAX_RECIPIENTS"), MAX_RECIPIENTS)
        self.assertEqual(parse_const("MAX_TOMBSTONE_ROWS"), MAX_TOMBSTONE_ROWS)
        self.assertEqual(parse_const("SWA_TIMELOCK"), SWA_TIMELOCK_MAINNET)
        self.assertEqual(parse_const("GATE_STEP"), W2_STEP)
        self.assertEqual(parse_const("GATE_STEPS_MAX"), GATE_STEPS)
        self.assertEqual(parse_const("REBALANCE_PERIOD"), REBALANCE_PERIOD_EPOCHS)
        self.assertEqual(parse_const("MIN_LIFETIME"), MIN_LIFETIME_EPOCHS)
        self.assertEqual(parse_const("DEFAULT_W_MAX"), DEFAULT_W_MAX)
        self.assertEqual(parse_const("DEFAULT_DELTA_W_MAX"), DEFAULT_DELTA_W_MAX)

    def test_public_repo_hygiene_no_local_paths_or_personal_emails(self) -> None:
        root = Path(__file__).resolve().parent.parent
        email_re = re.compile(r"[a-zA-Z0-9._%+-]+@(?!users\.noreply\.github\.com)[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
        this_file = Path(__file__).resolve()
        for p in root.rglob("*"):
            if p.is_file() and ".git" not in p.parts and p.resolve() != this_file:
                text = p.read_text(encoding="utf-8", errors="ignore")
                self.assertNotIn("/home/", text, f"Local host path found in {p}")
                self.assertIsNone(email_re.search(text), f"Raw non-noreply email found in {p}")


if __name__ == "__main__":
    unittest.main()
