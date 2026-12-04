#!/usr/bin/python3
"""Ordered, resumable removal for locally installed Agent management sites."""
import argparse
import base64
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('manager_install_remove', ROOT / 'scripts/manager-install.py')
install = importlib.util.module_from_spec(spec); spec.loader.exec_module(install)


def decoded(secret, field):
    return base64.b64decode(secret.get('data', {}).get(field, '')).decode()


class Removal:
    def __init__(self, manager, timeout=900):
        self.m = manager
        self.timeout = timeout

    def mark(self, record, **values):
        record.update(values); self.m.save()

    def wait(self, label, check):
        print(label + '…', flush=True)
        deadline = time.monotonic() + self.timeout
        report = time.monotonic() + 15
        while True:
            if check():
                return
            if time.monotonic() >= deadline:
                raise RuntimeError(label + '超时。自动补位已暂停，管理端和日志已保留；恢复节点连接后重复同一命令继续。')
            if time.monotonic() >= report:
                print('仍在' + label + '；保留管理端，等待清理回执。', flush=True)
                report = time.monotonic() + 15
            time.sleep(3)

    def plan(self, action, slot):
        state = self.m.state
        if not re.fullmatch(r'vxnip-[a-z0-9][a-z0-9-]{0,30}', state['name']) or not re.fullmatch(r'vxnip-[a-z0-9][a-z0-9-]{0,30}', state['cluster']):
            raise ValueError('安装记录中的站点名称无效。')
        if action == 'worker' and slot not in ['worker-' + str(i) for i in range(1, state['workers'] + 1)]:
            raise ValueError('未知工作位：' + slot)
        if action != 'worker' and state.get('existing'):
            raise ValueError('此站点由保留模式接入，未拥有原 CP/管理集群，不能用新装卸载入口删除。')
        if action != 'worker' and not state.get('cpHost'):
            raise ValueError('A 尚未完成 CP 身份登记；此入口仅支持已完成安装的站点，请保留安装日志检查。')
        return {'action': action, 'manager': state['address'], 'site': state['name'], 'cluster': state['cluster'],
                'workers': [slot] if action == 'worker' else ['worker-' + str(i) for i in range(1, state['workers'] + 1)],
                'deleteBusinessClusterAndEtcd': action in ('cp', 'manager'), 'deleteManagementCluster': action == 'manager',
                'preserve': ['GPU drivers', 'shared Docker/containerd', 'node Agent and isolated runtime', 'unrelated containers', 'download cache and private removal receipts']}

    def pause(self):
        # Persist first, while holding manager.lock; even an explicit service
        # restart must see the tombstones. Replace old installed wrappers so
        # pre-lifecycle reconcilers cannot silently recreate a removed pool.
        self.m.state['reconcilePaused'] = True; self.m.save()
        install.command(['systemctl', 'disable', '--now', 'vxnip-manager-reconcile.service'])
        self.m.service(start=False)

    def clusters(self):
        return install.collection(self.m.nvke('get', 'clusters', '-o', 'json'), 'clusters')

    def cluster(self):
        values = [c for c in self.clusters() if c['name'] == self.m.state['cluster']]
        if len(values) > 1:
            raise ValueError('业务集群名称不唯一，已保留现场。')
        return values[0] if values else None

    def pools(self):
        return install.collection(self.m.nvke('get', 'nodepools', '--cluster', self.m.state['cluster'], '-o', 'json'), 'nodePools')

    def host(self, name):
        return json.loads(self.m.k('get', 'vxniphost', name, '--ignore-not-found', '-o', 'json') or 'null')

    def machines(self):
        return json.loads(self.m.k('get', 'vxnipmachines.infrastructure.cluster.x-k8s.io', '-A', '-o', 'json'))['items']

    def snapshot_host(self, name):
        host = self.host(name)
        if not host or host['spec'].get('connectionMode') != 'Agent' or host['spec'].get('sshTarget'):
            raise ValueError('工作位未绑定可核对的 Agent 身份：' + name)
        claim = host.get('status', {}).get('claim')
        if claim and not claim['name'].startswith(self.m.state['cluster'] + '-'):
            raise ValueError('节点已有其他集群分配，未删除：' + name)
        return {'host': name, 'uid': host['metadata']['uid'], 'machineID': host['spec']['machineID'], 'claim': claim}

    def released(self, snapshot):
        host = self.host(snapshot['host'])
        if not host or host['metadata']['uid'] != snapshot['uid'] or host['spec']['machineID'] != snapshot['machineID']:
            raise ValueError('等待退出时节点身份发生变化，已保留现场。')
        current = host.get('status', {}).get('claim')
        if current and current != snapshot['claim']:
            raise ValueError('节点出现未记录的新分配，未跳过清理。')
        machines = [m for m in self.machines() if m['spec'].get('hostRef') == snapshot['host']]
        claim = snapshot['claim']
        receipt = True
        if claim:
            request = {'action': 'reset-nvke', 'machineID': snapshot['machineID'], 'ownerUID': claim['uid']}
            digest = hashlib.sha256(json.dumps(request, separators=(',', ':')).encode()).hexdigest()
            task = json.loads(self.m.k('get', 'secret', 'vxnip-task-' + digest[:48], '--ignore-not-found', '-o', 'json') or 'null')
            if task:
                if task.get('metadata', {}).get('labels', {}).get('vxnip.nvke.dev/agent-host') != snapshot['host'] or decoded(task, 'ownerUID') != claim['uid'] or decoded(task, 'machineID') != snapshot['machineID']:
                    raise ValueError('节点退出回执身份不匹配。')
                phase = decoded(task, 'phase')
                if phase in ('Failed', 'Cancelled'):
                    raise RuntimeError('节点本机清理失败，未释放所有权；请检查节点 /var/lib/vxnip-agent 的私有日志，再继续原命令。')
                receipt = phase == 'Complete'
            else:
                # A reservation that never started bootstrap needs no reset.
                # Require the recorded machine to have explicitly proven this
                # before deletion, rather than assuming a missing task means OK.
                receipt = snapshot.get('bootstrapNeverStarted', False)
        return not current and not machines and receipt

    def capture(self, name):
        value = self.snapshot_host(name)
        if value['claim']:
            machines = [m for m in self.machines() if m['metadata']['uid'] == value['claim']['uid']]
            if len(machines) != 1:
                raise ValueError('节点分配缺少匹配的 Machine，未开始删除。')
            machine = machines[0]
            value['bootstrapNeverStarted'] = not machine.get('status', {}).get('bootstrapStarted', False)
        return value

    def bound_host(self, slot):
        record = self.m.state['slots'].get(slot, {})
        if record.get('host'):
            return record['host']
        if record.get('secret'):
            secret = json.loads(self.m.k('get', 'secret', record['secret'], '--ignore-not-found', '-o', 'json') or 'null')
            mid = decoded(secret or {}, 'machineID')
            if mid:
                if not re.fullmatch(r'[0-9a-f]{64}', mid):
                    raise ValueError('工作位邀请码身份无效。')
                return 'host-' + mid[:32]
        return None

    def expire_invite(self, slot):
        record = self.m.state['slots'].get(slot, {})
        if not record.get('secret'):
            return
        secret = json.loads(self.m.k('get', 'secret', record['secret'], '--ignore-not-found', '-o', 'json') or 'null')
        if secret and not decoded(secret, 'machineID'):
            secret.setdefault('data', {})['expires'] = base64.b64encode(b'1970-01-01T00:00:00Z').decode()
            # CAS prevents a first enrollment from racing an invitation expiry.
            self.m.k('replace', '-f', '-', data=json.dumps(secret))

    def peer_cleanup(self, slot):
        index = int(slot.split('-')[1]); path = self.m.path / ('peer-' + str(index) + '.env')
        if path.exists():
            self.m.logged(['bash', str(ROOT / 'scripts/configure-vxnip-manager-network.sh'), '--remove', str(path)])

    def worker(self, slot):
        lifecycle = self.m.state.setdefault('lifecycle', {}).setdefault('workers', {})
        record = lifecycle.setdefault(slot, {})
        if record.get('phase') == 'complete':
            print(slot + ' 已移除。', flush=True); return
        if not record:
            cluster = self.cluster()
            pools = [p for p in self.pools() if p['name'] == slot] if cluster else []
            name = self.bound_host(slot)
            if pools:
                if len(pools) != 1 or not name or pools[0].get('controlPlane'):
                    raise ValueError('工作池身份无法核对，未删除。')
                ref = pools[0].get('infra', {}).get('machineTemplate', {}).get('spec', {}).get('template', {}).get('spec', {}).get('hostRef')
                if ref != name:
                    raise ValueError('工作池已指向其他机器，未删除。')
            snapshot = self.capture(name) if name else None
            if not cluster and snapshot and snapshot['claim']:
                raise ValueError('业务集群记录缺失但节点仍被占用，未绕过退出。')
            record.update(phase='pending', host=snapshot, poolID=pools[0]['id'] if pools else None,
                          clusterID=cluster['id'] if cluster else None)
            self.m.state['slots'].setdefault(slot, {})['disabled'] = True
            self.m.save()
        self.expire_invite(slot)
        cluster = self.cluster()
        if cluster and cluster['id'] != record['clusterID']:
            raise ValueError('业务集群身份发生变化，未删除新的集群。')
        pools = [p for p in self.pools() if p['name'] == slot] if cluster else []
        if pools:
            if len(pools) != 1 or pools[0]['id'] != record['poolID']:
                raise ValueError('工作池身份发生变化，未删除新的工作池。')
            # The upstream operation drains nodes and then deletes their CAPI
            # Machines. The VXNIP finalizer waits for the local Agent receipt.
            self.m.nvke('delete', 'nodepool', slot, '--cluster', self.m.state['cluster'])
        def done():
            released = not record['host'] or self.released(record['host'])
            pool_gone = not self.cluster() or not any(p['id'] == record['poolID'] for p in self.pools())
            if released and pool_gone and record['host']:
                claim = record['host']['claim']
                if claim:
                    nodes = json.loads(self.m.w('get', 'nodes', '-o', 'json'))['items']
                    return not any(n['spec'].get('providerID') == 'vxnip://' + claim['uid'] for n in nodes)
            return released and pool_gone
        self.wait('等待 ' + slot + ' 本机清理、退出回执和工作池删除', done)
        self.peer_cleanup(slot)
        self.mark(record, phase='complete')
        print(slot + ' 已退出；Agent 和运行时保留，自动补位已关闭。', flush=True)

    def docker(self, kind, name):
        args = ['docker', 'ps', '-a', '--format', '{{.Names}}'] if kind == 'container' else ['docker', kind, 'ls', '--format', '{{.Name}}']
        if name not in install.command(args).stdout.splitlines():
            return None
        value = json.loads(install.command(['docker', kind, 'inspect', name]).stdout)[0]
        labels = value.get('Config', {}).get('Labels', {}) if kind == 'container' else value.get('Labels', {})
        if labels.get(install.OWNER) != self.m.state['installationID']:
            raise ValueError('Docker 资源不属于此安装，未删除：' + name)
        return {'id': value.get('Id', value['Name']), 'created': value.get('CreatedAt'), 'name': name}

    def cp(self):
        lifecycle = self.m.state.setdefault('lifecycle', {})
        record = lifecycle.setdefault('cp', {})
        if record.get('phase') == 'complete':
            print('业务 CP 已删除。', flush=True); return
        if not record:
            cluster = self.cluster()
            # Refuse to silently tear down pools added outside this installer.
            known = {'worker-' + str(i) for i in range(1, self.m.state['workers'] + 1)}
            if cluster and any(not p.get('controlPlane') and p['name'] not in known for p in self.pools()):
                raise ValueError('业务集群存在安装器之外的工作池，请先明确处理其节点。')
            container = self.m.state['cluster'] + '-control-plane'
            resources = {k: self.docker(k, n) for k, n in [('container', container), ('volume', container + '-var'), ('network', self.m.state['cluster'] + '-routed')]}
            record.update(phase='pending', clusterID=cluster['id'] if cluster else None,
                          host=self.capture(self.m.state['cpHost']), resources=resources)
            self.m.save()
        for index in range(1, self.m.state['workers'] + 1):
            self.worker('worker-' + str(index))
        cluster = self.cluster()
        if cluster:
            if cluster['id'] != record['clusterID']:
                raise ValueError('业务集群身份变化，未删除新集群。')
            self.m.nvke('delete', 'cluster', self.m.state['cluster'])
        self.wait('等待 CP 本机清理回执和业务集群删除', lambda: self.released(record['host']) and not self.cluster())
        self.mark(record, phase='agents-released')
        # Preflight all identities before removing any Docker resource. Never
        # use prune or delete a container just because its name looks familiar.
        for kind, saved in record['resources'].items():
            name = saved['name'] if saved else self.m.state['cluster'] + ('-control-plane' if kind == 'container' else '-control-plane-var' if kind == 'volume' else '-routed')
            current = self.docker(kind, name)
            if current and current != saved:
                raise ValueError('CP 资源身份变化，未删除：' + name)
        for kind in ('container', 'volume', 'network'):
            saved = record['resources'][kind]
            if saved and self.docker(kind, saved['name']):
                args = ['docker', 'rm', '-f', saved['name']] if kind == 'container' else ['docker', kind, 'rm', saved['name']]
                install.command(args)
        self.mark(record, phase='complete')
        print('业务集群和 CP 已删除；NVKE 管理集群保留。', flush=True)

    def management_container(self):
        state = self.m.state
        names = install.command(['docker', 'ps', '-a', '--filter', 'label=io.x-k8s.kind.cluster=' + state['name'], '--format', '{{.Names}}']).stdout.splitlines()
        if not names:
            return None
        if names != [state['name'] + '-control-plane'] or not (self.m.site / 'creates-kind').is_file():
            raise ValueError('管理集群不是本安装器创建的单节点 Kind，未删除。')
        value = json.loads(install.command(['docker', 'inspect', names[0]]).stdout)[0]
        if value['Config']['Labels'].get('io.x-k8s.kind.role') != 'control-plane':
            raise ValueError('管理容器身份不符。')
        return value['Id']

    def manager(self):
        lifecycle = self.m.state.setdefault('lifecycle', {})
        record = lifecycle.setdefault('manager', {})
        if record.get('phase') == 'complete':
            print('NVKE 管理集群已删除。', flush=True); return
        if not record:
            if self.m.k('config', 'current-context').strip() != 'kind-' + self.m.state['name']:
                raise ValueError('管理 kubeconfig 与本机 Kind 不符。')
            container = self.management_container()
            if not container:
                raise ValueError('缺少可核对的管理容器，未开始卸载。')
            record.update(phase='pending', containerID=container)
            self.m.save()
        if record['phase'] not in ('services-stopping', 'services-stopped'):
            if any(c['name'] != self.m.state['cluster'] for c in self.clusters()):
                raise ValueError('管理端还托管其他业务集群，未删除管理端。')
            self.cp()
            if self.clusters() or self.machines():
                raise ValueError('管理端仍有集群或未清理 Machine，管理端已保留。')
            hosts = json.loads(self.m.k('get', 'vxniphosts', '-o', 'json'))['items']
            if any(h.get('status', {}).get('claim') for h in hosts):
                raise ValueError('管理端仍有节点分配，未删除。')
            tasks = json.loads(self.m.k('get', 'secrets', '-l', 'vxnip.nvke.dev/agent-host', '-o', 'json'))['items']
            if any(decoded(t, 'phase') in ('Pending', 'Running') for t in tasks):
                raise ValueError('仍有未完成的 Agent 任务，管理端已保留。')
            self.mark(record, phase='ready-to-stop')
        current = self.management_container()
        if current and current != record['containerID']:
            raise ValueError('管理容器已更换，未删除新的容器。')
        # The local API and Provider must remain running until every receipt is
        # verified. A lost kind reply resumes from this durable checkpoint.
        if record['phase'] != 'services-stopped':
            self.mark(record, phase='services-stopping')
            for suffix in ('identity-recovery.timer', 'identity-recovery.service', 'enrollment.service', 'api.service', 'provider.service'):
                unit = 'vxnip-nvke-' + self.m.state['name'] + '-' + suffix
                if install.command(['systemctl', 'cat', unit], check=False).returncode == 0:
                    install.command(['systemctl', 'disable', '--now', unit])
            self.mark(record, phase='services-stopped')
        if current:
            install.command([str(self.m.bundle / 'bin/kind'), 'delete', 'cluster', '--name', self.m.state['name'],
                             '--kubeconfig', str(self.m.site / 'management.kubeconfig')], timeout=300)
        if self.management_container():
            raise RuntimeError('管理容器尚未删除，请重复原命令继续。')
        self.mark(record, phase='complete')
        print('NVKE 管理集群已删除；其他容器、共享运行时和安装缓存保留。', flush=True)


