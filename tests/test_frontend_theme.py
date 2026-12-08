import re
import unittest
from pathlib import Path


FRONTEND = Path(__file__).resolve().parents[1] / 'frontend'


class FrontendThemeTest(unittest.TestCase):
    def test_the_combobox_does_not_override_the_host_color_scheme(self):
        css = (FRONTEND / 'winnow-combobox.css').read_text()
        # The layer would otherwise win over Aksel's :root/.light/.dark rules and
        # make native controls follow the OS instead of the selected theme.
        self.assertIsNone(re.search(r':root\s*\{[^}]*\bcolor-scheme\s*:', css, re.S))

    def test_component_overrides_use_the_current_aksel_prefix(self):
        css = (FRONTEND / 'theme.css').read_text()
        self.assertNotIn('navds-', css)
        self.assertIn('.aksel-expansioncard__header-button', css)


if __name__ == '__main__':
    unittest.main()
