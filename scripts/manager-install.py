#!/usr/bin/python3
"""Local manager + Docker CP installer and invitation-bound worker reconciler."""
import argparse
import datetime
import fcntl
import hashlib
import importlib.util
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
BASE = Path('/var/lib/vxnip-manager')
OWNER = 'vxnip.nvke.dev/manager-installation'


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec); spec.loader.exec_module(result)
    return result


node = module('node_install', ROOT / 'scripts/node-install.py')
assets = module('runtime_assets', ROOT / 'skills/vxnip-cluster/scripts/artifacts.py')
images = module('runtime_images', ROOT / 'skills/vxnip-cluster/scripts/images.py')


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def command(args, data=None, env=None, timeout=180, check=True, cwd=None):
    result = subprocess.run(args, input=data, text=True, capture_output=True, env=env,
                            timeout=timeout, check=False, cwd=cwd)
    if check and result.returncode:
        # Callers save private diagnostics, never print kubeconfigs or payloads.
        raise RuntimeError('Command failed: ' + Path(args[0]).name + ' (exit ' + str(result.returncode) + ')')
    return result


def collection(raw, key):
    value = json.loads(raw)
    return value if isinstance(value, list) else value[key]


def choose_networks(routes):
    existing = [ipaddress.IPv4Network(r['dst']) for r in routes if r.get('dst') not in (None, 'default') and ':' not in r['dst']]
    chosen = []
    for candidates in ([f'172.30.{n}.0/24' for n in range(96, 200)],
                       [f'10.{n}.0.0/16' for n in range(220, 200, -1)],
                       [f'10.{n}.0.0/16' for n in range(222, 239)]):
        selected = next((ipaddress.IPv4Network(c) for c in candidates
                         if not any(ipaddress.IPv4Network(c).overlaps(n) for n in [*existing, *chosen])), None)
        if selected is None:
            raise ValueError('No unused private network; supply a dedicated LAN environment')
        chosen.append(selected)
    return {'docker': str(chosen[0]), 'pod': str(chosen[1]), 'service': str(chosen[2]),
            'cp': str(chosen[0].network_address + 20)}


def container_snapshot(names):
    if not names:
        return {}
    values = json.loads(command(['docker', 'inspect', *names]).stdout)
    return {v['Name'].lstrip('/'): {'id': v['Id'], 'image': v['Image'],
            'config': hashlib.sha256(json.dumps(v['Config'], sort_keys=True).encode()).hexdigest(),
            'started': v['State']['StartedAt'], 'running': v['State']['Running']} for v in values}


def fresh_host(address, compact=False):
    if os.geteuid() != 0:
        raise ValueError('请使用 sudo bash 运行管理端安装命令。')
    release = dict(line.split('=', 1) for line in Path('/etc/os-release').read_text().splitlines() if '=' in line)
    if release.get('ID', '').strip('"') != 'ubuntu' or release.get('VERSION_ID', '').strip('"') != '24.04':
        raise ValueError('新管理端当前支持 Ubuntu 24.04。')
    node.preflight()
    memory = int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemTotal:'))) * 1024
    required_memory = (7.4 if compact else 15) * 1024**3
    required_disk = (14 if compact else 40) * 1024**3
    if memory < required_memory or shutil.disk_usage(BASE).free < required_disk:
        raise ValueError('轻量档位需要 8 GiB 内存、14 GiB 可用磁盘。' if compact else '标准档位需要 16 GiB 内存、40 GiB 可用磁盘。')
    if not Path('/boot/config-' + os.uname().release).is_file():
        raise ValueError('请先安装当前 Ubuntu 内核对应的 config 文件。')
    assigned = json.loads(command(['ip', '-j', '-4', 'address', 'show']).stdout)
    if not any(a.get('local') == address for i in assigned for a in i.get('addr_info', [])):
        raise ValueError('管理地址未分配给本机网卡。')
    if not ipaddress.IPv4Address(address).is_private or ipaddress.IPv4Address(address).is_loopback:
        raise ValueError('请使用本机局域网 IPv4 地址。')


