"""scripts/check_env.sh guards the production env file against the 26 Dec 2026
failure mode: a container recreate that silently drops env keys (the flow panel
went blank because FLOW_SIGNALS_ENABLED / OW_API_KEY / OW_API_URL were lost)."""
import re, subprocess, tempfile, unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_env.sh"


def required_keys():
    m = re.search(r'REQUIRED="([^"]+)"', SCRIPT.read_text())
    assert m, "REQUIRED list not found in check_env.sh"
    return m.group(1).split()


def run_check(lines):
    with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as f:
        f.write("\n".join(lines) + "\n")
        path = f.name
    p = subprocess.run(["sh", str(SCRIPT), path], capture_output=True, text=True)
    return p.returncode, p.stdout


def complete_env():
    return [k + "=placeholder" for k in required_keys()]


class CheckEnv(unittest.TestCase):
    def test_flow_keys_are_required(self):
        """The regression that motivated the guard must stay covered."""
        keys = required_keys()
        for k in ("FLOW_SIGNALS_ENABLED", "OW_API_KEY", "OW_API_URL", "FLOW_DELIVERY_ENABLED"):
            self.assertIn(k, keys)

    def test_complete_file_passes(self):
        rc, out = run_check(complete_env())
        self.assertEqual(rc, 0, out)
        self.assertIn("ENVCHECK: OK", out)

    def test_missing_flow_key_fails_and_is_named(self):
        env = [l for l in complete_env() if not l.startswith("OW_API_KEY=")]
        rc, out = run_check(env)
        self.assertEqual(rc, 1)
        self.assertIn("ENVCHECK: missing OW_API_KEY", out)

    def test_flow_enabled_with_empty_key_fails(self):
        env = ["OW_API_KEY=" if l.startswith("OW_API_KEY=") else
               "FLOW_SIGNALS_ENABLED=true" if l.startswith("FLOW_SIGNALS_ENABLED=") else l
               for l in complete_env()]
        rc, out = run_check(env)
        self.assertEqual(rc, 1)
        self.assertIn("FLOW_SIGNALS_ENABLED=true but OW_API_KEY is empty", out)

    def test_every_missing_key_is_reported(self):
        rc, out = run_check(["UNRELATED=1"])
        self.assertEqual(rc, 1)
        for k in required_keys():
            self.assertIn("ENVCHECK: missing " + k, out)


if __name__ == "__main__":
    unittest.main()
