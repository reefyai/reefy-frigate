import contextlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from promote_intel_release import promote

SOURCE = '1' * 40
VERSION = '0.18.2-reefy.2030-01-01-00'
HELD = '0.18.2-tensorrt-reefy.2030-01-01-00'
DIGEST = 'sha256:' + 'c' * 64


class Github:
    def __init__(self):
        self.qualified = True
        self.failed_job = False
        self.tag = None
        self.writes = []

    def __call__(self, path, data=None):
        if data is not None:
            self.writes.append((path, data))
            self.tag = data['sha']
            return {'object': {'sha': self.tag}}
        if path.startswith('actions/workflows/'):
            return {'workflow_runs': [{'id': 7, 'head_sha': SOURCE, 'status': 'completed', 'conclusion': 'success'}] if self.qualified else []}
        if path.startswith('actions/runs/'):
            jobs = [{'name': n, 'status': 'completed', 'conclusion': 'success'} for n in ('manifests', 'regression (intel)', 'regression (nvidia)')]
            if self.failed_job:
                jobs[-1]['conclusion'] = 'failure'
            return {'jobs': jobs}
        if self.tag:
            return {'object': {'sha': self.tag}}
        raise urllib.error.HTTPError('https://example.invalid', 404, 'missing', {}, None)


class Registry:
    def __init__(self):
        self.images = {'sha-' + SOURCE + '-intel': (b'synthetic-manifest', 'synthetic-media', DIGEST),
                       HELD: (b'held-manifest', 'synthetic-media', 'sha256:' + 'd' * 64)}
        self.writes = []
        self.source = SOURCE

    def manifest(self, tag):
        return self.images.get(tag)

    def labels(self, raw):
        return {'org.opencontainers.image.revision': self.source,
                'org.opencontainers.image.version': VERSION,
                'org.opencontainers.image.base.name': 'ghcr.io/blakeblackshear/frigate:0.18.2',
                'org.opencontainers.image.base.digest': 'sha256:' + 'a' * 64}

    @contextlib.contextmanager
    def request(self, path, method, data, media):
        self.writes.append((path, method))
        self.images[path.removeprefix('manifests/')] = (data, media, DIGEST)
        yield SimpleNamespace(headers={'Docker-Content-Digest': DIGEST})


class IntelPromotion(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        for variant, version in (('intel', VERSION), ('nvidia', HELD)):
            (self.root / variant).mkdir()
            (self.root / variant / 'app.json').write_text(json.dumps({'version': version,
                'slug': 'frigate-intel' if variant == 'intel' else 'frigate',
                'image': 'ghcr.io/reefyai/reefy-frigate:' + version,
                'upstream_image': 'ghcr.io/blakeblackshear/frigate:0.18.2'}))
        (self.root / 'upstream-lock.json').write_text(json.dumps({'intel': {'image': 'ghcr.io/blakeblackshear/frigate:0.18.2', 'digest': 'sha256:' + 'a' * 64}}))
        self.github, self.registry = Github(), Registry()

    def tearDown(self):
        self.directory.cleanup()

    def run_promotion(self):
        return promote(SOURCE, self.root, self.github, self.registry)

    def test_success_writes_only_intel_image_and_source_tag(self):
        held = self.registry.images[HELD]
        result = self.run_promotion()
        self.assertEqual(self.registry.writes, [('manifests/' + VERSION, 'PUT')])
        self.assertEqual(self.github.writes, [('git/refs', {'ref': 'refs/tags/' + VERSION, 'sha': SOURCE})])
        self.assertEqual(self.registry.images[HELD], held)
        self.assertEqual(result['nvidia_registry_writes'], 0)

    def test_existing_matching_release_is_idempotent(self):
        self.registry.images[VERSION] = self.registry.images['sha-' + SOURCE + '-intel']
        self.github.tag = SOURCE
        self.run_promotion()
        self.assertEqual(self.registry.writes, [])
        self.assertEqual(self.github.writes, [])

    def test_unqualified_source_cannot_publish(self):
        self.github.qualified = False
        with self.assertRaisesRegex(ValueError, 'release gate'):
            self.run_promotion()
        self.assertEqual(self.registry.writes + self.github.writes, [])

    def test_failed_nvidia_gate_blocks_intel_promotion(self):
        self.github.failed_job = True
        with self.assertRaisesRegex(ValueError, 'release gate'):
            self.run_promotion()
        self.assertEqual(self.registry.writes + self.github.writes, [])

    def test_wrong_candidate_source_cannot_publish(self):
        self.registry.source = '2' * 40
        with self.assertRaisesRegex(ValueError, 'provenance'):
            self.run_promotion()
        self.assertEqual(self.registry.writes + self.github.writes, [])

    def test_conflicting_immutable_release_cannot_publish(self):
        self.registry.images[VERSION] = (b'wrong', 'synthetic-media', 'sha256:' + 'e' * 64)
        with self.assertRaisesRegex(ValueError, 'immutable'):
            self.run_promotion()
        self.assertEqual(self.registry.writes + self.github.writes, [])


if __name__ == '__main__':
    unittest.main()