class Manager:
    def __init__(self, state):
        self.path = state
        self.file = state / 'state.json'
        self.state = json.loads(self.file.read_text())
        self.site = Path(self.state['siteState'])
        self.bundle = state / 'work/management-runtime'
        if self.state.get('existing'):
            self.bundle = Path((self.site / 'bundle').read_text().strip())
        self.env = dict(os.environ, PATH=str(self.bundle / 'bin') + ':/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                        KUBECONFIG=str(self.site / 'management.kubeconfig'),
                        XDG_CONFIG_HOME=str(self.site / 'nvkectl-config'), XDG_CACHE_HOME=str(self.site / 'nvkectl-cache'))

    def save(self):
        node.save(self.file, self.state)

    def check_recipe(self):
        source = ROOT.name if re.fullmatch(r'[a-f0-9]{64}', ROOT.name) else hashlib.sha256(
            (ROOT / 'scripts/manager-install.py').read_bytes() + (ROOT / 'config/manager-install-runtime.json').read_bytes()).hexdigest()
        previous = self.state.get('recipeHash')
        if previous and previous != source:
            if any(value == 'started' for value in self.state['steps'].values()):
                raise ValueError('上次安装尚未确认完成，请先使用原版本入口继续；原状态已保留。')
            if self.state['steps'].get('cluster') == 'complete':
                # A subsequent installer updates its provider and bundle only.
                # It never recreates the management cluster, CP or allocations.
                self.state['providerUpgrade'] = True
                self.state['steps'].pop('controller', None)
                self.state['steps'].pop('management', None)
        self.state['recipeHash'] = source; self.save()

    def k(self, *args, data=None):
        return command([str(self.bundle / 'bin/kubectl'), '--kubeconfig', str(self.site / 'management.kubeconfig'),
                        '--request-timeout=20s', *args], data=data).stdout

    def w(self, *args, data=None):
        return command([str(self.bundle / 'bin/kubectl'), '--kubeconfig', str(self.path / 'workload.kubeconfig'),
                        '--request-timeout=20s', *args], data=data).stdout

    def nvke(self, *args):
        result = command([str(self.bundle / 'bin/nvkectl'), '--site', self.state['name'], *args], env=self.env, check=False)
        if result.returncode:
            with (self.path / 'install.log').open('a') as output:
                output.write(result.stdout + result.stderr)
            raise RuntimeError('NVKE 操作未完成，私有诊断日志：' + str(self.path / 'install.log'))
        return result.stdout

    def wait(self, label, check, seconds=600):
        print(label + '…', flush=True)
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                value = check()
                if value:
                    return value
            except (RuntimeError, ValueError, KeyError):
                pass
            time.sleep(4)
        raise RuntimeError(label + '超时；现场和日志已保留，请用 sudo vxnip-manager status 检查。')

    def logged(self, args, env=None, timeout=1200):
        with (self.path / 'install.log').open('a') as output:
            result = subprocess.run(args, env=env or self.env, stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=subprocess.STDOUT, timeout=timeout)
        if result.returncode:
            raise RuntimeError('当前步骤未完成，诊断日志：' + str(self.path / 'install.log'))

    def phase(self, name, label, action, completed=None, replay_safe=False):
        phase = self.state['steps'].get(name)
        if phase == 'complete':
            print('已完成：' + label, flush=True); return
        if phase == 'started' and not replay_safe:
            if completed and completed():
                self.state['steps'][name] = 'complete'; self.save(); return
            raise RuntimeError('上次“' + label + '”中断；请保留安装状态检查日志，未自动重复系统变更。')
        print(label + '…', flush=True)
        self.state['steps'][name] = 'started'; self.save()
        action()
        self.state['steps'][name] = 'complete'; self.save()

    def runtime(self):
        manifest = json.loads((ROOT / 'skills/vxnip-cluster/references/runtime-artifacts.json').read_text())
        asset = manifest['assets']['manager-' + self.state['arch']]
        assets.validate_asset(asset, 'manager', self.state['arch'])
        work = self.path / 'work'; work.mkdir(mode=0o700, exist_ok=True)
        destination = work / 'management-bundle'
        receipt = work / 'runtime-receipt.json'
        if destination.exists():
            if not receipt.exists() or json.loads(receipt.read_text()) != asset:
                raise ValueError('管理运行时缺少匹配回执，请保留现场。')
            archive = work / 'manager.tar.gz'
            if archive.is_file() and node.sha256(archive) == asset['sha256']:
                archive.unlink()
            return
        archive = node.download(asset['url'], work / 'manager.tar.gz', asset['sha256'], asset['size'], label='管理端运行时')
        with tempfile.TemporaryDirectory(dir=work, prefix='.unpack-') as temp:
            source = assets.unpack(archive, Path(temp), asset, manifest['sources'])
            source.rename(destination)
            node.save(receipt, asset)
        archive.unlink()  # The verified extracted runtime is the durable receipt/cache.

    def controller(self):
        spec = json.loads((ROOT / 'config/manager-install-runtime.json').read_text())
        image = spec['controllerImage']
        if not re.fullmatch(r'ghcr.io/vxanvil/cluster-api-provider-vxnip@sha256:[0-9a-f]{64}', image):
            raise ValueError('管理控制器镜像必须固定到 SHA-256。')
        self.logged(['docker', 'pull', image])
        container = command(['docker', 'create', '--label', OWNER + '=' + self.state['installationID'], image]).stdout.strip()
        try:
            self.logged(['docker', 'cp', container + ':/usr/local/bin/vxnip-controller', str(self.path / 'vxnip-controller.next')])
            target = self.path / 'vxnip-controller.next'; target.chmod(0o755); target.replace(self.path / 'vxnip-controller')
        finally:
            command(['docker', 'rm', container])

    def bootstrap_management(self):
        profile = {'schema': 1, 'managerIP': self.state['address'],
                   'controlPlaneIP': self.state['networks']['cp'], 'podCIDR': self.state['networks']['pod']}
        node.save(self.path / 'network.json', profile)
        env = dict(self.env, VXNIP_BOOTSTRAP_TRANSPORT='agent', VXNIP_BOOTSTRAP_PROVIDER_DIR=str(ROOT),
                   VXNIP_AGENT_CONTROLLER_BINARY=str(self.path / 'vxnip-controller'),
                   VXNIP_AGENT_NETWORK_PROFILE=str(self.path / 'network.json'))
        if self.state.get('profile') == 'compact':
            env['VXNIP_MANAGEMENT_MEMORY_LIMIT'] = '4g'
        if self.state.get('existing') or self.state.get('providerUpgrade'):
            self.logged(['bash', str(ROOT / 'scripts/install-agent-manager.sh'), str(self.site),
                         str(self.path / 'vxnip-controller'), self.state['address']], env=env)
        else:
            self.logged(['bash', str(ROOT / 'scripts/init-nvke-management.sh'), str(self.bundle), str(self.site),
                         self.state['address'], self.state['lan'], self.state['name']], env=env, timeout=2400)
        node.save(self.path / 'management-receipt.json', {
            'controller': node.sha256(self.path / 'vxnip-controller'),
            'bundle': node.sha256(self.site / 'agent-control/node-installer.tar.gz'), 'network': profile})

    def management_complete(self):
        receipt = self.path / 'management-receipt.json'
        if not receipt.is_file():
            return False
        saved = json.loads(receipt.read_text())
        return saved.get('controller') == node.sha256(self.path / 'vxnip-controller') == node.sha256(self.site / 'agent-control/vxnip-controller') and \
            saved.get('bundle') == node.sha256(self.site / 'agent-control/node-installer.tar.gz') and \
            command(['systemctl', 'is-active', '--quiet', 'vxnip-nvke-' + self.state['name'] + '-provider.service'], check=False).returncode == 0

    def owned_docker(self, kind, name):
        result = command(['docker', kind, 'inspect', name], check=False)
        if result.returncode:
            return False
        value = json.loads(result.stdout)[0]
        labels = value.get('Config', {}).get('Labels', {}) if kind == 'container' else value.get('Labels', {})
        if labels.get(OWNER) != self.state['installationID']:
            raise ValueError('Docker 资源已由其他安装占用：' + name)
        return value

    def docker_cp(self):
        cluster = self.state['cluster']; net = cluster + '-routed'; container = cluster + '-control-plane'
        volume = container + '-var'; owner = OWNER + '=' + self.state['installationID']
        if not self.owned_docker('network', net):
            command(['docker', 'network', 'create', '--label', owner, '--subnet', self.state['networks']['docker'],
                     '-o', 'com.docker.network.bridge.gateway_mode_ipv4=routed', net])
        if not self.owned_docker('volume', volume):
            command(['docker', 'volume', 'create', '--label', owner, volume])
        image = (self.bundle / 'control-plane-image').read_text().strip()
        if not self.owned_docker('container', container):
            args = ['docker', 'run', '-d', '--name', container, '--hostname', container, '--label', owner,
                    '--restart', 'unless-stopped', '--privileged', '--cgroupns', 'private', '--network', net,
                    '--ip', self.state['networks']['cp'], '--cpus', '3', '--memory',
                    '3g' if self.state.get('profile') == 'compact' else '4g', '--memory-swap',
                    '3g' if self.state.get('profile') == 'compact' else '4g',
                    '--mount', 'type=volume,source=' + volume + ',target=/var',
                    '--mount', 'type=bind,source=/lib/modules,target=/lib/modules,readonly',
                    '--mount', 'type=bind,source=/boot/config-' + os.uname().release + ',target=/boot/config-' + os.uname().release + ',readonly',
                    '--mount', 'type=bind,source=/dev/null,target=/etc/systemd/system/ssh.service,readonly',
                    '--mount', 'type=bind,source=/dev/null,target=/etc/systemd/system/ssh.socket,readonly',
                    '--tmpfs', '/run', '--tmpfs', '/tmp',
                    '-p', '0.0.0.0::6443/tcp', '-p', '0.0.0.0::15005/tcp', '-p', '0.0.0.0::6081/udp', image]
            command(args)
        self.state['cpContainer'] = container; self.save()
        self.wait('等待 CP 本地运行时', lambda: command(['docker', 'exec', container, 'ctr', '--namespace', 'k8s.io', 'version'], check=False).returncode == 0)
        self.logged(['docker', 'exec', container, 'bash', '-ec', '''set -o pipefail
if [[ ! -f /var/lib/vxnip-images-imported ]]; then
 for archive in /usr/lib/nvke/k8s-matrix/v1.36.3/*/*.tgz /usr/lib/nvke/cni-ovn/2.4.2/*.tgz; do
  test -f "$archive"; gzip -dc "$archive" | ctr --namespace k8s.io images import --all-platforms -
 done
 touch /var/lib/vxnip-images-imported
fi
if [[ -f /etc/sudoers.d/vxnip ]]; then
 grep -Fx 'vxnip ALL=(root) NOPASSWD: /usr/local/sbin/vxnip-kubeadm ""' /etc/sudoers.d/vxnip
 rm /etc/sudoers.d/vxnip
fi
test -z "$(ss -H -ltn 'sport = :22')"
'''], timeout=900)
        self.wait('等待 CP 系统初始化', lambda: 'status: done' in command(['docker', 'exec', container, 'cloud-init', 'status'], check=False).stdout)

    def issue(self, slot, machine_id=None, node_ip=None):
        previous = self.state['slots'].get(slot)
        if previous and previous.get('disabled'):
            raise ValueError('此工作位已移除，原退出记录保留；不会通过重新签发邀请码隐式恢复分配。')
        if previous and previous.get('host'):
            raise ValueError('这个工作位已绑定机器，请保留身份并正常管理原节点。')
        if previous:
            record = json.loads(self.k('get', 'secret', previous['secret'], '--ignore-not-found', '-o', 'json') or 'null')
            if record and record.get('data', {}).get('machineID'):
                raise ValueError('邀请码已有机器领取，请等待安装或检查该机器，不会替换其身份。')
            if record:
                # Expire using the version we observed. A concurrent first
                # claim wins the CAS and prevents invitation replacement.
                import base64
                record.setdefault('data', {})['expires'] = base64.b64encode(
                    (now() - datetime.timedelta(seconds=1)).strftime('%Y-%m-%dT%H:%M:%SZ').encode()).decode()
                self.k('replace', '-f', '-', data=json.dumps(record))
        token = secrets.token_hex(32)
        name = 'vxnip-invite-' + hashlib.sha256(token.encode()).hexdigest()[:40]
        expires = (now() + datetime.timedelta(minutes=15)).strftime('%Y-%m-%dT%H:%M:%SZ')
        data = {'expires': expires}
        if machine_id:
            data['machineID'] = machine_id
        self.k('create', '-f', '-', data=json.dumps({'apiVersion': 'v1', 'kind': 'Secret',
               'metadata': {'name': name, 'namespace': 'default', 'labels': {OWNER: self.state['installationID']}}, 'stringData': data}))
        ca = self.site / 'agent-control/ca.crt'
        pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(ca.read_text())).hexdigest()
        self.state['slots'][slot] = {'secret': name, 'code': 'vxnip1.' + token + '.' + pin, 'expires': expires}
        self.save()
        return {'endpoint': 'https://' + self.state['address'] + ':19443', 'machineID': machine_id,
                'nodeIP': node_ip, 'invitation': token}

    def enroll_cp(self):
        container = self.state['cpContainer']
        machine = command(['docker', 'exec', container, 'python3', '-c',
                           'import hashlib,pathlib;print(hashlib.sha256(("vxnip:"+pathlib.Path("/etc/machine-id").read_text().strip()).encode()).hexdigest())']).stdout.strip()
        host = 'host-' + machine[:32]
        existing = command(['docker', 'exec', container, 'test', '-f', '/etc/vxnip-agent/config.json'], check=False).returncode == 0
        if not existing:
            config = self.issue('control-plane', machine, self.state['networks']['cp'])
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode='w') as archive:
                for path in ['scripts/install-node-agent.sh', 'scripts/vxnip-node-agent.py', 'scripts/vxnip-kubeadm', 'internal/discovery/probe.py']:
                    archive.add(ROOT / path, arcname=path)
                for path, content in {'invitation/config.json': json.dumps(config).encode(),
                                      'invitation/ca.crt': (self.site / 'agent-control/ca.crt').read_bytes()}.items():
                    info = tarfile.TarInfo(path); info.mode = 0o600; info.size = len(content); archive.addfile(info, io.BytesIO(content))
            command(['docker', 'exec', container, 'mkdir', '-p', '/opt/vxnip-agent-source'])
            result = subprocess.run(['docker', 'exec', '-i', container, 'tar', '-xf', '-', '-C', '/opt/vxnip-agent-source'], input=data.getvalue(), capture_output=True)
            if result.returncode:
                raise RuntimeError('CP 本地 Agent 安装文件准备失败。')
            self.logged(['docker', 'exec', container, 'bash', '-ec',
                         'install -m 0755 /opt/vxnip-agent-source/scripts/vxnip-kubeadm /usr/local/sbin/vxnip-kubeadm; bash /opt/vxnip-agent-source/scripts/install-node-agent.sh /opt/vxnip-agent-source/invitation; rm -rf /opt/vxnip-agent-source/invitation'])
        else:
            check = command(['docker', 'exec', container, 'python3', '-c',
                             'import json,pathlib;v=json.loads(pathlib.Path("/etc/vxnip-agent/config.json").read_text());print(json.dumps({k:v[k] for k in ["endpoint","machineID"]}))']).stdout
            if json.loads(check) != {'endpoint': 'https://' + self.state['address'] + ':19443', 'machineID': machine}:
                raise ValueError('CP 已连接其他管理端，原配置已保留。')
            self.logged(['docker', 'exec', container, 'systemctl', 'enable', '--now', 'vxnip-node-agent.service'])
        self.wait('等待 CP 主动报到', lambda: self.verified_host(host))
        self.state['cpHost'] = host
        self.state['slots']['control-plane'] = {'host': host}; self.save()

    def verified_host(self, name):
        host = json.loads(self.k('get', 'vxniphost', name, '--ignore-not-found', '-o', 'json') or 'null')
        if not host or host['spec'].get('connectionMode') != 'Agent' or host['spec'].get('sshTarget'):
            return None
        observed = host.get('status', {}).get('observedAt')
        if not observed or datetime.datetime.fromisoformat(observed.replace('Z', '+00:00')) < now() - datetime.timedelta(minutes=2):
            return None
        return host if host.get('status', {}).get('discoveryReady') else None

    def create_cluster(self):
        cluster = self.state['cluster']
        request = {'name': cluster, 'controlPlaneKubernetesVersion': '1.36.3', 'cniPlugin': 'ovn-kubernetes',
                   'etcdEncrypted': False, 'network': {'podCIDR': self.state['networks']['pod'], 'serviceCIDR': self.state['networks']['service']},
                   'controlPlaneConfig': {'desiredCount': 1, 'systemReservedMemory': '1Gi', 'provisioningMonitorDisabled': True,
                       'infra': {'machineTemplate': {'apiVersion': 'infrastructure.cluster.x-k8s.io/v1alpha1',
                       'kind': 'VXNIPMachineTemplate', 'spec': {'template': {'spec': {'hostRef': self.state['cpHost'], 'bootstrapMode': 'NVKE'}}}}}},
                   'infra': {'cluster': {'apiVersion': 'infrastructure.cluster.x-k8s.io/v1alpha1', 'kind': 'VXNIPCluster',
                       'metadata': {'name': cluster}, 'spec': {'controlPlaneEndpoint': {'host': self.state['networks']['cp'], 'port': 6443}}}}}
        path = self.path / 'cluster-request.json'
        matches = [c for c in collection(self.nvke('get', 'clusters', '-o', 'json'), 'clusters') if c['name'] == cluster]
        if matches:
            if not path.exists() or json.loads(path.read_text()) != request:
                raise ValueError('集群名称已有其他请求，原集群已保留。')
        else:
            node.save(path, request)
            self.nvke('create', 'cluster', '-f', str(path))
        self.wait('等待业务集群 API', lambda: self.workload_api(), seconds=900)
        self.configure_ovn()
        self.wait('等待业务 CP 就绪', lambda: self.cp_ready(), seconds=600)

    def workload_api(self):
        self.nvke('get', 'kubeconfig', self.state['cluster'], '--output-file', str(self.path / 'workload.kubeconfig'))
        path = self.path / 'workload.kubeconfig'; path.chmod(0o600)
        expected = 'https://' + self.state['networks']['cp'] + ':6443'
        if self.w('config', 'view', '--minify', '-o', 'jsonpath={.clusters[0].cluster.server}') != expected:
            raise ValueError('业务 API 地址与本次安装不匹配。')
        return self.w('get', '--raw=/readyz') == 'ok'

    def configure_ovn(self):
        mtu = int(json.loads(command(['ip', '-j', 'link', 'show', 'dev', self.state['interface']]).stdout)[0]['mtu']) - 100
        self.logged(['bash', str(ROOT / 'scripts/configure-nvke-baremetal-ovn.sh'), '--apply',
                     str(self.path / 'workload.kubeconfig'), 'https://' + self.state['networks']['cp'] + ':6443'],
                    env=dict(self.env, OVN_MTU=str(mtu)))

    def cp_ready(self):
        nodes = json.loads(self.w('get', 'nodes', '-o', 'json'))['items']
        return any('node-role.kubernetes.io/control-plane' in n['metadata'].get('labels', {}) and
                   any(c['type'] == 'Ready' and c['status'] == 'True' for c in n['status'].get('conditions', [])) for n in nodes)

    def network_peer(self, index, address):
        path = self.path / ('peer-' + str(index) + '.env')
        values = {'CLUSTER': self.state['name'] + '-peer-' + str(index), 'CP_IP': self.state['networks']['cp'],
                  'MANAGER_IP': self.state['address'], 'WORKER_IP': address, 'TRANSPORT': 'agent'}
        content = ''.join(key + '=' + shlex.quote(value) + '\n' for key, value in values.items())
        if path.exists() and path.read_text() != content:
            raise ValueError('工作位的网络地址已变化，请先核对原分配。')
        node.atomic(path, content.encode())
        self.logged(['bash', str(ROOT / 'scripts/configure-vxnip-manager-network.sh'), '--install', str(path)])

    def reconcile(self):
        if self.state.get('reconcilePaused') or self.state.get('lifecycle', {}).get('cp'):
            return
        if 'cluster' not in self.state['steps'] or self.state['steps']['cluster'] != 'complete':
            return
        clusters = collection(self.nvke('get', 'clusters', '-o', 'json'), 'clusters')
        cluster_id = next(c['id'] for c in clusters if c['name'] == self.state['cluster'])
        pools = collection(self.nvke('get', 'nodepools', '--cluster', self.state['cluster'], '-o', 'json'), 'nodePools')
        for index in range(1, self.state['workers'] + 1):
            slot = 'worker-' + str(index); record = self.state['slots'].get(slot)
            if not record or record.get('disabled'):
                continue
            if not record.get('host'):
                invitation = json.loads(self.k('get', 'secret', record['secret'], '--ignore-not-found', '-o', 'json') or 'null')
                encoded = invitation.get('data', {}).get('machineID') if invitation else None
                if not encoded:
                    continue
                import base64
                machine = base64.b64decode(encoded).decode()
                if not re.fullmatch(r'[0-9a-f]{64}', machine):
                    raise ValueError('邀请码绑定的机器身份无效。')
                host_name = 'host-' + machine[:32]
            else:
                host_name = record['host']
            host = self.verified_host(host_name)
            if host is None:
                continue
            if any(r.get('host') == host_name for name, r in self.state['slots'].items() if name != slot):
                raise ValueError('同一机器不能绑定两个工作位。')
            if host.get('status', {}).get('claim') and not record.get('host'):
                raise ValueError('新报到机器已有其他分配，原分配已保留。')
            claim = host.get('status', {}).get('claim')
            if claim and not claim.get('name', '').startswith(self.state['cluster'] + '-'):
                raise ValueError('工作位已有其他集群分配，原分配已保留。')
            if record.get('adopted'):
                continue
            self.network_peer(index, host['spec']['nodeIP'])
            record['host'] = host_name; record.pop('code', None); self.save()
            path = self.path / (slot + '.json')
            request = {'clusterID': cluster_id, 'name': slot, 'nodeNamePrefix': 'worker' + str(index),
                       'desiredNodeCount': 1, 'systemReservedMemory': '512Mi', 'kubeReservedMemory': '256Mi',
                       'nodeLabels': {'vxnip.nvke.dev/gateway': 'local'}, 'autoModeDisabled': True, 'provisioningMonitorDisabled': True,
                       'infra': {'machineTemplate': {'apiVersion': 'infrastructure.cluster.x-k8s.io/v1alpha1',
                           'kind': 'VXNIPMachineTemplate', 'spec': {'template': {'spec': {'hostRef': host_name, 'bootstrapMode': 'NVKE'}}}}}}
            matches = [p for p in pools if p['name'] == slot]
            if not matches:
                node.save(path, request)
                self.nvke('create', 'nodepool', '-f', str(path))
            elif not path.exists() or json.loads(path.read_text()) != request:
                raise ValueError('工作池已存在且不属于本次请求，已保留。')
            self.clear_installer_taint(host)
            if self.state.get('gpuWorkers') and host.get('status', {}).get('hardware', {}).get('nvidia', {}).get('gpus'):
                self.ensure_gpu(host)

    def ensure_gpu(self, host):
        claim = host.get('status', {}).get('claim')
        if not claim:
            return
        gpu = module('manager_gpu', ROOT / 'skills/vxnip-cluster/scripts/gpu.py')
        nodes = json.loads(self.w('get', 'nodes', '-o', 'json'))['items']
        selected = next((n for n in nodes if n['spec'].get('providerID') == 'vxnip://' + claim['uid']), None)
        if not selected:
            return
        if selected['metadata'].get('labels', {}).get(gpu.SITE_LABEL) not in (None, self.state['name']):
            raise ValueError('GPU 节点已标记为其他站点，原标签已保留。')
        if selected['metadata'].get('labels', {}).get(gpu.SITE_LABEL) != self.state['name']:
            self.w('label', 'node', selected['metadata']['name'], gpu.SITE_LABEL + '=' + self.state['name'], 'nvidia.com/gpu.present=true')
        plan = {'site': self.state['name']}
        objects = [{'apiVersion': 'node.k8s.io/v1', 'kind': 'RuntimeClass', 'metadata': gpu.metadata(plan, 'nvidia'), 'handler': 'nvidia'},
                   gpu.plugin_manifest(plan, Path('/var/run'))]
        for volume in objects[1]['spec']['template']['spec']['volumes']:
            if volume['name'] == 'cdi-root':
                volume['hostPath']['type'] = 'DirectoryOrCreate'
        for obj in objects:
            namespace = ['-n', obj['metadata']['namespace']] if obj['metadata'].get('namespace') else []
            current = json.loads(self.w(*namespace, 'get', obj['kind'], obj['metadata']['name'], '--ignore-not-found', '-o', 'json') or 'null')
            if current:
                if current['metadata'].get('annotations', {}).get('vxnip.nvke.dev/plan') != gpu.identity(plan):
                    raise ValueError('GPU 资源已由其他安装管理，未覆盖。')
            else:
                self.w('create', '-f', '-', data=json.dumps(obj))

    def clear_installer_taint(self, host):
        claim = host.get('status', {}).get('claim')
        if not claim:
            return
        for n in json.loads(self.w('get', 'nodes', '-o', 'json'))['items']:
            if n['spec'].get('providerID') != 'vxnip://' + claim['uid']:
                continue
            taints = n['spec'].get('taints', [])
            remaining = [t for t in taints if not (t.get('key') == 'vxnip.nvke.dev/experiment' and t.get('value') == 'true')]
            if remaining != taints:
                patch = [{'op': 'test', 'path': '/metadata/uid', 'value': n['metadata']['uid']},
                         {'op': 'test', 'path': '/spec/taints', 'value': taints}, {'op': 'replace', 'path': '/spec/taints', 'value': remaining}]
                self.w('patch', 'node', n['metadata']['name'], '--type=json', '-p', json.dumps(patch))

    def status(self):
        expected = sum(not self.state['slots'].get('worker-' + str(i), {}).get('disabled', False)
                       for i in range(1, self.state['workers'] + 1))
        result = {'manager': self.state['address'], 'cluster': self.state['cluster'], 'steps': self.state['steps'],
                  'expectedWorkers': expected, 'slots': {k: {'host': v.get('host'), 'expires': v.get('expires'), 'disabled': v.get('disabled', False)} for k, v in self.state['slots'].items()},
                  'lifecycle': self.state.get('lifecycle', {}), 'reconcilePaused': self.state.get('reconcilePaused', False),
                  'workloadKubeconfig': str(self.path / 'workload.kubeconfig')}
        if (self.path / 'workload.kubeconfig').exists() and not self.state.get('lifecycle', {}).get('cp'):
            nodes = json.loads(self.w('get', 'nodes', '-o', 'json'))['items']
            result['nodes'] = [{'name': n['metadata']['name'], 'uid': n['metadata']['uid'], 'providerID': n['spec'].get('providerID'),
                               'ready': any(c['type'] == 'Ready' and c['status'] == 'True' for c in n['status'].get('conditions', []))} for n in nodes]
            result['ready'] = len(nodes) == expected + 1 and all(n['ready'] for n in result['nodes'])
        else:
            result['ready'] = False
        return result

    def service(self, start=True):
        program = '/usr/local/sbin/vxnip-manager'
        wrapper = '#!/bin/sh\nexec /usr/bin/python3 ' + shlex.quote(str(ROOT / 'scripts/manager-install.py')) + ' --state ' + shlex.quote(str(self.path)) + ' "$@"\n'
        if Path(program).exists():
            previous = Path(program).read_text()
            if '/scripts/manager-install.py' not in previous or ('--state ' + shlex.quote(str(self.path))) not in previous:
                raise ValueError('已有另一个管理入口，未覆盖其配置。')
        node.atomic(Path(program), wrapper.encode(), 0o755)
        for name, kubeconfig in [('vxnip-kubectl', self.path / 'workload.kubeconfig'),
                                 ('vxnip-mgmt-kubectl', self.site / 'management.kubeconfig')]:
            target = Path('/usr/local/sbin') / name
            if target.exists() and '# Generated by VXNIP manager installer' not in target.read_text():
                raise ValueError('已有同名命令，未覆盖：' + name)
            content = '#!/bin/sh\n# Generated by VXNIP manager installer\nexec ' + shlex.join(
                [str(self.bundle / 'bin/kubectl'), '--kubeconfig', str(kubeconfig)]) + ' "$@"\n'
            node.atomic(target, content.encode(), 0o755)
        unit = Path('/etc/systemd/system/vxnip-manager-reconcile.service')
        node.atomic(unit, ('''[Unit]
Description=Allocate only invitation-bound VXNIP worker slots
Wants=network-online.target
After=network-online.target docker.service
[Service]
ExecStart=/usr/local/sbin/vxnip-manager reconcile
Restart=on-failure
RestartSec=5
UMask=0077
[Install]
WantedBy=multi-user.target
''').encode(), 0o644)
        command(['systemctl', 'daemon-reload'])
        if start:
            command(['systemctl', 'enable', '--now', unit.name])

    def install(self):
        if self.state.get('lifecycle', {}).get('cp') or self.state.get('lifecycle', {}).get('manager'):
            raise ValueError('此站点已进入删除流程；请用原卸载命令继续，安装器不会重建已删除的集群。')
        self.phase('dependencies', '准备 A 端依赖', lambda: self.logged(['bash', str(ROOT / 'skills/vxnip-cluster/scripts/prerequisites.sh'), 'manager']), replay_safe=True)
        self.phase('runtime', '下载并校验管理运行时', self.runtime, replay_safe=True)
        self.phase('images', '加载已验证镜像', lambda: images.prepare(self.path / 'work/management-bundle', self.bundle, self.state['arch']),
                   completed=lambda: self.bundle.exists() and command(['sha256sum', '--quiet', '-c', 'SHA256SUMS'], env=self.env, check=False, cwd=self.bundle).returncode == 0)
        self.phase('controller', '安装固定版本 Agent 控制器', self.controller, replay_safe=True)
        self.phase('management', '启动无 SSH 管理端', self.bootstrap_management, completed=self.management_complete)
        self.phase('cp-runtime', '创建本地业务 CP', self.docker_cp, replay_safe=True)
        self.phase('cp-agent', '让 CP 主动报到', self.enroll_cp, replay_safe=True)
        self.phase('cluster', '创建业务集群控制平面', self.create_cluster, replay_safe=True)
        self.wait('检查业务 CP 当前状态', self.cp_ready)
        self.service()
        if container_snapshot(list(self.state.get('protectedContainers', {}))) != self.state.get('protectedContainers', {}):
            raise ValueError('保留容器的身份或运行状态已变化，请保留现场检查。')
        for i in range(1, self.state['workers'] + 1):
            slot = 'worker-' + str(i)
            if slot not in self.state['slots']:
                self.issue(slot)
        print('A 已就绪：管理端和业务 CP 正常。等待工作节点安装并主动报到。', flush=True)
        print('B/C 安装命令：curl -fsSL https://raw.githubusercontent.com/VXAnvil/cluster-api-provider-vxnip/codex/agent-enrollment/install-node.sh | sudo bash', flush=True)
        print('管理端地址：https://' + self.state['address'] + ':19443', flush=True)
        for slot, record in self.state['slots'].items():
            if slot != 'control-plane' and record.get('code'):
                print(slot + ' 邀请码：' + record['code'], flush=True)
        print('查看状态：sudo vxnip-manager status；重新签发未使用的邀请码：sudo vxnip-manager invite worker-1', flush=True)


