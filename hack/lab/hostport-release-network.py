"""Disposable Pod/Service/DNS regression on the isolated portmap kind cluster."""
import json
from pathlib import Path
import subprocess
import sys

config, output = sys.argv[1:]
base = ['kubectl', '--kubeconfig', config]


def run(*args, data=None):
    return subprocess.check_output(base + list(args), input=data, text=True,
                                   stderr=subprocess.PIPE, timeout=120).strip()


nodes = json.loads(run('get', 'nodes', '-o', 'json'))['items']
assert len(nodes) == 2 and all(n['spec'].get('providerID', '').startswith(
    'kind://docker/portmap-release/') for n in nodes)
namespace = json.loads(run('create', '-f', '-', '-o', 'json', data=json.dumps({
    'apiVersion': 'v1', 'kind': 'Namespace',
    'metadata': {'generateName': 'portmap-regression-'}})))
name = namespace['metadata']['name']
result = {'namespace': name, 'pod_http': [], 'service_http': [], 'dns': []}
try:
    for i, node in enumerate(nodes):
        pod = {'apiVersion': 'v1', 'kind': 'Pod',
               'metadata': {'name': 'http-' + str(i), 'labels': {'app': 'portmap-regression'}},
               'spec': {'nodeName': node['metadata']['name'], 'terminationGracePeriodSeconds': 1,
                        'automountServiceAccountToken': False, 'containers': [{
                            'name': 'http', 'image': 'docker.io/library/busybox:1.36.1',
                            'command': ['sh', '-ec', f'mkdir -p /tmp/http; echo http-{i} >/tmp/http/index.html; exec httpd -f -p 8080 -h /tmp/http'],
                            'readinessProbe': {'httpGet': {'path': '/', 'port': 8080}, 'periodSeconds': 1}}]}}
        run('-n', name, 'create', '-f', '-', data=json.dumps(pod))
    run('-n', name, 'create', '-f', '-', data=json.dumps({
        'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': 'http'},
        'spec': {'selector': {'app': 'portmap-regression'},
                 'ports': [{'port': 8080, 'targetPort': 8080}]}}))
    run('-n', name, 'wait', '--for=condition=Ready', 'pods', '--all', '--timeout=100s')
    pods = {p['metadata']['name']: p for p in json.loads(run('-n', name, 'get', 'pods', '-o', 'json'))['items']}
    for i in (0, 1):
        source, target = 'http-' + str(i), 'http-' + str(1-i)
        ip = pods[target]['status']['podIP']
        reply = run('-n', name, 'exec', source, '--', 'wget', '-T', '5', '-qO-', f'http://{ip}:8080/')
        assert reply == target, reply
        result['pod_http'].append({'from': source, 'to': target, 'passed': True})
        service = run('-n', name, 'exec', source, '--', 'wget', '-T', '5', '-qO-',
                      f'http://http.{name}.svc.cluster.local:8080/')
        assert service in ('http-0', 'http-1'), service
        result['service_http'].append({'from': source, 'passed': True})
        dns = run('-n', name, 'exec', source, '--', 'nslookup', 'kubernetes.default.svc.cluster.local')
        assert '10.242.0.1' in dns, dns
        result['dns'].append({'from': source, 'passed': True})
    result['passed'] = True
finally:
    current = json.loads(run('get', 'namespace', name, '-o', 'json'))
    assert current['metadata']['uid'] == namespace['metadata']['uid']
    run('delete', 'namespace', name, '--wait=true', '--timeout=90s')
    Path(output).write_text(json.dumps(result, indent=2) + '\n')
print(json.dumps(result))
