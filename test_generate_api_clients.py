#!/usr/bin/env python3
"""
Tests for generate_api_clients.py — spec discovery, domain validation, and
the generator target table.

Exercises collect_specs() directly over temporary directories: discovery
order, path dedup across repeated and aliased spec directories, and the
rejection rules for missing directories, empty domains, dot-only domains,
package names and duplicate domains. Also pins the GENERATORS table literal
and the package-name generator set so existing targets cannot drift
silently. Runnable with plain python3 (prints OK/FAIL
per test and exits nonzero on failure) and with pytest.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path


def _load_module():
    """Import scripts/generate_api_clients.py (no package __init__. needed)."""
    script = Path(__file__).resolve().parent / "scripts" / "generate_api_clients.py"
    spec = importlib.util.spec_from_file_location("generate_api_clients", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GAC = _load_module()


class TestCollectSpecs(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def write_spec(self, directory, filename, content="{}"):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / filename
        path.write_text(content)
        return path

    def collect(self, spec_dirs, require_package_names=False):
        return GAC.collect_specs(spec_dirs, require_package_names, explicit_dirs=True)

    def expect_error(self, spec_dirs, require_package_names=False):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                self.collect(spec_dirs, require_package_names)
        self.assertEqual(raised.exception.code, 1)
        return stderr.getvalue()

    def test_discovers_specs_sorted_within_each_directory(self):
        first = self.write_spec(self.root / "one", "beta_openapi.json")
        second = self.write_spec(self.root / "one", "alpha_openapi.json")
        third = self.write_spec(self.root / "two", "gamma_openapi.json")
        self.assertEqual(
            self.collect([self.root / "one", self.root / "two"]),
            [("alpha", second), ("beta", first), ("gamma", third)],
        )

    def test_same_directory_listed_twice_yields_each_spec_once(self):
        path = self.write_spec(self.root / "one", "alpha_openapi.json")
        self.assertEqual(
            self.collect([self.root / "one", self.root / "one"]),
            [("alpha", path)],
        )

    def test_spec_aliased_by_symlink_yields_once(self):
        real = self.write_spec(self.root / "one", "alpha_openapi.json")
        (self.root / "two").mkdir()
        (self.root / "two" / "alias_openapi.json").symlink_to(real)
        self.assertEqual(
            self.collect([self.root / "one", self.root / "two"]),
            [("alpha", real)],
        )

    def test_missing_directory_exits_naming_it(self):
        message = self.expect_error([self.root / "nowhere"])
        self.assertIn("nowhere", message)

    def test_empty_domain_is_always_rejected(self):
        self.write_spec(self.root, "_openapi.json")
        message = self.expect_error([self.root], require_package_names=False)
        self.assertIn("_openapi.json", message)

    def test_dot_only_domain_is_always_rejected(self):
        self.write_spec(self.root, ".._openapi.json")
        message = self.expect_error([self.root], require_package_names=False)
        self.assertIn(".._openapi.json", message)
        self.assertIn("invalid domain '..'", message)

    def test_package_name_rule_applies_only_when_package_generators_run(self):
        self.write_spec(self.root, "user-profile_openapi.json")
        message = self.expect_error([self.root], require_package_names=True)
        self.assertIn("user-profile", message)
        self.assertEqual(len(self.collect([self.root])), 1)

    def test_valid_package_domain_passes_the_name_rule(self):
        path = self.write_spec(self.root, "user_profile_openapi.json")
        self.assertEqual(
            self.collect([self.root], require_package_names=True),
            [("user_profile", path)],
        )

    def test_duplicate_domain_exits_naming_both_files(self):
        self.write_spec(self.root / "one", "alpha_openapi.json")
        self.write_spec(self.root / "two", "alpha_openapi.json")
        message = self.expect_error([self.root / "one", self.root / "two"])
        self.assertIn("duplicate domain 'alpha'", message)
        self.assertIn("one", message)
        self.assertIn("two", message)


class TestGenerators(unittest.TestCase):
    def test_generators_table_is_exactly_the_expected_set(self):
        self.assertEqual(GAC.GENERATORS, {
            "dart-dio": {
                "output_dir": "dart",
                "additional_properties": [
                    "serializationLibrary=json_serializable",
                    "pubName={domain}_api",
                ],
            },
            "typescript-axios": {
                "output_dir": "typescript",
                "additional_properties": [
                    "npmName=@geniusventures/api-client",
                    "supportsES6=true",
                ],
            },
            "javascript": {
                "output_dir": "javascript",
                "additional_properties": [
                    "usePromises=true",
                    "emitModelMethods=true",
                ],
            },
            "python": {
                "output_dir": "python",
                "additional_properties": ["packageName={domain}_api"],
            },
        })

    def test_package_name_generator_set_is_pinned(self):
        self.assertEqual(GAC.PACKAGE_NAME_GENERATORS, {"dart-dio", "python"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
