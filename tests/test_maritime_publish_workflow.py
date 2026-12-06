"""Exercise actual staging, guards and parentless runtime publishing using local Git."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github/workflows/update-maritime-layers.yml'
ROUTE_FILES = ('data/russian_route_state.json', 'data/russian_portcall_history.jsonl')
HISTORY_FILES = ('public/data/vessels/voi_history_14d.jsonl',
                 'public/data/vessels/voi_history_14d/manifest.json',
                 'public/downloads/voi_history_14d_manifest.json')


def git(root, *args):
    return subprocess.check_output(['git', *args], cwd=root, text=True, stderr=subprocess.PIPE).strip()


def step_body(source, name):
    step = source.split('      - name: ' + name, 1)[1]
    return textwrap.dedent(re.search(r'(?m)        run: \|\n((?:          .*\n|\n)*)', step)[1])


class MaritimePublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.origin = self.root / 'origin.git'
        git(self.root, 'init', '--bare', '--initial-branch=main', str(self.origin))
        self.seed = self.root / 'seed'
        git(self.root, 'init', '--initial-branch=main', str(self.seed))
        git(self.seed, 'config', 'user.name', 'Test')
        git(self.seed, 'config', 'user.email', 'test@example.invalid')
        source = WORKFLOW.read_text()
        self.stage_script = step_body(source, 'Stage maritime layer outputs')
        self.publish_script = step_body(source, 'Commit updated outputs')
        self.required = re.search(r'required_outputs=\((.*?)\n\)', self.stage_script, re.S)[1].split()
        self.env = {**os.environ, 'GITHUB_REF_NAME': 'main', 'NTFY_ENABLED': 'false',
                    'GITHUB_ENV': str(self.root / 'env'), 'GITHUB_OUTPUT': str(self.root / 'output'),
                    'PYTHONDONTWRITEBYTECODE': '1', 'RUNTIME_DATA_BRANCH': 'runtime-data',
                    'TEST_GUARD_MARKER': str(self.root / 'guard-ran')}
        self.env.pop('RUNTIME_DATA_BASE', None)
        self.guard_marker = self.root / 'guard-ran'

    @staticmethod
    def write(root, name, value):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)

    def run_step(self, command, **extra_env):
        result = subprocess.run(command, cwd=self.work, env={**self.env, **extra_env},
                                capture_output=True, text=True, timeout=30)
        env_file = self.root / 'env'
        if env_file.exists():
            for line in env_file.read_text().splitlines():
                key, value = line.split('=', 1)
                self.env[key] = value
        return result

    def prepare(self, route_exists=True):
        files = self.required + ['README.md']
        if route_exists:
            files += list(ROUTE_FILES)
        for name in files:
            self.write(self.seed, name, 'before\n')
        self.write(self.seed, 'data/voi_history_14d/manifest.json', '{"parts":[]}\n')
        self.write(self.seed, 'public/data/manifest.json', '{}\n')
        self.write(self.seed, 'public/downloads/manifest.json', '{"products":[]}\n')
        (self.seed / 'scripts').mkdir()
        for name in ('runtime_data_store.py', 'build_public_manifest.py'):
            shutil.copyfile(ROOT / 'scripts' / name, self.seed / 'scripts' / name)
        self.write(self.seed, 'scripts/repo_storage_guard.py',
                   'import os\nfrom pathlib import Path\nPath(os.environ["TEST_GUARD_MARKER"]).write_text("checked")\nraise SystemExit(int(os.environ.get("TEST_GUARD_STATUS", "0")))\n')
        git(self.seed, 'add', '.')
        git(self.seed, 'commit', '-m', 'fixture baseline')
        git(self.seed, 'branch', 'runtime-data')
        git(self.seed, 'remote', 'add', 'origin', str(self.origin))
        git(self.seed, 'push', 'origin', 'main', 'runtime-data')
        self.work = self.root / 'runner'
        git(self.root, 'clone', '--depth=1', self.origin.as_uri(), str(self.work))
        result = self.run_step(['python', 'scripts/runtime_data_store.py', 'restore'])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for name in self.required + list(ROUTE_FILES):
            self.write(self.work, name, 'new generated value\n')
        self.write(self.work, 'public/data/manifest.json', '{"updated":true}\n')

    def publish(self):
        result = self.run_step(['bash', '-c', self.stage_script])
        if result.returncode:
            return result
        result = self.run_step(['python', 'scripts/repo_storage_guard.py'])
        if result.returncode:
            return result
        return self.run_step(['bash', '-c', self.publish_script])

    def runtime(self, name):
        return git(self.origin, 'show', 'runtime-data:' + name)

    def runtime_sha(self):
        return git(self.origin, 'rev-parse', 'runtime-data')

    def assert_published(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.guard_marker.exists())
        for name in ROUTE_FILES:
            self.assertEqual(self.runtime(name), 'new generated value')
        self.assertEqual(len(git(self.origin, 'rev-list', '--parents', '-n', '1', 'runtime-data').split()), 1)
        self.assertEqual(git(self.origin, 'show', 'main:README.md'), 'before')

    def test_updated_route_state_and_events_are_committed(self):
        self.prepare()
        self.assert_published(self.publish())

    def test_first_route_files_are_committed(self):
        self.prepare(route_exists=False)
        self.assert_published(self.publish())

    def test_concurrent_unrelated_upstream_commit_is_preserved(self):
        self.prepare()
        self.write(self.seed, 'README.md', 'upstream documentation update\n')
        git(self.seed, 'add', 'README.md')
        git(self.seed, 'commit', '-m', 'concurrent source change')
        git(self.seed, 'push', 'origin', 'main')
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.runtime(ROUTE_FILES[0]), 'new generated value')
        self.assertEqual(git(self.origin, 'show', 'main:README.md'), 'upstream documentation update')

    def test_unexpected_tracked_change_is_not_hidden_or_published(self):
        self.prepare()
        self.write(self.work, 'README.md', 'unexpected runner change\n')
        result = self.publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('README.md', result.stdout)
        self.assertFalse(self.guard_marker.exists())
        self.assertEqual(git(self.origin, 'show', 'main:README.md'), 'before')

    def prepare_history(self):
        self.prepare()
        self.assert_published(self.publish())
        self.first_publication = self.runtime_sha()
        for name in HISTORY_FILES:
            self.write(self.work, name, '{"parts":[]}\n' if name.endswith('.json') else 'new history\n')

    def publish_history(self, reject=False):
        script = (ROOT / 'scripts/commit_public_history.sh').read_text()
        return self.run_step(['bash', '-c', script], TEST_GUARD_STATUS='1' if reject else '0')

    def test_public_history_uses_a_separate_commit_after_current_positions(self):
        self.prepare_history()
        result = self.publish_history()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotEqual(self.runtime_sha(), self.first_publication)
        self.assertEqual(len(git(self.origin, 'rev-list', '--parents', '-n', '1', 'runtime-data').split()), 1)
        self.assertEqual(self.runtime(HISTORY_FILES[0]), 'new history')
        self.assertEqual(self.runtime('data/voi_snapshot_latest.json'), 'new generated value')

    def test_history_guard_failure_preserves_published_current_positions(self):
        self.prepare_history()
        result = self.publish_history(reject=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.runtime_sha(), self.first_publication)
        self.assertEqual(self.runtime('data/voi_snapshot_latest.json'), 'new generated value')

    def test_history_rejects_unexpected_tracked_changes(self):
        self.prepare_history()
        self.write(self.work, 'README.md', 'unexpected history runner change\n')
        result = self.publish_history()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.runtime_sha(), self.first_publication)
        self.assertIn('README.md', result.stdout)

    def test_history_requires_manifest_before_publication(self):
        self.prepare_history()
        (self.work / HISTORY_FILES[1]).unlink()
        result = self.publish_history()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('required public history output missing', result.stdout)
        self.assertEqual(self.runtime_sha(), self.first_publication)

    def test_history_push_failure_does_not_roll_back_current_positions(self):
        self.prepare_history()
        hook = self.origin / 'hooks/pre-receive'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        result = self.publish_history()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('publication failed', result.stdout)
        self.assertEqual(self.runtime_sha(), self.first_publication)
        self.assertEqual(self.runtime('data/voi_snapshot_latest.json'), 'new generated value')

    def test_history_publication_preserves_a_concurrent_source_commit(self):
        self.prepare_history()
        self.write(self.seed, 'README.md', 'concurrent source change before history publication\n')
        git(self.seed, 'add', 'README.md')
        git(self.seed, 'commit', '-m', 'concurrent source change')
        git(self.seed, 'push', 'origin', 'main')
        result = self.publish_history()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(git(self.origin, 'show', 'main:README.md'), 'concurrent source change before history publication')
        self.assertEqual(self.runtime(HISTORY_FILES[0]), 'new history')


if __name__ == '__main__':
    unittest.main()