def execute(manager, action, slot='worker-1', timeout=900, yes=False, dry_run=False):
    if not 1 <= timeout <= 86400:
        raise ValueError('--timeout 必须在 1 到 86400 秒之间。')
    removal = Removal(manager, timeout)
    plan = removal.plan(action, slot)
    print('管理端：' + plan['manager'] + '；站点：' + plan['site'], flush=True)
    if action == 'worker':
        print('移除 Worker：' + slot + '；业务 CP 和管理集群保留。', flush=True)
    else:
        print('退出全部 Worker，删除业务集群 ' + plan['cluster'] + '、CP 容器及其 etcd 数据。', flush=True)
        if action == 'manager':
            print('随后删除 NVKE 管理集群 ' + plan['site'] + '。', flush=True)
        else:
            print('NVKE 管理集群保留。', flush=True)
    print('保留 GPU 驱动、共享 Docker/containerd、节点 Agent 和独立运行时、其他容器及安装缓存。', flush=True)
    if manager.state['machineID'] != install.node.machine_identity():
        raise ValueError('管理状态属于另一台机器，未执行删除。')
    if dry_run:
        print('以上为删除范围预览，未改变集群。', flush=True)
        return
    if not yes:
        target = slot if action == 'worker' else manager.state['cluster'] if action == 'cp' else manager.state['name']
        try:
            with open('/dev/tty', 'w') as output:
                output.write('确认删除以上范围，请输入 ' + target + '：'); output.flush()
            with open('/dev/tty', 'r') as source:
                answer = source.readline().strip()
        except OSError:
            raise ValueError('请在本机终端执行，或核对 --dry-run 后使用 --yes。') from None
        if answer != target:
            print('已取消，集群未改变。', flush=True); return
    removal.pause()
    if action == 'worker':
        removal.worker(slot)
        # Preserve a previous CP/manager teardown pause, including after reboot.
        if not manager.state.get('lifecycle', {}).get('cp') and not manager.state.get('lifecycle', {}).get('manager'):
            manager.state['reconcilePaused'] = False; manager.save()
            manager.service()
    elif action == 'cp':
        removal.cp()
    else:
        removal.manager()


