#!/usr/bin/env python3
"""Exercise immutable released images/CNI in a disposable GitHub-hosted runner.

This is release-image/CNI component acceptance, not the complete NVKE skill
manager/worker allocation path. Never target an existing cluster or a Spark.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

CLUSTER = 'portmap-release'
SKILL_TAG = 'skill-v0.3.0-rc.5'
SKILL_SHA = 'b98a0c8c7b23e563aa7216842773ea89dcef31a06a87296ce3f032db638830b9'
PROVIDER = '1572417448776e3d22a25f4c4a98559a81aaabe2'
NVKE = '2f31480b360cbd7fc9d9db7a6ba274a8d0fd5049'
REPORTS = None


def sha(path):
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def download(url, output):
    assert url.startswith('https://')
    with urllib.request.urlopen(url, timeout=90) as source, output.open('xb') as target:
        assert source.url.startswith('https://')
        shutil.copyfileobj(source, target)


def run(args, data=None, logfile=None, timeout=600, check=True):
    print('Running:', ' '.join(map(str, args[:5])), flush=True)
    try:
        result = subprocess.run(list(map(str, args)), input=data, capture_output=True,
                                text=True, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        if logfile:
            def decoded(value):
                return value.decode(errors='replace') if isinstance(value, bytes) else value or ''
            Path(logfile).write_text(decoded(error.stdout) + decoded(error.stderr))
        raise
    if result.returncode and logfile is None and REPORTS is not None:
        logfile = REPORTS / ('failed-command-' + str(time.time_ns()) + '.log')
    if logfile:
        Path(logfile).write_text(result.stdout + result.stderr)
    if check and result.returncode:
        raise RuntimeError(f'Command {args[0]} exited {result.returncode}; see private test report {logfile}')
    return result.stdout


def wait_ready(args, logfile, seconds=90):
    """Observe the shipped watcher; never force or replace its generated config."""
    deadline = time.monotonic() + seconds
    print('Waiting for:', ' '.join(map(str, args)), flush=True)
    while True:
        result = subprocess.run(list(map(str, args)), capture_output=True, text=True, timeout=20)
        Path(logfile).write_text(result.stdout + result.stderr)
        if result.returncode == 0:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError('Shipped CNI watcher did not become ready; see ' + str(logfile))
        time.sleep(2)


def main():
    global REPORTS
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--arch', required=True, choices=('amd64', 'arm64'))
    args = parser.parse_args()
    if (os.geteuid() != 0 or os.environ.get('GITHUB_ACTIONS') != 'true'
            or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted'
            or os.environ.get('GITHUB_REPOSITORY') != 'VXAnvil/cluster-api-provider-vxnip'):
        raise SystemExit('Only a fresh disposable GitHub-hosted runner is permitted')
    assert {'aarch64': 'arm64', 'x86_64': 'amd64'}[platform.machine()] == args.arch
    assert not run(['docker', 'ps', '-aq']).strip(), 'Existing containers are prohibited'
    assert not Path('/sys/class/net/tailscale0').exists()
    root = args.root.resolve()
    root.mkdir(mode=0o700)
    reports = root / 'reports'
    reports.mkdir()
    REPORTS = reports
    summary = {'arch': args.arch, 'runtime_tag': 'runtime-v0.3.0-rc.2',
               'skill_tag': SKILL_TAG, 'run_id': os.environ['GITHUB_RUN_ID'],
               'full_nvke_provision': False, 'production_clusters_contacted': False,
               'phase': 'released-skill', 'passed': False}
    kind = None
    k = None
    created = False
    nodes = []
    try:
        archive = root / 'skill.zip'
        download(f'https://github.com/VXAnvil/cluster-api-provider-vxnip/releases/download/{SKILL_TAG}/vxnip-cluster.zip', archive)
        assert sha(archive) == SKILL_SHA
        with zipfile.ZipFile(archive) as z:
            names = set()
            for entry in z.infolist():
                p = Path(entry.filename)
                assert not p.is_absolute() and '..' not in p.parts and p.parts[0] == 'vxnip-cluster'
                assert not entry.is_dir() and entry.filename not in names
                assert not stat.S_ISLNK(entry.external_attr >> 16)
                names.add(entry.filename)
                target = root / p
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(z.read(entry))
                target.chmod(0o755 if entry.external_attr >> 16 & 0o111 else 0o644)
        skill = root / 'vxnip-cluster/scripts'
        sys.path.insert(0, str(skill))
        import artifacts
        import images
        import hostport_check
        catalog = artifacts.catalog(root / 'vxnip-cluster/references/runtime-artifacts.json',
                                    {'provider': PROVIDER, 'nvke': NVKE})
        summary['sources'] = catalog['sources']
        summary['skill_sha256'] = SKILL_SHA
        settings = {'root': str(root), 'node': {'facts': {'arch': args.arch}},
                    'plan': {'release': catalog['sources'],
                             'manager_asset': catalog['assets']['manager-' + args.arch],
                             'artifacts': {args.arch: {'asset': catalog['assets']['node-' + args.arch]}}}}
        summary['phase'] = 'download-and-load-released-assets'
        for role in ('manager', 'node'):
            artifacts.install(settings, role)
        bundle = root / 'work/management-bundle'
        node_assets = root / 'work/artifacts'
        subprocess.run(['sha256sum', '--quiet', '-c', 'SHA256SUMS'], cwd=node_assets, check=True)
        images.prepare(bundle, root / 'work/management-runtime', args.arch)
        runtime = root / 'work/management-runtime'
        os.environ['PATH'] = str(runtime / 'bin') + ':' + os.environ['PATH']
        kind = str(runtime / 'bin/kind')
        helm = str(runtime / 'bin/helm')
        cp_image = (runtime / 'control-plane-image').read_text().strip()
        summary['control_plane_image'] = json.loads(run(['docker', 'image', 'inspect', cp_image]))[0]['Id']
        run(['docker', 'run', '--rm', '--network', 'none', '--entrypoint',
             '/opt/cni/bin/vxnip-portmap', cp_image, '--version'], logfile=reports / 'portmap-version.log')
        summary['portmap_version'] = (reports / 'portmap-version.log').read_text().strip()
        assert 'CNI portmap plugin v1.9.0\n' in summary['portmap_version']
        # Also check the exact shipped binary, watcher and service bytes.
        identity = json.loads(run(['docker', 'run', '--rm', '--network', 'none', '--entrypoint',
                                  '/usr/bin/python3', cp_image, '-c',
            'import hashlib,json;from pathlib import Path;'
            'print(json.dumps({p:hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in '
            '["/opt/cni/bin/vxnip-portmap","/usr/local/libexec/vxnip-ovn-portmap",'
            '"/etc/systemd/system/vxnip-ovn-portmap.service"]}));'
            'assert Path("/etc/systemd/system/multi-user.target.wants/vxnip-ovn-portmap.service").is_symlink()']))
        assert identity['/opt/cni/bin/vxnip-portmap'] == sha(node_assets / 'vxnip-portmap')
        assert identity['/usr/local/libexec/vxnip-ovn-portmap'] == sha(runtime / 'provider/scripts/ovn-portmap.py')
        assert identity['/etc/systemd/system/vxnip-ovn-portmap.service'] == sha(runtime / 'provider/config/vxnip-ovn-portmap.service')
        summary['shipped_files_sha256'] = identity
        assets = root / 'ovn-assets'
        assets.mkdir()
        for package in ('charts', 'images'):
            run(['dpkg-deb', '-x', node_assets / f'nvke-cni-ovn-{package}-2.4.2_2.4.2_{args.arch}.deb', assets])
        ovn_image = 'localhost/nvke/ovnkube:8af51273d52d'
        run(['docker', 'load', '-i', assets / f'usr/lib/nvke/cni-ovn/2.4.2/ovn-images_2.4.2_linux_{args.arch}.tgz'],
            logfile=reports / 'ovn-image-load.log')
        summary['phase'] = 'boot-shipped-control-plane-image'
        config = root / 'kind.yaml'
        config.write_text('kind: Cluster\napiVersion: kind.x-k8s.io/v1alpha4\nnetworking:\n'
                          '  disableDefaultCNI: true\n  kubeProxyMode: none\n'
                          '  podSubnet: "10.241.0.0/16"\n  serviceSubnet: "10.242.0.0/16"\n'
                          'kubeadmConfigPatches:\n- |\n  kind: ClusterConfiguration\n'
                          '  kubernetesVersion: v1.36.3\n'
                          'nodes:\n- role: control-plane\n- role: worker\n')
        created = True
        run([kind, 'create', 'cluster', '--name', CLUSTER, '--image', cp_image, '--config', config,
             '--kubeconfig', root / 'kubeconfig', '--wait', '0s', '--retain'],
            logfile=reports / 'kind-create.log', timeout=600)
        k = [str(runtime / 'bin/kubectl'), '--kubeconfig', str(root / 'kubeconfig'), '--request-timeout=20s']
        os.environ['KUBECONFIG'] = str(root / 'kubeconfig')
        version = json.loads(run(k + ['version', '-o', 'json']))
        summary['kubernetes_server_version'] = version['serverVersion']['gitVersion']
        assert version['serverVersion']['gitVersion'] == 'v1.36.3', 'Test server must match Kubernetes v1.36.3'
        nodes = [CLUSTER + '-control-plane', CLUSTER + '-worker']
        run([kind, 'load', 'docker-image', ovn_image, '--name', CLUSTER], logfile=reports / 'kind-load.log')
        host_ovs = all(run(['docker', 'exec', n, 'sh', '-c',
                           'test -f /lib/systemd/system/openvswitch-switch.service && echo yes || true']).strip() == 'yes'
                       for n in nodes)
        chart = assets / 'etc/dgx/ovn-kubernetes'
        if host_ovs:
            for n in nodes:
                run(['docker', 'exec', n, 'systemctl', 'enable', '--now', 'openvswitch-switch.service'])
        else:
            # The optional ovs-node test topology needs a volume missing from the
            # upstream chart. Keep immutable downloaded bundles intact.
            path = chart / 'charts/ovs-node/templates/daemonset.yaml'
            text = path.read_text()
            assert text.count('      volumes:\n') == 1
            path.write_text(text.replace('      volumes:\n', '      volumes:\n'
                '        - name: host-var-run-dbus\n          hostPath:\n'
                '            path: /var/run/dbus\n            type: DirectoryOrCreate\n'))
        summary['ovs_topology'] = 'shipped-host-ovs' if host_ovs else 'optional-ovs-node-test-chart-with-dbus-volume'
        api_ip = json.loads(run(['docker', 'inspect', nodes[0]]))[0]['NetworkSettings']['Networks']['kind']['IPAddress']
        ca = run(k + ['config', 'view', '--raw', '-o', 'jsonpath={.clusters[0].cluster.certificate-authority-data}'])
        summary['phase'] = 'install-released-ovn-chart'
        run([helm, 'upgrade', '--install', 'ovn-kubernetes', chart, '--namespace', 'ovn-kubernetes', '--create-namespace',
             '-f', chart / 'values-nke.yaml', '--set', 'tags.ovs-node=' + str(not host_ovs).lower(),
             '--set', 'global.image.repository=localhost/nvke/ovnkube', '--set', 'global.image.tag=8af51273d52d',
             '--set', 'global.enablePodHostPort=false', '--set', 'global.dummyGatewayBridge=true',
             '--set-string', 'global.gatewayOptions=--gateway-mode=local --gateway-interface=br-ex --allow-no-uplink',
             '--set-string', f'k8sAPIServer=https://{api_ip}:6443', '--set-string', 'k8sCACertData=' + ca,
             '--set', 'podNetwork=10.241.0.0/16/24', '--set', 'serviceNetwork=10.242.0.0/16',
             '--set', 'global.corednsClusterIP=10.242.0.10', '--set', 'mtu=1180'],
            logfile=reports / 'helm-install.log')
        run(k + ['wait', '--for=condition=Ready', 'nodes', '--all', '--timeout=240s'],
            logfile=reports / 'nodes-ready.log')
        node_json = json.loads(run(k + ['get', 'nodes', '-o', 'json']))
        assert len(node_json['items']) == 2
        assert all(n['spec']['providerID'].startswith(f'kind://docker/{CLUSTER}/') for n in node_json['items'])
        assert all(json.loads(n['metadata']['annotations']['k8s.ovn.org/l3-gateway-config'])['default']['mode'] == 'local'
                   for n in node_json['items']), 'Every node must retain effective local gateway mode'
        summary['effective_gateway_mode'] = 'local'
        (reports / 'nodes-before.json').write_text(json.dumps(node_json, indent=2))
        saved = {}
        summary['phase'] = 'wait-shipped-cni-watcher'
        for n in nodes:
            wait_ready(['docker', 'exec', n, '/usr/local/libexec/vxnip-ovn-portmap', 'check'],
                       reports / (n + '-cni-ready.log'))
            run(['docker', 'exec', n, 'systemctl', 'is-active', '--quiet', 'vxnip-ovn-portmap.service'])
            for arguments in (['add', 'table', 'inet', 'vxnip_release_sentinel'],
                              ['add', 'chain', 'inet', 'vxnip_release_sentinel', 'untouched'],
                              ['add', 'rule', 'inet', 'vxnip_release_sentinel', 'untouched', 'counter', 'return']):
                run(['docker', 'exec', n, 'nft', *arguments])
            saved[n] = run(['docker', 'exec', n, 'nft', '-j', 'list', 'table', 'inet', 'vxnip_release_sentinel'])
        summary['phase'] = 'official-conformance'
        e2e_archive = root / 'kubernetes-test.tar.gz'
        url = f'https://dl.k8s.io/release/v1.36.3/kubernetes-test-linux-{args.arch}.tar.gz'
        checksum = root / 'kubernetes-test.sha256'
        download(url + '.sha256', checksum)
        download(url, e2e_archive)
        assert sha(e2e_archive) == checksum.read_text().split()[0]
        summary['e2e_archive_sha256'] = sha(e2e_archive)
        with tarfile.open(e2e_archive) as tar:
            entry = tar.getmember('kubernetes/test/bin/e2e.test')
            assert entry.isfile()
            with tar.extractfile(entry) as source, (root / 'e2e.test').open('xb') as out:
                shutil.copyfileobj(source, out)
        (root / 'e2e.test').chmod(0o755)
        def conformance(label):
            output = reports / label
            output.mkdir()
            placement = json.loads(run(k + ['get', 'nodes', '-o', 'json']))
            eligible = [n for n in placement['items'] if not n['spec'].get('unschedulable')
                        and not any(t['effect'] in ('NoSchedule', 'NoExecute') for t in n['spec'].get('taints', []))]
            expected = nodes[0] if label == 'control-plane' else nodes[1]
            assert [n['metadata']['name'] for n in eligible] == [expected], 'Test placement must be unambiguous'
            (output / 'node-selection.json').write_text(json.dumps({'target': expected, 'nodes': placement['items']}, indent=2))
            run([root / 'e2e.test', '--kubeconfig=' + str(root / 'kubeconfig'), '--provider=local',
                 '--ginkgo.focus=\\[sig-network\\] HostPort.*validates that there is no conflict',
                 # BeforeSuite must ignore our deliberate exclusion taint. The
                 # unchanged spec still filters this node out as unschedulable.
                 '--non-blocking-taints=node-role.kubernetes.io/control-plane,vxnip-release-test',
                 '--ginkgo.fail-on-empty', '--ginkgo.no-color', '--report-dir=' + str(output)],
                logfile=output / 'run.log', timeout=600)
            cases = [case for p in output.glob('junit*.xml') for case in ET.parse(p).iter('testcase')
                     if 'HostPort' in case.get('name', '') and case.find('skipped') is None]
            assert len(cases) == 1 and cases[0].find('failure') is None and cases[0].find('error') is None
            summary.setdefault('official_cases', {})[label] = '1 passed, 0 failed'
        conformance('worker')
        run(k + ['taint', 'node', nodes[0], 'node-role.kubernetes.io/control-plane-'])
        run(k + ['taint', 'node', nodes[1], 'vxnip-release-test=hold:NoSchedule'])
        conformance('control-plane')
        run(k + ['taint', 'node', nodes[1], 'vxnip-release-test-'])
        run(k + ['taint', 'node', nodes[0], 'node-role.kubernetes.io/control-plane=:NoSchedule'])
        ovn_pods = json.loads(run(k + ['-n', 'ovn-kubernetes', 'get', 'pods', '-l', 'app=ovnkube-node', '-o', 'json']))['items']
        old = next(p for p in ovn_pods if p['spec']['nodeName'] == nodes[1])
        run(k + ['-n', 'ovn-kubernetes', 'delete', 'pod', old['metadata']['name'], '--wait=true', '--timeout=60s'])
        run(k + ['-n', 'ovn-kubernetes', 'rollout', 'status', 'daemonset/ovnkube-node', '--timeout=180s'])
        wait_ready(['docker', 'exec', nodes[1], '/usr/local/libexec/vxnip-ovn-portmap', 'check'],
                   reports / 'worker-cni-after-ovn-restart.log')
        conformance('after-ovn-restart')
        summary['phase'] = 'skill-and-network-regression'
        acceptance = root / 'acceptance'
        (acceptance / 'tenant').mkdir(parents=True)
        (acceptance / 'runtime').mkdir()
        shutil.copyfile(root / 'kubeconfig', acceptance / 'tenant/workload.kubeconfig')
        shutil.copyfile(skill / 'hostport_probe.py', acceptance / 'runtime/hostport_probe.py')
        bindings = [{'node': n['metadata']['name'], 'node_uid': n['metadata']['uid'],
                     'provider_id': n['spec']['providerID']} for n in node_json['items']]
        result = hostport_check.verify({'root': str(acceptance), 'plan': {'mode': 'create'}}, bindings)
        assert result['passed'] and result['namespace_removed'] and len(result['results']) == 2
        (reports / 'skill-hostport.json').write_text(json.dumps(result, indent=2))
        run(['python3', Path(__file__).with_name('hostport-release-network.py'), root / 'kubeconfig', reports / 'network.json'],
            logfile=reports / 'network.log')
        summary['network'] = json.loads((reports / 'network.json').read_text())
        summary['cleanup'] = {}
        for n in nodes:
            run(['docker', 'exec', n, '/usr/local/libexec/vxnip-ovn-portmap', 'check'])
            current = run(['docker', 'exec', n, 'nft', '-j', 'list', 'table', 'inet', 'vxnip_release_sentinel'])
            # nft's metadata contains no counters outside this untouched chain.
            a = [x for x in json.loads(saved[n])['nftables'] if 'metainfo' not in x]
            b = [x for x in json.loads(current)['nftables'] if 'metainfo' not in x]
            assert a == b
            table = run(['docker', 'exec', n, 'nft', '-j', 'list', 'table', 'ip', 'cni_hostport'])
            assert '"dnat"' not in table
            summary['cleanup'][n] = {'dnat_rules_remaining': 0, 'unrelated_rules_preserved': True}
        namespaces = json.loads(run(k + ['get', 'namespaces', '-o', 'json']))['items']
        assert not any(n['metadata']['name'].startswith(('vxnip-hostport-check-', 'portmap-regression-', 'hostport-')) for n in namespaces)
        summary.update(passed=True, phase='complete')
    except BaseException as error:
        summary['error'] = str(error)
        raise
    finally:
        if k:
            for name, arguments in (('pods.json', ['get', 'pods', '-A', '-o', 'json']),
                                    ('events.txt', ['get', 'events', '-A']),
                                    ('nodes-after.json', ['get', 'nodes', '-o', 'json'])):
                run(k + arguments, logfile=reports / name, timeout=30, check=False)
        for n in nodes or [CLUSTER + '-control-plane', CLUSTER + '-worker']:
            run(['docker', 'logs', n], logfile=reports / (n + '-boot.log'), timeout=30, check=False)
            run(['docker', 'exec', n, 'journalctl', '-b', '--no-pager', '-u', 'vxnip-ovn-portmap.service', '-u', 'kubelet'],
                logfile=reports / (n + '-services.log'), timeout=30, check=False)
        if created and kind:
            run([kind, 'delete', 'cluster', '--name', CLUSTER], logfile=reports / 'cluster-delete.log', timeout=180, check=False)
        summary['test_containers_remaining'] = run(['docker', 'ps', '-a', '--filter', 'label=io.x-k8s.kind.cluster=' + CLUSTER, '-q']).split()
        if summary['test_containers_remaining']:
            summary['passed'] = False
            summary['cleanup_error'] = 'Test containers remained after cleanup'
        (reports / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
        # Only reports leave the private root; kubeconfigs and runtime state stay
        # inaccessible to artifact collection. The upload action runs as runner.
        exported = root.parent / (root.name + '-reports')
        shutil.copytree(reports, exported)
        exported.chmod(0o755)
        for p in exported.rglob('*'):
            p.chmod(0o755 if p.is_dir() else 0o644)
        print(json.dumps(summary, indent=2), flush=True)
        assert not summary['test_containers_remaining'], 'Cleanup failed'


if __name__ == '__main__':
    main()
