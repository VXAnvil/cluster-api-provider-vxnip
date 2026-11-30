#!/usr/bin/env python3
"""Install immutable worker packages in one empty, disposable hosted Ubuntu VM."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import zipfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--arch', required=True, choices=('amd64', 'arm64'))
    args = parser.parse_args()
    if (os.geteuid() != 0 or os.environ.get('GITHUB_ACTIONS') != 'true'
            or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted'
            or os.environ.get('GITHUB_REPOSITORY') != 'VXAnvil/cluster-api-provider-vxnip'):
        raise SystemExit('Only a fresh disposable GitHub-hosted runner is permitted')
    assert {'aarch64': 'arm64', 'x86_64': 'amd64'}[platform.machine()] == args.arch
    subprocess.run(['systemd-detect-virt', '--vm', '--quiet'], check=True)
    assert not Path('/sys/class/net/tailscale0').exists()
    assert not any(Path(p).exists() for p in ('/etc/kubernetes/kubelet.conf', '/var/lib/vxnip-kubeadm/current.json'))
    root = args.root.resolve()
    root.mkdir(mode=0o700)
    reports = root / 'reports'
    reports.mkdir()
    spec = importlib.util.spec_from_file_location('release_test', Path(__file__).with_name('verify-hostport-release.py'))
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    summary = {'arch': args.arch, 'runtime_tag': 'runtime-v0.3.0-rc.2', 'passed': False,
               'production_clusters_contacted': False, 'full_nvke_provision': False,
               'run_id': os.environ['GITHUB_RUN_ID'], 'phase': 'released-inputs'}
    try:
        archive = root / 'skill.zip'
        helper.download(f'https://github.com/VXAnvil/cluster-api-provider-vxnip/releases/download/{helper.SKILL_TAG}/vxnip-cluster.zip', archive)
        assert helper.sha(archive) == helper.SKILL_SHA
        with zipfile.ZipFile(archive) as z:
            for entry in z.infolist():
                path = Path(entry.filename)
                assert not path.is_absolute() and '..' not in path.parts and path.parts[0] == 'vxnip-cluster'
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(z.read(entry))
        sys.path.insert(0, str(root / 'vxnip-cluster/scripts'))
        import artifacts
        catalog = artifacts.catalog(root / 'vxnip-cluster/references/runtime-artifacts.json',
                                    {'provider': helper.PROVIDER, 'nvke': helper.NVKE})
        settings = {'root': str(root), 'node': {'facts': {'arch': args.arch}},
                    'plan': {'release': catalog['sources'],
                             'manager_asset': catalog['assets']['manager-' + args.arch],
                             'artifacts': {args.arch: {'asset': catalog['assets']['node-' + args.arch]}}}}
        for role in ('manager', 'node'):
            artifacts.install(settings, role)
        bundle = root / 'work/management-bundle'
        node = root / 'work/artifacts'
        for directory in (bundle, node):
            subprocess.run(['sha256sum', '--quiet', '-c', 'SHA256SUMS'], cwd=directory, check=True)
        key = root / 'test-provider-key'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], check=True)
        summary['phase'] = 'unmodified-vm-worker-install'
        script = bundle / 'provider/scripts/prepare-nvke-vm-worker.sh'
        helper.run(['bash', script, node, 'runner', str(key) + '.pub'],
                   logfile=reports / 'prepare-worker.log', timeout=900)
        summary['kubeadm_version'] = helper.run(['kubeadm', 'version', '-o', 'short']).strip()
        assert summary['kubeadm_version'] == 'v1.36.3'
        expected = helper.sha(node / 'vxnip-portmap')
        assert helper.sha(Path('/opt/cni/bin/vxnip-portmap')) == expected
        assert helper.sha(Path('/usr/local/libexec/vxnip-ovn-portmap')) == helper.sha(bundle / 'provider/scripts/ovn-portmap.py')
        helper.run(['systemctl', 'is-active', '--quiet', 'vxnip-ovn-portmap.service'])
        helper.run(['systemctl', 'is-enabled', 'vxnip-ovn-portmap.service'])
        assert Path('/opt/cni/bin/loopback').is_file()
        assert not Path('/etc/cni/net.d/05-vxnip-ovn-portmap.conflist').exists()
        cri = json.loads(helper.run(['crictl', '--runtime-endpoint', 'unix:///run/containerd/containerd.sock', '--timeout', '5s', 'info'],
                                   logfile=reports / 'cri-output.log'))
        (reports / 'cri-info.json').write_text(json.dumps(cri, indent=2))
        assert any(c['type'] == 'RuntimeReady' and c['status'] is True for c in cri['status']['conditions'])
        summary.update(passed=True, phase='complete', portmap_sha256=expected,
                       watcher_active=True, cri_runtime_ready=True,
                       waits_for_ovn_without_publishing_early=True)
    except BaseException as error:
        summary['error'] = str(error)
        raise
    finally:
        helper.run(['journalctl', '-b', '--no-pager', '-u', 'vxnip-ovn-portmap.service', '-u', 'containerd'],
                   logfile=reports / 'runtime-services.log', timeout=30, check=False)
        (reports / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
        exported = root.parent / (root.name + '-reports')
        shutil.copytree(reports, exported)
        exported.chmod(0o755)
        for p in exported.rglob('*'):
            p.chmod(0o755 if p.is_dir() else 0o644)
        print(json.dumps(summary, indent=2), flush=True)


if __name__ == '__main__':
    main()
