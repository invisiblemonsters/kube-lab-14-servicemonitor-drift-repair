# Kubernetes Lab 14: ServiceMonitor drift repair

[Lab 13](https://github.com/invisiblemonsters/kube-lab-13-status-conflict-retry) discarded a stale status patch and replanned from fresh observations. This lab takes the same concurrency rule to the child object and narrows the repair: fix the Service selector and the named Service port without resetting unrelated scrape options.

## Try it offline

Python 3.11+, standard library only. All inputs are saved JSON; no kubeconfig, Kubernetes, or Prometheus connection is used.

```sh
python drift_repair.py examples/binding.json examples/drifted.json
python drift_repair.py examples/binding.json examples/drifted.json --before-write examples/drifted.json
python drift_repair.py examples/binding.json examples/drifted.json --before-write examples/concurrent.json
```

The first command prints a plan. The second previews the repair: `matchLabels` becomes `app=demo-api` and `port` becomes `metrics`; the custom path, interval, labels, and annotations survive. The third reports a version conflict and emits no preview. Re-run against the new saved observation to get a fresh plan, rather than reusing the old edits.

## Repair contract

- Supply an `observability.example.com/v1alpha1` `ScrapeBinding` with explicit name, namespace, UID, `spec.serviceLabels`, and `spec.servicePort`. The Service port is a name on the Service, not a container port. The saved `monitoring.coreos.com/v1` `ServiceMonitor` needs the same name and namespace, its own UID and opaque string `resourceVersion`, and exactly one controlling owner reference matching the binding. JSON `null` means confirmed absence, which this lab does not repair. No create, adopt, or delete operations are offered.
- This lab owns the **entire `matchLabels` map** (extra match labels are removed) and **only the port of the sole endpoint**. It can add missing `matchLabels` or `port`, and it can add a missing selector object. It preserves all other fields. Unlike Labs 11–13, this is a partial-spec contract; don't run both policies against the same child.
- Terminating resources, multiple or zero endpoints, nonempty selector expressions, expanded namespace selection, and a non-null endpoint `targetPort` are blocked rather than silently changed. The supported namespace selection is omitted, null, or a default-equivalent object with only `any: false` and/or `matchNames: []`. This tool validates the fields it relies on; it is not a full CRD validator.
- The JSON Patch tests child UID and `resourceVersion` before its edits. `--before-write` supplies a separate saved child from the simulated write point. Deletion, replacement, or a changed version prevents any edit. For the same UID and version, contradictory snapshots are invalid. The preview retains input metadata, including the original version; it is **not** a new observation or an API receipt. The child tests cannot guard parent changes, and the report says nothing about scrape health. No patch is sent anywhere.

Exit `0`: `planned`, `previewed`, or `noop`; exit `1`: `blocked` or `conflict`; exit `2`: invalid snapshot or CLI arguments. A supplied `--before-write` is used only if the plan would write.

## Tests

```sh
python -m unittest discover -s tests -v
```

MIT licensed.