def initialize(args):
    node.secure_directory(BASE)
    if args.existing_state:
        upgrade = module('manager_upgrade', ROOT / 'scripts/manager-upgrade.py')
        return upgrade.discover(args, BASE, node, command)
    path = args.state or BASE / args.name
    node.secure_directory(path)
    if (path / 'state.json').exists():
        old = json.loads((path / 'state.json').read_text())
        if (args.address and args.address != old['address']) or (args.cluster and args.cluster != old['cluster']) or \
                (args.workers is not None and args.workers != old['workers']) or (args.profile and args.profile != old.get('profile', 'standard')):
            raise ValueError('本次参数与原安装记录不符，未改动原集群。')
        return path
    route = json.loads(command(['ip', '-j', '-4', 'route', 'get', '1.1.1.1']).stdout)[0]
    address = args.address or route['prefsrc']
    memory = int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemTotal:'))) * 1024
    profile = args.profile or ('standard' if memory >= 15*1024**3 and shutil.disk_usage(BASE).free >= 40*1024**3 else 'compact')
    fresh_host(address, compact=profile == 'compact')
    # A fresh Ubuntu host has no Docker executable yet. Inspect existing
    # containers only when Docker is installed; dependencies installs it later.
    # An installed but unavailable daemon is an error, not an empty host.
    existing = command(['docker', 'ps', '-a', '--format', '{{.Names}}']).stdout.splitlines() if shutil.which('docker') else []
    if set(existing) != set(args.preserve_container):
        raise ValueError('A 上有未明确保留的容器，未接管或删除现有资源；请先核对 --preserve-container。')
    protected = container_snapshot(existing)
    routes = json.loads(command(['ip', '-j', '-4', 'route', 'show', 'table', 'main']).stdout)
    interface = next(i for i in json.loads(command(['ip', '-j', '-4', 'address', 'show']).stdout)
                     if any(a.get('local') == address for a in i.get('addr_info', [])))
    entry = next(a for a in interface['addr_info'] if a.get('local') == address)
    lan = str(ipaddress.IPv4Interface(address + '/' + str(entry['prefixlen'])).network)
    data = {'schema': 1, 'name': args.name, 'cluster': args.cluster or args.name.replace('vxnip-', 'vxnip-w-', 1),
            'address': address, 'interface': interface['ifname'], 'lan': lan, 'arch': node.architecture(),
            'installationID': secrets.token_hex(16), 'workers': args.workers or 1, 'slots': {}, 'steps': {},
            'profile': profile, 'protectedContainers': protected, 'gpuWorkers': args.gpu_workers,
            'siteState': str(path / 'site'), 'networks': choose_networks(routes), 'machineID': node.machine_identity()}
    node.save(path / 'state.json', data)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path)
    parser.add_argument('--name', default='vxnip-site')
    parser.add_argument('--cluster')
    parser.add_argument('--address')
    parser.add_argument('--workers', type=int)
    parser.add_argument('--profile', choices=['standard', 'compact'])
    parser.add_argument('--preserve-container', action='append', default=[])
    parser.add_argument('--gpu-workers', action='store_true', help='Install a device plugin for reported NVIDIA workers with an already prepared CDI runtime')
    parser.add_argument('--existing-state', type=Path)
    parser.add_argument('action', nargs='?', default='install', choices=['install', 'status', 'invite', 'reconcile', 'remove-worker', 'delete-cp', 'delete-manager'])
    parser.add_argument('slot', nargs='?', default='worker-1')
    parser.add_argument('--yes', action='store_true', help='Confirm the displayed removal scope without an interactive prompt')
    parser.add_argument('--dry-run', action='store_true', help='Display removal scope without changing the cluster')
    parser.add_argument('--timeout', type=int, default=900, help='Seconds to wait for each Agent cleanup/deletion phase')
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('请使用 sudo 运行本机管理命令。')
    if not re.fullmatch(r'vxnip-[a-z0-9][a-z0-9-]{0,20}[a-z0-9]', args.name) or \
            (args.workers is not None and not 1 <= args.workers <= 32) or \
            (args.cluster and not re.fullmatch(r'vxnip-[a-z0-9][a-z0-9-]{0,20}[a-z0-9]', args.cluster)):
        parser.error('站点名称或工作节点数量无效。')
    os.umask(0o077)
    path = initialize(args) if args.action == 'install' else args.state or BASE / args.name
    with (path / 'manager.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('另一个管理命令正在运行，请稍后重试。') from None
        manager = Manager(path)
        if manager.state['machineID'] != node.machine_identity():
            raise ValueError('管理状态属于另一台机器，原状态已保留。')
        if args.action == 'install':
            manager.check_recipe()
            manager.install()
        elif args.action == 'status':
            print(json.dumps(manager.status(), ensure_ascii=False, indent=2))
        elif args.action == 'invite':
            if manager.state.get('reconcilePaused') or manager.state.get('lifecycle', {}).get('cp'):
                raise ValueError('站点正在退出或已删除，请先处理原删除流程。')
            if args.slot not in ['worker-' + str(i) for i in range(1, manager.state['workers'] + 1)]:
                raise ValueError('未知工作位。')
            manager.issue(args.slot)
            print('管理端：https://' + manager.state['address'] + ':19443\n邀请码：' + manager.state['slots'][args.slot]['code'])
        elif args.action in ('remove-worker', 'delete-cp', 'delete-manager'):
            removal = module('manager_remove', ROOT / 'scripts/manager-remove.py')
            removal.execute(manager, {'remove-worker': 'worker', 'delete-cp': 'cp', 'delete-manager': 'manager'}[args.action],
                            args.slot, args.timeout, args.yes, args.dry_run)
        else:
            # The persistent reconciler locks each iteration so local CLI commands remain available.
            fcntl.flock(lock, fcntl.LOCK_UN)
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    manager = Manager(path); manager.reconcile()
                except (RuntimeError, ValueError, BlockingIOError) as error:
                    print(str(error), flush=True)
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                time.sleep(5)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr); sys.exit(1)
    except KeyboardInterrupt:
        print('安装已中断，进度和日志已保留。', file=sys.stderr); sys.exit(130)
    except Exception as error:
        print('操作未完成（' + type(error).__name__ + '），请保留管理端安装状态检查私有日志。', file=sys.stderr); sys.exit(1)
