"""Integration checks for the real bundled and custom YARA rules."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_SRC = Path(__file__).resolve().parents[1] / "src"
if str(PROJECT_SRC) not in sys.path:
    sys.path.insert(0, str(PROJECT_SRC))

try:
    import yara
except ImportError as exc:  # pragma: no cover - depends on optional test environment
    raise unittest.SkipTest("real yara-python is not installed") from exc

if getattr(yara, "__yarasort_test_stub__", False):  # pragma: no cover - test discovery order
    raise unittest.SkipTest("GUI/engine tests installed a YARA stub; run this suite with yara-python")

from yarasort.classify import Classifier, compile_rules, rule_names
from yarasort.config import load_config


class YaraRuleIntegrationTests(unittest.TestCase):
    def test_bundled_rules_compile_and_classify_content_not_extension(self):
        config = load_config()
        rules = compile_rules()
        names = rule_names(rules)
        self.assertTrue({rule for rule, _folder in config.categories}.issubset(names))

        with tempfile.TemporaryDirectory() as raw:
            disguised_pdf = Path(raw) / "looks-like-a-photo.jpg"
            disguised_pdf.write_bytes(b"%PDF-1.7\nYaraSort integration fixture\n")
            classifier = Classifier(
                config.categories,
                config.extra_rules,
                config.max_scan_mb * 1024 * 1024,
                config.other_folder,
            )
            self.assertEqual(classifier.classify(disguised_pdf), "Documents")

    def test_custom_category_rules_are_loaded_and_prioritized(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            rules_path = base / "custom.yar"
            rules_path.write_text(
                'rule YaraSort_Private_Test { strings: $sig = "YARASORT_PRIVATE_FIXTURE" condition: $sig at 0 }\n',
                encoding="utf-8",
            )
            config_path = base / "config.toml"
            config_path.write_text(
                '[general]\n'
                f"extra_rules = [{json.dumps(str(rules_path))}]\n"
                '\n[[custom_category]]\n'
                'rule = "YaraSort_Private_Test"\n'
                'folder = "Private"\n',
                encoding="utf-8",
            )
            config = load_config(config_path)
            fixture = base / "fixture.bin"
            fixture.write_bytes(b"YARASORT_PRIVATE_FIXTURE and ordinary data")
            classifier = Classifier(
                config.categories,
                config.extra_rules,
                config.max_scan_mb * 1024 * 1024,
                config.other_folder,
            )
            self.assertEqual(classifier.classify(fixture), "Private")


if __name__ == "__main__":
    unittest.main()
