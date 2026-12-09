# SPDX-License-Identifier: Apache-2.0
"""Verify the shared build-manual composite action."""
import unittest
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[1]


class BuildManualActionTests(unittest.TestCase):
    def test_shared_build_manual_action_covers_preview_and_release(self):
        action_path = ROOT / '.github/actions/build-manual/action.yml'
        self.assertTrue(action_path.is_file())
        action = yaml.safe_load(action_path.read_text())
        self.assertEqual(action['runs']['using'], 'composite')
        for required_input in ('mode', 'version', 'release-tag', 'source-commit', 'brand-destination'):
            self.assertIn(required_input, action['inputs'])
        for required_output in ('brand-css', 'artifact-name', 'artifact-id', 'tar-sha256'):
            self.assertIn(required_output, action['outputs'])
        self.assertTrue((action_path.parent / '../../../brand/docs/brand.css').resolve().is_file())


if __name__ == '__main__':
    unittest.main()
