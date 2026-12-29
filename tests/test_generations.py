import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from synex_immutable.errors import UsageError
from synex_immutable.generations import (
    format_generation,
    generation_number,
    next_generation_name,
    sort_generation_names,
    validate_generation_name,
)


class GenerationTests(unittest.TestCase):
    def test_valid_generation(self):
        self.assertEqual(validate_generation_name("gen-0001"), "gen-0001")
        self.assertEqual(generation_number("gen-0001"), 1)

    def test_invalid_generation_names(self):
        for value in ("gen-1", "gen-00001", "gen-10000", "latest", "current", "2"):
            with self.subTest(value=value):
                with self.assertRaises(UsageError):
                    validate_generation_name(value)

    def test_numeric_order(self):
        self.assertEqual(
            sort_generation_names(["gen-0010", "gen-0002", "gen-0001"]),
            ["gen-0001", "gen-0002", "gen-0010"],
        )

    def test_next_generation_uses_maximum_without_changing_current(self):
        self.assertEqual(next_generation_name(["gen-0001", "gen-0003"]), "gen-0004")

    def test_format_limit(self):
        self.assertEqual(format_generation(9999), "gen-9999")
        with self.assertRaises(UsageError):
            format_generation(10000)
