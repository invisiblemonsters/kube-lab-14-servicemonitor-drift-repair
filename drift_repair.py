"""Plan and preview scoped ServiceMonitor drift repairs from saved JSON."""

import argparse
from copy import deepcopy
import json
import math
from pathlib import Path
import re
import sys

BINDING = ('observability.example.com/v1alpha1', 'ScrapeBinding')
MONITOR = ('monitoring.coreos.com/v1', 'ServiceMonitor')
DNS = re.compile(r'[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?')
LABEL = re.compile(r'[A-Za-z0-9](?:[-_.A-Za-z0-9]{0,61}[A-Za-z0-9])?')
PORT = re.compile(r'[a-z](?:[-a-z0-9]{0,13}[a-z0-9])?')
OWNER_KEYS = ('apiVersion', 'kind', 'name', 'uid')


def need(ok, message):
    if not ok:
        raise ValueError(message)


def nonempty(value):
    return isinstance(value, str) and bool(value) and value.strip() == value


def subdomain(value):
    return isinstance(value, str) and len(value) <= 253 and all(
        DNS.fullmatch(segment) for segment in value.split('.'))


def valid_label(key, value):
    if not isinstance(key, str) or not isinstance(value, str):
        return False
    prefix, sep, name = key.rpartition('/')
    return (not sep or subdomain(prefix)) and LABEL.fullmatch(name) is not None and (
        value == '' or LABEL.fullmatch(value) is not None)


def read_resource(obj, expected):
    api, kind = expected
    need(isinstance(obj, dict) and (obj.get('apiVersion'), obj.get('kind')) == expected,
         f'expected {api} {kind}')
    meta, spec = obj.get('metadata'), obj.get('spec')
    need(isinstance(meta, dict) and isinstance(spec, dict), f'{kind} needs metadata and spec objects')
    need(subdomain(meta.get('name')), f'{kind}.metadata.name must be a DNS subdomain')
    ns = meta.get('namespace')
    need(isinstance(ns, str) and DNS.fullmatch(ns), f'{kind}.metadata.namespace must be a DNS label')
    need(nonempty(meta.get('uid')), f'{kind}.metadata.uid must be a nonempty string')
    need(meta.get('deletionTimestamp') is None or nonempty(meta['deletionTimestamp']),
         f'{kind}.metadata.deletionTimestamp must be null or a nonempty string')
    if expected == MONITOR:
        need(nonempty(meta.get('resourceVersion')), 'ServiceMonitor needs an opaque string resourceVersion')
    return meta, spec


def same_location(meta, target):
    need((meta['namespace'], meta['name']) == (target['namespace'], target['name']),
         'snapshot does not identify the expected ServiceMonitor')


def owned_by(child, parent):
    refs = child.get('ownerReferences', [])
    need(isinstance(refs, list), 'ownerReferences must be an array')
    controllers = []
    for ref in refs:
        need(isinstance(ref, dict) and all(nonempty(ref.get(key)) for key in OWNER_KEYS)
             and type(ref.get('controller', False)) is bool, 'invalid owner reference')
        if ref.get('controller', False):
            controllers.append(tuple(ref[key] for key in OWNER_KEYS))
    return controllers == [(*BINDING, parent['name'], parent['uid'])]


def local_namespace(spec):
    scope = spec.get('namespaceSelector')
    if scope is None:
        return True
    need(isinstance(scope, dict), 'namespaceSelector must be an object or null')
    any_ns, names = scope.get('any', False), scope.get('matchNames', [])
    need(type(any_ns) is bool and isinstance(names, list) and all(isinstance(n, str) for n in names),
         'namespaceSelector.any must be boolean and matchNames must be an array of strings')
    return not any_ns and not names and scope.keys() <= {'any', 'matchNames'}


def edit(container, key, path, desired):
    return dict(op='replace' if key in container else 'add', path=path, value=deepcopy(desired))


