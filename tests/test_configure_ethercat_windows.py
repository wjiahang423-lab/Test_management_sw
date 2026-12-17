import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools import configure_ethercat_windows as configure


ROOT = Path(__file__).resolve().parents[1]


class ConfigureEthercatWindowsTests(unittest.TestCase):
    def setUp(self):
        (ROOT / ".tmp").mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=str(ROOT / ".tmp"))
        self.plan = Path(self.temp.name) / "测试.plan"
        self.data = {
            "name": "测试",
            "variables": {
                "column_ethercat_interface": {"type": "str", "value": "eno0"},
                "keep": {"type": "int", "value": 7},
            },
            "sequences": [{"name": "保留", "cases": []}],
        }
        self.plan.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_updates_only_interface_and_creates_backup(self):
        backup = configure.update_plan_interface(self.plan, r"\Device\NPF_{NEW}")
        updated = json.loads(self.plan.read_text(encoding="utf-8"))
        self.assertIsNotNone(backup)
        self.assertTrue(backup.exists())
        self.assertEqual(updated["variables"]["column_ethercat_interface"]["value"], r"\Device\NPF_{NEW}")
        self.assertEqual(updated["variables"]["keep"], self.data["variables"]["keep"])
        self.assertEqual(updated["sequences"], self.data["sequences"])

    def test_same_interface_does_not_create_backup(self):
        self.assertIsNone(configure.update_plan_interface(self.plan, "eno0"))
        self.assertEqual(list(self.plan.parent.glob("测试.plan.bak-*")), [])

    def test_find_adapters_decodes_pysoem_bytes(self):
        pysoem = Mock()
        pysoem.find_adapters.return_value = [
            SimpleNamespace(name=b"\\Device\\NPF_{ABC}", desc=b"Intel Ethernet"),
        ]
        with patch.dict("sys.modules", pysoem=pysoem):
            adapters = configure.find_adapters()
        self.assertEqual(adapters, [{"name": r"\Device\NPF_{ABC}", "description": "Intel Ethernet"}])

    def test_cli_interface_argument_updates_plan(self):
        with patch("sys.stdout"):
            code = configure.main(["--plan", str(self.plan), "--interface", r"\Device\NPF_{CLI}"])
        self.assertEqual(code, 0)
        updated = json.loads(self.plan.read_text(encoding="utf-8"))
        self.assertEqual(updated["variables"]["column_ethercat_interface"]["value"], r"\Device\NPF_{CLI}")


if __name__ == "__main__":
    unittest.main()
