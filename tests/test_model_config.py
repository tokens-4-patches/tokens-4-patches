import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from model_config import (  # noqa: E402
    DEFAULT,
    clear,
    default_path,
    describe,
    effective,
    load,
    normalize,
    save,
)


class ModelConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.config = Path(self.tmp.name) / "config" / "repos.txt"
        self.config.parent.mkdir(parents=True)
        self.path = default_path(self.config)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_default_path_and_effective(self) -> None:
        self.assertEqual(self.path, self.config.with_name("openrouter.model"))
        self.assertEqual(effective(""), f"openrouter/{DEFAULT}")
        self.assertEqual(effective("acme/model"), "openrouter/acme/model")

    def test_normalize_bare_and_full(self) -> None:
        self.assertEqual(normalize("deepseek/deepseek-v4.1-flash-1017"),
                         "deepseek/deepseek-v4.1-flash-1017")
        self.assertEqual(normalize("openrouter/deepseek/deepseek-v4.1-flash-1017"),
                         "deepseek/deepseek-v4.1-flash-1017")
        # openrouter/auto is a real OpenRouter slug, not a provider prefix.
        self.assertEqual(normalize("openrouter/auto"), "openrouter/auto")

    def test_rejects_bad_slugs(self) -> None:
        for value in ("", "   ", "just-a-model", "a b/c", "https://example.com/x"):
            if value.strip() == "":
                self.assertEqual(normalize(value), "")
                continue
            with self.assertRaises(ValueError, msg=repr(value)):
                normalize(value)

    def test_save_load_describe_and_clear(self) -> None:
        before = describe(self.path)
        self.assertFalse(before["configured"])
        self.assertEqual(before["effective"], f"openrouter/{DEFAULT}")

        saved = save(self.path, "openrouter/deepseek/deepseek-v4.1-flash-1017")
        self.assertTrue(saved["configured"])
        self.assertEqual(saved["model"], "deepseek/deepseek-v4.1-flash-1017")
        self.assertEqual(load(self.path), "deepseek/deepseek-v4.1-flash-1017")

        self.assertTrue(clear(self.path))
        self.assertFalse(self.path.exists())
        self.assertFalse(describe(self.path)["configured"])

    def test_blank_save_clears(self) -> None:
        save(self.path, "acme/model")
        save(self.path, "")
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
