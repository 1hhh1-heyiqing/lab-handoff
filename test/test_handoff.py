import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import handoff


def write(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


class TestHandoff(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "demo"
        self.repo.mkdir()
        write(self.repo / "main.py", 'import os\nKEY = os.environ.get("TEST_API_KEY", "")\nprint("hi")\n')
        write(self.repo / "data" / "a.csv", "a,b\n1,2\n")
        write(self.repo / "tests" / "test_main.py",
              "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1, 1)\n")
        write(self.repo / ".env", "SECRET_FOO=bar\n")
        write(self.repo / "nb.ipynb", "{}")

    def tearDown(self):
        self.tmp.cleanup()

    def test_analyze(self):
        info, docker, ignore = handoff.analyze(self.repo)
        self.assertIn("python", info["stack"])
        self.assertIn("TEST_API_KEY", info["env_vars"])
        self.assertIn("SECRET_FOO", info["dotenv_keys"])
        self.assertTrue(info["tests_present"])
        self.assertIn("nb.ipynb", info["notebooks"])
        self.assertIn("data", info["data_dirs"])
        self.assertIn("FROM python", docker)

    def test_scan_writes_env_example_without_secret_values(self):
        out = Path(self.tmp.name) / "out"

        class A:
            pass

        a = A()
        a.repo = str(self.repo)
        a.out = str(out)
        handoff.cmd_scan(a)
        txt = (out / "env.example").read_text("utf-8")
        self.assertIn("TEST_API_KEY=", txt)
        self.assertIn("SECRET_FOO=", txt)
        self.assertNotIn("bar", txt)

    def test_verify_multi_step_stops_on_failure(self):
        out = Path(self.tmp.name) / "out2"

        class A:
            pass

        a = A()
        a.repo = str(self.repo)
        a.out = str(out)
        handoff.cmd_scan(a)

        class B:
            pass

        b = B()
        b.repo = str(self.repo)
        b.out = str(out)
        b.verify_cmd = [
            'python -c "print(1)"',
            'python -c "import sys; sys.exit(3)"',
            'python -c "print(\'never\')"',
        ]
        b.timeout = 30
        rc = handoff.cmd_verify(b)
        self.assertEqual(rc, 1)
        info = json.loads((out / "handoff.json").read_text("utf-8"))
        self.assertEqual(info["verify"]["status"], "FAIL")
        self.assertEqual(len(info["verify"]["steps"]), 2)

    def test_secret_warning_and_checksum(self):
        write(self.repo / "conf.py", 'API_KEY = "abcdef1234567890xyz"\n')
        info, _, _ = handoff.analyze(self.repo)
        self.assertIn("conf.py:1", info["secret_warnings"])
        self.assertTrue(any(c["path"] == "data/a.csv" for c in info["checksums"]))


if __name__ == "__main__":
    unittest.main()
