import os
import unittest
from unittest.mock import patch

from app.config import env_flag


class EnvironmentFlagTests(unittest.TestCase):
    def test_missing_value_uses_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(env_flag("RUN_MATCH_WORKER", default=True))
            self.assertFalse(env_flag("OPTIONAL_FEATURE", default=False))


    def test_false_spellings_disable_flag(self):
        for value in ("0", "false", "FALSE", "no", "off", ""):
            with self.subTest(value=value), patch.dict(os.environ, {"FLAG": value}):
                self.assertFalse(env_flag("FLAG", default=True))


    def test_true_spellings_enable_flag(self):
        for value in ("1", "true", "TRUE", "yes", "on", "enabled"):
            with self.subTest(value=value), patch.dict(os.environ, {"FLAG": value}):
                self.assertTrue(env_flag("FLAG", default=False))


if __name__ == "__main__":
    unittest.main()
