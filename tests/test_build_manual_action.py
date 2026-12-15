# SPDX-License-Identifier: Apache-2.0
"""Verify the shared build-manual composite action and Node 24 action pins."""
import re
import unittest
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[1]

NODE24_MIN_MAJOR = {
    'actions/checkout': 6,
    'actions/upload-artifact': 6,
    'actions/download-artifact': 7,
    'actions/upload-pages-artifact': 5,
    'actions/deploy-pages': 5,
    'astral-sh/setup-uv': 7,
    'actions/setup-node': 5,
    'go-task/setup-task': 2,
}
USES_RE = re.compile(
    r'^\s*-?\s*uses:\s*(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:/[^\s@]*)?@(?P<ref>[0-9a-f]{40})\s*#\s*v(?P<major>\d+)\.\d+\.\d+\s*$'
)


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

    def test_no_node20_third_party_action_pins_remain(self):
        files = sorted((ROOT / '.github').rglob('*.yml')) + sorted((ROOT / '.github').rglob('*.yaml'))
        self.assertTrue(files)
        checked = 0
        for path in files:
            for lineno, line in enumerate(path.read_text().splitlines(), 1):
                stripped = line.lstrip()
                if not (stripped.startswith('uses:') or stripped.startswith('- uses:')):
                    continue
                target = stripped.split('uses:', 1)[1].strip()
                if target.startswith(('./', '$/')):
                    continue
                if target.startswith('Living-Proof-Labs/living-proof-labs.github.io/'):
                    self.fail(f'{path.relative_to(ROOT)}:{lineno} must use same-repo $/ instead of self-pinning: {line!r}')
                if target.startswith('Living-Proof-Labs/'):
                    continue
                match = USES_RE.match(line)
                self.assertIsNotNone(
                    match,
                    f'{path.relative_to(ROOT)}:{lineno} must pin a full 40-char SHA with # vX.Y.Z: {line!r}',
                )
                repo = match.group('repo')
                major = int(match.group('major'))
                self.assertIn(repo, NODE24_MIN_MAJOR, f'Unclassified external action {repo} at {path}:{lineno}')
                self.assertGreaterEqual(
                    major,
                    NODE24_MIN_MAJOR[repo],
                    f'{path.relative_to(ROOT)}:{lineno} pins {repo} v{major}, below Node 24 minimum v{NODE24_MIN_MAJOR[repo]}',
                )
                checked += 1
        self.assertGreater(checked, 0)


if __name__ == '__main__':
    unittest.main()