def plan_repair(binding, monitor):
    """Return a plan. The input snapshots are never mutated."""
    parent, intent = read_resource(binding, BINDING)
    labels, port = intent.get('serviceLabels'), intent.get('servicePort')
    need(isinstance(labels, dict) and labels and all(valid_label(k, v) for k, v in labels.items()),
         'serviceLabels must contain at least one valid label')
    need(isinstance(port, str) and PORT.fullmatch(port) and '--' not in port,
         'servicePort must be a 1–15 character lowercase port name starting with a letter')
    target = dict(apiVersion=MONITOR[0], kind=MONITOR[1], namespace=parent['namespace'], name=parent['name'])

    def result(action, reason, patch=()):
        return dict(action=action, reason=reason, target=target, patch=list(patch))

    if parent.get('deletionTimestamp') is not None:
        return result('blocked', 'BindingTerminating')
    if monitor is None:
        return result('blocked', 'ChildMissing')
    child, spec = read_resource(monitor, MONITOR)
    same_location(child, target)
    if not owned_by(child, parent):
        return result('blocked', 'OwnershipConflict')
    if child.get('deletionTimestamp') is not None:
        return result('blocked', 'ChildTerminating')
    if not local_namespace(spec):
        return result('blocked', 'UnsupportedNamespaceScope')
    selector, endpoints = spec.get('selector', {}), spec.get('endpoints', [])
    need(isinstance(selector, dict), 'selector must be an object')
    need(isinstance(endpoints, list) and all(isinstance(e, dict) for e in endpoints),
         'endpoints must be an array of objects')
    expressions = selector.get('matchExpressions', [])
    need(isinstance(expressions, list), 'matchExpressions must be an array')
    if expressions:
        return result('blocked', 'UnsupportedSelectorExpressions')
    if len(endpoints) != 1:
        return result('blocked', 'AmbiguousEndpoint')
    endpoint = endpoints[0]
    if endpoint.get('targetPort') is not None:
        return result('blocked', 'UnsupportedTargetPort')
    current_labels, current_port = selector.get('matchLabels', {}), endpoint.get('port', '')
    need(isinstance(current_labels, dict) and all(valid_label(k, v) for k, v in current_labels.items()),
         'matchLabels must be an object containing valid labels')
    need(isinstance(current_port, str), 'endpoint port must be a string')

    edits = []
    if current_labels != labels:
        if 'selector' in spec:
            edits.append(edit(selector, 'matchLabels', '/spec/selector/matchLabels', labels))
        else:
            edits.append(edit(spec, 'selector', '/spec/selector', {'matchLabels': labels}))
    if current_port != port:
        edits.append(edit(endpoint, 'port', '/spec/endpoints/0/port', port))
    if not edits:
        return result('noop', 'ManagedFieldsInSync')
    guards = [dict(op='test', path=f'/metadata/{key}', value=child[key]) for key in ('uid', 'resourceVersion')]
    return result('planned', 'ManagedFieldDrift', [*guards, *edits])


def preview_repair(binding, observed, before_write):
    """Simulate this planner's own patch, not an arbitrary JSON Patch."""
    plan = plan_repair(binding, observed)
    if plan['action'] != 'planned':
        return plan
    if before_write is None:
        return dict(plan, action='conflict', reason='ChildDisappeared')
    meta, _ = read_resource(before_write, MONITOR)
    same_location(meta, plan['target'])
    for guard, reason in zip(plan['patch'][:2], ('ChildReplaced', 'VersionChanged'), strict=True):
        if meta[guard['path'].rsplit('/', 1)[-1]] != guard['value']:
            return dict(plan, action='conflict', reason=reason)
    # A saved version identifies one document. Don't interpret inconsistent inputs as success.
    need(json.dumps(observed, sort_keys=True) == json.dumps(before_write, sort_keys=True),
         'child snapshots disagree at the same UID and resourceVersion')
    preview = deepcopy(before_write)
    for operation in plan['patch'][2:]:
        *steps, key = operation['path'].split('/')[1:]
        container = preview
        for step in steps:
            container = container[int(step) if isinstance(container, list) else step]
        container[key] = deepcopy(operation['value'])
    return dict(plan, action='previewed', previewMonitor=preview)


def unique_members(pairs):
    obj = {}
    for key, value in pairs:
        need(key not in obj, f'duplicate JSON member: {key}')
        obj[key] = value
    return obj


def nonfinite(_):
    raise ValueError('non-finite JSON number')


def finite_float(token):
    value = float(token)
    if not math.isfinite(value):
        nonfinite(token)
    return value


def load(path):
    return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_members,
                      parse_constant=nonfinite, parse_float=finite_float)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binding', type=Path)
    parser.add_argument('monitor', type=Path, help='saved child or JSON null if confirmed absent')
    parser.add_argument('--before-write', type=Path, help='separate simulated write-point child or JSON null')
    args = parser.parse_args(argv)
    try:
        binding, monitor = load(args.binding), load(args.monitor)
        report = plan_repair(binding, monitor)
        if args.before_write is not None and report['action'] == 'planned':
            report = preview_repair(binding, monitor, load(args.before_write))
        output = json.dumps(report, indent=2, sort_keys=True, allow_nan=False)
    except (OSError, ValueError, RecursionError) as error:
        print(f'invalid snapshot: {error}', file=sys.stderr)
        return 2
    sys.stdout.buffer.write((output + '\n').encode('utf-8'))
    return int(report['action'] in ('blocked', 'conflict'))


if __name__ == '__main__':
    raise SystemExit(main())
