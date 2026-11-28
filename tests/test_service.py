"""业务办理服务的端到端检查，复用 checks/check_flow.py 的可复现场景。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from checks.check_flow import main  # noqa: E402


class ServiceFlowChecks(unittest.TestCase):
    def test_full_revision_flow(self):
        main()


if __name__ == '__main__':
    unittest.main()
