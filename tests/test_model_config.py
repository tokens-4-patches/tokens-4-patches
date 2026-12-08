import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from model_config import (  # noqa: E402
    DEFAULT_MODEL,
    clear,
    default_path,
    describe,
    effective,
    effective_chain,
    load,
    load_chain,
    normalize,
    normalize_chain,
    parse,
    patch_model,
    patch_model_path,
    save,
    scan_model_path,
)

DEFAULT = "openrouter/deepseek/deepseek-v4.1-flash-1017"


class ModelConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.config = Path(self.tmp.name) / "config" / "repos.txt"
        self.config.parent.mkdir(parents=True)
        self.path = default_path(self.config)
        self.legacy = self.config.with_name("openrouter.model")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_default_path_and_effective(self) -> None:
        self.assertEqual(self.path, self.config.with_name("model.txt"))
        self.assertEqual(DEFAULT_MODEL, DEFAULT)
        self.assertEqual(effective(""), DEFAULT)
        self.assertEqual(effective("acme/model"), "openrouter/acme/model")
        self.assertEqual(effective("zai-coding-plan/glm-5.4"), "zai-coding-plan/glm-5.4")

    def test_normalize_upgrades_bare_slugs_and_keeps_qualified_models(self) -> None:
        self.assertEqual(normalize("deepseek/deepseek-v4.1-flash-1017"), DEFAULT)
        self.assertEqual(normalize("  openrouter/deepseek/deepseek-v4.1-flash-1017 \n"), DEFAULT)
        self.assertEqual(normalize("acme/model"), "openrouter/acme/model")
        self.assertEqual(normalize("zai-coding-plan/glm-5.4"), "zai-coding-plan/glm-5.4")
        # openrouter/auto is a real OpenRouter slug, not a provider prefix.
        self.assertEqual(normalize("openrouter/auto"), "openrouter/openrouter/auto")

    def test_parse_splits_the_provider_from_the_model(self) -> None:
        self.assertEqual(parse("zai-coding-plan/glm-5.4"), ("zai-coding-plan", "glm-5.4"))
        self.assertEqual(parse("openrouter/vendor/model"), ("openrouter", "vendor/model"))
        self.assertEqual(parse("vendor/model"), ("openrouter", "vendor/model"))

    def test_rejects_bad_slugs(self) -> None:
        for value in ("", "   ", "just-a-model", "a b/c", "https://example.com/x"):
            if value.strip() == "":
                self.assertEqual(normalize(value), "")
                continue
            with self.assertRaises(ValueError, msg=repr(value)):
                normalize(value)

    def test_load_falls_back_to_the_legacy_file_until_it_is_replaced(self) -> None:
        self.assertEqual(load(self.path), "")
        self.legacy.write_text("vendor/legacy\n")
        self.assertEqual(load(self.path), "openrouter/vendor/legacy")
        self.assertTrue(self.legacy.exists())
        saved = save(self.path, "zai-coding-plan/glm-5.4")
        self.assertTrue(saved["configured"])
        self.assertEqual(load(self.path), "zai-coding-plan/glm-5.4")
        self.assertTrue(self.path.exists())
        self.assertFalse(self.legacy.exists())   # the first save removes the legacy file

    def test_describe_reports_the_effective_model_and_its_provider(self) -> None:
        empty = describe(self.path)
        self.assertEqual(sorted(empty), ["configured", "default", "model", "models", "provider"])
        self.assertFalse(empty["configured"])
        self.assertEqual((empty["model"], empty["default"], empty["provider"]), (DEFAULT, DEFAULT, "openrouter"))
        self.assertEqual(empty["models"], [DEFAULT])
        saved = save(self.path, "zai-coding-plan/glm-5.4")
        self.assertTrue(saved["configured"])
        self.assertEqual(saved["model"], "zai-coding-plan/glm-5.4")
        self.assertEqual(saved["default"], DEFAULT)
        self.assertEqual(saved["provider"], "zai-coding-plan")
        self.assertEqual(load(self.path), "zai-coding-plan/glm-5.4")

    def test_save_and_clear_remove_both_files(self) -> None:
        save(self.path, "vendor/first")
        self.legacy.write_text("vendor/legacy\n")
        clear(self.path)
        self.assertFalse(self.path.exists())
        self.assertFalse(self.legacy.exists())
        self.assertEqual(describe(self.path)["model"], DEFAULT)

    def test_blank_save_clears(self) -> None:
        save(self.path, "acme/model")
        saved = save(self.path, "")
        self.assertFalse(self.path.exists())
        self.assertFalse(saved["configured"])

    def test_patch_models_are_qualified_from_every_source(self) -> None:
        # --model, then the project override, then the shared dashboard default,
        # then the older patch-only default, then OPENROUTER_MODEL, then the
        # built-in model.
        env = {"XDG_CONFIG_HOME": self.tmp.name, "OPENROUTER_MODEL": "",
               "T4P_DATA_ROOT": str(Path(self.tmp.name) / "data"), "T4P_STATE_DIR": ""}
        with patch.dict("os.environ", env):
            self.assertEqual(patch_model("acme/web", None), DEFAULT)   # the built-in default
            self.assertEqual(patch_model("acme/web", "vendor/cli"), "openrouter/vendor/cli")
            self.assertEqual(patch_model("acme/web", "zai-coding-plan/glm-5.4"), "zai-coding-plan/glm-5.4")
            project = patch_model_path("acme/web")
            project.parent.mkdir(parents=True)
            project.write_text("zai-coding-plan/glm-5.4\n")
            self.assertEqual(patch_model("acme/web", None), "zai-coding-plan/glm-5.4")
            default = patch_model_path()
            default.parent.mkdir(parents=True, exist_ok=True)
            default.write_text("openrouter/auto\n")
            self.assertEqual(patch_model("other/repo", None), "openrouter/openrouter/auto")   # the old patch default
            self.assertEqual(patch_model("acme/web", None), "zai-coding-plan/glm-5.4")        # the project override
            shared = scan_model_path()
            shared.parent.mkdir(parents=True, exist_ok=True)
            shared.write_text("zai-coding-plan/glm-5.4\n")
            self.assertEqual(patch_model("other/repo", None), "zai-coding-plan/glm-5.4")      # the shared default wins
            self.assertEqual(patch_model("acme/web", None), "zai-coding-plan/glm-5.4")        # still the project override
            with patch.dict("os.environ", {"OPENROUTER_MODEL": "vendor/env"}):
                self.assertEqual(patch_model("other/repo", None), "zai-coding-plan/glm-5.4")   # a saved default comes first
            shared.unlink()
            default.unlink()
            for value in ("vendor/env", "openrouter/vendor/env"):
                with self.subTest(OPENROUTER_MODEL=value), patch.dict("os.environ", {"OPENROUTER_MODEL": value}):
                    self.assertEqual(patch_model("other/repo", None), "openrouter/vendor/env")
            with patch.dict("os.environ", {"OPENROUTER_MODEL": "zai-coding-plan/glm-5.4"}):
                self.assertEqual(patch_model("other/repo", None), "zai-coding-plan/glm-5.4")
            with patch.dict("os.environ", {"OPENROUTER_MODEL": "not a model"}):
                with self.assertRaises(ValueError):
                    patch_model("other/repo", None)

    def test_a_chain_is_an_ordered_list_and_a_single_line_is_a_one_model_chain(self) -> None:
        self.assertEqual(normalize_chain(""), [])
        self.assertEqual(normalize_chain("vendor/one"), ["openrouter/vendor/one"])
        self.assertEqual(normalize_chain(["vendor/one", "zai-coding-plan/glm-5.4", "vendor/one"]),
                         ["openrouter/vendor/one", "zai-coding-plan/glm-5.4"])
        self.assertEqual(effective_chain([]), [DEFAULT])
        self.assertEqual(effective_chain(["vendor/one"]), ["openrouter/vendor/one"])
        save(self.path, ["vendor/one", "zai-coding-plan/glm-5.4"])
        self.assertEqual(self.path.read_text(), "openrouter/vendor/one\nzai-coding-plan/glm-5.4\n")
        self.assertEqual(load_chain(self.path), ["openrouter/vendor/one", "zai-coding-plan/glm-5.4"])
        self.assertEqual(load(self.path), "openrouter/vendor/one")
        self.assertEqual(describe(self.path)["models"], ["openrouter/vendor/one", "zai-coding-plan/glm-5.4"])
        self.legacy.write_text("vendor/legacy\n")
        self.path.unlink()
        self.assertEqual(load_chain(self.path), ["openrouter/vendor/legacy"])

    def test_patch_model_chain_uses_the_first_model_until_patch_workers_fall_back(self) -> None:
        with patch.dict("os.environ", {"XDG_CONFIG_HOME": self.tmp.name, "OPENROUTER_MODEL": "",
                                       "T4P_DATA_ROOT": str(Path(self.tmp.name) / "data"),
                                       "T4P_STATE_DIR": ""}):
            default = patch_model_path()
            default.parent.mkdir(parents=True, exist_ok=True)
            default.write_text("vendor/one\nzai-coding-plan/glm-5.4\n")
            from model_config import patch_models
            self.assertEqual(patch_models("acme/web"), ["openrouter/vendor/one", "zai-coding-plan/glm-5.4"])
            self.assertEqual(patch_model("acme/web", None), "openrouter/vendor/one")

    def test_command_line_sets_shows_and_resets(self) -> None:
        script = Path(__file__).resolve().parent.parent / "scripts" / "model_config.py"

        def run(*args: str):
            return subprocess.run([sys.executable, str(script), "--config", str(self.path), *args],
                                  capture_output=True, text=True)

        self.legacy.write_text("vendor/legacy\n")
        self.assertEqual(run("show").stdout.strip(), "openrouter/vendor/legacy")
        self.assertEqual(json.loads(run("set", "zai-coding-plan/glm-5.4").stdout)["model"], "zai-coding-plan/glm-5.4")
        self.assertFalse(self.legacy.exists())
        self.assertEqual(run("show").stdout.strip(), "zai-coding-plan/glm-5.4")
        self.assertEqual(run("set", "bad model").returncode, 1)
        self.assertEqual(load(self.path), "zai-coding-plan/glm-5.4")
        self.assertEqual(json.loads(run("reset").stdout),
                         {"model": DEFAULT, "models": [DEFAULT], "configured": False, "default": DEFAULT, "provider": "openrouter"})
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
