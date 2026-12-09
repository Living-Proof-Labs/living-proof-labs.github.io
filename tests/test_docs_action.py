# SPDX-License-Identifier: Apache-2.0
"""Verify the shared docs theme, templates, and composite action."""
import unittest
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[1]


class DocsThemeAndActionTests(unittest.TestCase):
    def test_brand_css_and_templates_exist(self):
        self.assertTrue((ROOT / 'brand/docs/brand.css').is_file())
        self.assertTrue((ROOT / 'brand/docs/README.md').is_file())
        self.assertTrue((ROOT / 'templates/generated-docs/Taskfile.yml').is_file())
        self.assertTrue((ROOT / 'templates/generated-docs/generate.py').is_file())

    def test_composite_action_exposes_brand_css(self):
        action = yaml.safe_load((ROOT / 'action.yml').read_text())
        self.assertEqual(action['runs']['using'], 'composite')
        self.assertIn('brand-css', action['outputs'])
        self.assertIn('destination', action['inputs'])


if __name__ == '__main__':
    unittest.main()