def main():
    parser = argparse.ArgumentParser(description='在 A 本机按顺序退出节点和删除 VXNIP/NVKE 集群，全程不需要 SSH。')
    parser.add_argument('action', choices=['worker', 'cp', 'manager'])
    parser.add_argument('slot', nargs='?')
    parser.add_argument('--state', type=Path, default=install.BASE / 'vxnip-site')
    parser.add_argument('--yes', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--timeout', type=int, default=900)
    args = parser.parse_args()
    if args.action != 'worker' and args.slot is not None:
        parser.error('cp/manager 不接收工作位参数；请用 --state 选择管理站点。')
    if os.geteuid() != 0:
        parser.error('请使用 sudo bash uninstall.sh 执行。')
    if not (args.state / 'state.json').is_file():
        raise ValueError('没有找到管理端安装记录，请在 A 执行，或用 --state 指定原目录。')
    install.node.secure_directory(args.state)
    os.umask(0o077)
    with (args.state / 'manager.lock').open('a') as lock:
        deadline = time.monotonic() + 30
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB); break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ValueError('另一个管理命令正在运行，请稍后重复原命令。') from None
                time.sleep(1)
        execute(install.Manager(args.state), args.action, args.slot or 'worker-1', args.timeout, args.yes, args.dry_run)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('操作已中断；原进度已保留，请重复同一命令继续。', file=sys.stderr); sys.exit(130)
    except (ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr); sys.exit(1)
    except Exception as error:
        print('卸载未完成（' + type(error).__name__ + '），请保留原状态和私有日志，重复同一命令可继续核对。', file=sys.stderr); sys.exit(1)
