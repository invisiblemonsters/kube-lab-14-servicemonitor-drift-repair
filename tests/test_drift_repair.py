from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from drift_repair import load, plan_repair, preview_repair

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / 'examples'


class DriftRepairTest(unittest.TestCase):
    def setUp(self):
        self.binding = load(EXAMPLES / 'binding.json')
        self.child = load(EXAMPLES / 'drifted.json')
        self.concurrent = load(EXAMPLES / 'concurrent.json')

    def plan(self):
        return plan_repair(self.binding, self.child)

    def check_blocked(self, reason):
        before = deepcopy(self.child)
        result = preview_repair(self.binding, self.child, self.concurrent)
        self.assertEqual((result['action'], result['reason'], result['patch']), ('blocked', reason, []))
        self.assertNotIn('previewMonitor', result)
        self.assertEqual(self.child, before)

    def test_guarded_minimal_patch(self):
        result = self.plan()
        self.assertEqual(result['action'], 'planned')
        self.assertEqual(result['target'], dict(apiVersion='monitoring.coreos.com/v1', kind='ServiceMonitor',
                                                name='demo-api', namespace='demo'))
        self.assertEqual(result['patch'], [
            {'op': 'test', 'path': '/metadata/uid', 'value': 'monitor-demo-1'},
            {'op': 'test', 'path': '/metadata/resourceVersion', 'value': 'snapshot-a'},
            {'op': 'replace', 'path': '/spec/selector/matchLabels', 'value': {'app': 'demo-api'}},
            {'op': 'replace', 'path': '/spec/endpoints/0/port', 'value': 'metrics'},
        ])
        result['patch'][2]['value']['app'] = 'mutated'
        self.assertEqual(self.binding['spec']['serviceLabels'], {'app': 'demo-api'})

    def test_preview_preserves_unmanaged_fields_and_is_idempotent(self):
        self.child['spec']['selector']['matchExpressions'] = []
        self.child['spec']['endpoints'][0]['relabelings'] = [{'targetLabel': 'demo'}]
        self.child['status'] = {'example': 'preserve'}
        observed = deepcopy(self.child)
        before_write = deepcopy(self.child)
        result = preview_repair(self.binding, observed, before_write)
        self.assertEqual(result['action'], 'previewed')
        expected = deepcopy(self.child)
        expected['spec']['selector']['matchLabels'] = {'app': 'demo-api'}
        expected['spec']['endpoints'][0]['port'] = 'metrics'
        self.assertEqual(result['previewMonitor'], expected)
        self.assertEqual(observed, self.child)
        self.assertEqual(before_write, self.child)
        replay = deepcopy(result['previewMonitor'])
        replay['metadata']['resourceVersion'] = 'read-after-write'
        noop = preview_repair(self.binding, replay, None)
        self.assertEqual((noop['action'], noop['patch']), ('noop', []))
        self.assertNotIn('previewMonitor', noop)

    def test_missing_selector_and_port_use_add(self):
        for selector_exists in (True, False):
            with self.subTest(selector_exists=selector_exists):
                before = deepcopy(self.child)
                del before['spec']['endpoints'][0]['port']
                if selector_exists:
                    before['spec']['selector'] = {'matchExpressions': []}
                    path = '/spec/selector/matchLabels'
                else:
                    del before['spec']['selector']
                    path = '/spec/selector'
                result = preview_repair(self.binding, before, before)
                self.assertEqual([(e['op'], e['path']) for e in result['patch'][2:]],
                                 [('add', path), ('add', '/spec/endpoints/0/port')])
                self.assertEqual(plan_repair(self.binding, result['previewMonitor'])['action'], 'noop')

    def test_changes_only_one_field_when_possible(self):
        for field in ('selector', 'port'):
            with self.subTest(field=field):
                child = deepcopy(self.child)
                if field == 'selector':
                    child['spec']['endpoints'][0]['port'] = 'metrics'
                    path = '/spec/selector/matchLabels'
                else:
                    child['spec']['selector']['matchLabels'] = {'app': 'demo-api'}
                    path = '/spec/endpoints/0/port'
                self.assertEqual([op['path'] for op in plan_repair(self.binding, child)['patch'][2:]], [path])

    def test_concurrent_version_and_replan_preserve_new_setting(self):
        before = deepcopy(self.concurrent)
        conflict = preview_repair(self.binding, self.child, self.concurrent)
        self.assertEqual((conflict['action'], conflict['reason']), ('conflict', 'VersionChanged'))
        self.assertNotIn('previewMonitor', conflict)
        self.assertEqual(self.concurrent, before)
        fresh = preview_repair(self.binding, self.concurrent, self.concurrent)
        self.assertEqual(fresh['patch'][1]['value'], 'snapshot-b')
        self.assertEqual(fresh['previewMonitor']['spec']['endpoints'][0]['interval'], '60s')

    def test_recreated_or_deleted_child_cannot_receive_old_patch(self):
        replaced = deepcopy(self.child)
        replaced['metadata']['uid'] = 'replacement-with-same-version'
        for at_write, reason in ((replaced, 'ChildReplaced'), (None, 'ChildDisappeared')):
            with self.subTest(reason=reason):
                result = preview_repair(self.binding, self.child, at_write)
                self.assertEqual((result['action'], result['reason']), ('conflict', reason))
                self.assertNotIn('previewMonitor', result)

    def test_same_version_with_different_document_is_invalid(self):
        self.concurrent['metadata']['resourceVersion'] = self.child['metadata']['resourceVersion']
        with self.assertRaisesRegex(ValueError, 'snapshots disagree'):
            preview_repair(self.binding, self.child, self.concurrent)

    def test_wrong_snapshot_identity_is_invalid_in_both_positions(self):
        for key in ('name', 'namespace'):
            with self.subTest(key=key):
                wrong = deepcopy(self.child)
                wrong['metadata'][key] = 'other'
                with self.assertRaisesRegex(ValueError, 'expected ServiceMonitor'):
                    plan_repair(self.binding, wrong)
                with self.assertRaisesRegex(ValueError, 'expected ServiceMonitor'):
                    preview_repair(self.binding, self.child, wrong)

    def test_noncontrolling_foreign_and_multiple_owners_are_blocked(self):
        for problem in ('former-binding', 'noncontrolling', 'multiple'):
            with self.subTest(problem=problem):
                self.child = load(EXAMPLES / 'drifted.json')
                refs = self.child['metadata']['ownerReferences']
                if problem == 'former-binding':
                    refs[0]['uid'] = 'former-binding'
                elif problem == 'noncontrolling':
                    refs[0]['controller'] = False
                else:
                    refs.append(dict(refs[0], uid='other-owner'))
                self.check_blocked('OwnershipConflict')

    def test_missing_or_terminating_resources_are_blocked(self):
        observed = self.child
        self.child = None
        self.check_blocked('ChildMissing')
        self.child = observed
        self.child['metadata']['deletionTimestamp'] = '2025-01-01T00:00:00Z'
        self.check_blocked('ChildTerminating')
        self.binding['metadata']['deletionTimestamp'] = '2025-01-01T00:00:00Z'
        self.check_blocked('BindingTerminating')

    def test_no_guessing_at_target_port_or_endpoint_index(self):
        observed = deepcopy(self.child)
        for endpoints, reason in (([], 'AmbiguousEndpoint'), ([{}, {}], 'AmbiguousEndpoint'),
                                  ([{'targetPort': 'http'}], 'UnsupportedTargetPort'),
                                  ([{'targetPort': 8080}], 'UnsupportedTargetPort')):
            with self.subTest(endpoints=endpoints):
                self.child['spec']['endpoints'] = endpoints
                self.check_blocked(reason)
        self.child = observed
        del self.child['spec']['endpoints']
        self.check_blocked('AmbiguousEndpoint')

    def test_scope_and_extra_selector_constraints_are_not_silently_kept(self):
        for scope in ({'any': True}, {'matchNames': ['other']}, {'futureOption': False}):
            with self.subTest(scope=scope):
                self.child['spec']['namespaceSelector'] = scope
                self.check_blocked('UnsupportedNamespaceScope')
        self.child['spec'].pop('namespaceSelector')
        self.child['spec']['selector']['matchExpressions'] = [{'key': 'team', 'operator': 'Exists'}]
        self.check_blocked('UnsupportedSelectorExpressions')

    def test_default_equivalent_namespace_scope_is_preserved(self):
        for scope in (None, {}, {'any': False}, {'matchNames': []}, {'any': False, 'matchNames': []}):
            with self.subTest(scope=scope):
                self.child['spec']['namespaceSelector'] = scope
                result = preview_repair(self.binding, self.child, self.child)
                self.assertEqual(result['action'], 'previewed')
                self.assertEqual(result['previewMonitor']['spec']['namespaceSelector'], scope)

    def test_invalid_types_and_desired_names(self):
        for port in ('1metrics', 'UPPERCASE', 'a' * 16, 'a--b', True):
            with self.subTest(port=port):
                self.binding['spec']['servicePort'] = port
                with self.assertRaisesRegex(ValueError, 'servicePort'):
                    self.plan()
        self.binding = load(EXAMPLES / 'binding.json')
        self.child['metadata']['resourceVersion'] = 5
        with self.assertRaisesRegex(ValueError, 'resourceVersion'):
            self.plan()

    def cli(self, monitor, *extra):
        return subprocess.run([sys.executable, str(ROOT / 'drift_repair.py'), str(EXAMPLES / 'binding.json'),
                               str(monitor), *map(str, extra)], capture_output=True, check=False, timeout=10)

    def test_cli_results_and_exit_codes(self):
        monitor = EXAMPLES / 'drifted.json'
        for extra, code, action in [([], 0, 'planned'), (['--before-write', monitor], 0, 'previewed'),
                                     (['--before-write', EXAMPLES / 'concurrent.json'], 1, 'conflict')]:
            with self.subTest(action=action):
                returned = self.cli(monitor, *extra)
                self.assertEqual(returned.returncode, code, returned.stderr)
                self.assertEqual(returned.stderr, b'')
                self.assertEqual(json.loads(returned.stdout)['action'], action)
                self.assertNotIn(b'\r\n', returned.stdout)

    def test_cli_null_bad_json_and_missing_file(self):
        with tempfile.TemporaryDirectory() as working:
            raw = Path(working) / 'input.json'
            raw.write_text('null', encoding='utf-8')
            blocked = self.cli(raw)
            self.assertEqual(blocked.returncode, 1)
            self.assertEqual(json.loads(blocked.stdout)['reason'], 'ChildMissing')
            for contents, error in [('{} trailing', b'Extra data'), ('{"x":1,"x":2}', b'duplicate JSON'),
                                    ('[NaN]', b'non-finite'), ('[1e9999]', b'non-finite')]:
                with self.subTest(contents=contents):
                    raw.write_text(contents, encoding='utf-8')
                    bad = self.cli(raw)
                    self.assertEqual(bad.returncode, 2)
                    self.assertEqual(bad.stdout, b'')
                    self.assertIn(error, bad.stderr)
            raw.unlink()
            self.assertEqual(self.cli(raw).returncode, 2)


if __name__ == '__main__':
    unittest.main()
