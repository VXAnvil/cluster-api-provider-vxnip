"""Explicit, identity-preserving adoption of an existing local Agent site."""
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess


def discover(args, base, node, command):
    site = args.existing_state.resolve()
    fields = (site / 'site').read_text().splitlines()
    if len(fields) != 3 or not (site / 'ready').is_file() or not args.cluster:
        raise ValueError('升级需要已就绪的本机管理目录和明确的 --cluster 业务集群名称。')
    name, address, lan = fields
    if not re.fullmatch(r'vxnip-[a-z0-9][a-z0-9-]*', name):
        raise ValueError('管理站点名称无效。')
    path = args.state or base / name
    node.secure_directory(path)
    if (path / 'state.json').exists():
        return path
    bundle = Path((site / 'bundle').read_text().strip())
    container = args.cluster + '-control-plane'
    inspected = json.loads(command(['docker', 'inspect', container]).stdout)[0]
    if inspected.get('Config', {}).get('Labels', {}).get('vxnip.nvke.dev/installer') != args.cluster:
        raise ValueError('CP 容器不属于所选业务集群，原状态已保留。')
    raw = command(['docker', 'exec', container, 'python3', '-c',
                   'import json,pathlib;v=json.loads(pathlib.Path("/etc/vxnip-agent/config.json").read_text());print(json.dumps({k:v[k] for k in ["endpoint","machineID","nodeIP"]}))']).stdout
    cp = json.loads(raw)
    if cp['endpoint'] != 'https://' + address + ':19443':
        raise ValueError('CP 的 Agent 管理地址与站点不符。')
    k = [str(bundle / 'bin/kubectl'), '--kubeconfig', str(site / 'management.kubeconfig'), '--request-timeout=20s']
    hosts = json.loads(command([*k, 'get', 'vxniphosts', '-o', 'json']).stdout)['items']
    cp_host = 'host-' + cp['machineID'][:32]
    bound = [h for h in hosts if h.get('status', {}).get('claim', {}).get('name', '').startswith(args.cluster + '-')]
    if not any(h['metadata']['name'] == cp_host and h['spec'].get('nodeIP') == cp['nodeIP'] for h in bound):
        raise ValueError('CP 身份和原集群分配不符。')
    if any(h['spec'].get('connectionMode') != 'Agent' or h['spec'].get('sshTarget') for h in bound):
        raise ValueError('原集群仍有 SSH 节点，请先完成保留身份的 Agent 迁移。')
    workers = sorted([h for h in bound if h['metadata']['name'] != cp_host], key=lambda h: h['spec']['nodeIP'])
    worker_count = args.workers or max(1, len(workers))
    if len(workers) > worker_count:
        raise ValueError('工作节点数量小于原集群，升级不会自动缩容。')
    env = dict(os.environ, XDG_CONFIG_HOME=str(site / 'nvkectl-config'), XDG_CACHE_HOME=str(site / 'nvkectl-cache'))
    workload = path / 'workload.kubeconfig'
    command([str(bundle / 'bin/nvkectl'), '--site', name, 'get', 'kubeconfig', args.cluster, '--output-file', str(workload)], env=env)
    workload.chmod(0o600)
    raw = command([str(bundle / 'bin/kubectl'), '--kubeconfig', str(workload), '-n', 'kube-system', 'get', 'cm', 'kubeadm-config', '-o', 'json']).stdout
    import yaml
    config = yaml.safe_load(json.loads(raw)['data']['ClusterConfiguration'])
    networking = config['networking']
    network = next(v for v in inspected['NetworkSettings']['Networks'].values() if v.get('IPAddress') == cp['nodeIP'])
    subnet = str(ipaddress.IPv4Interface(cp['nodeIP'] + '/' + str(network['IPPrefixLen'])).network)
    interface = next(i for i in json.loads(command(['ip', '-j', '-4', 'address', 'show']).stdout)
                     if any(a.get('local') == address for a in i.get('addr_info', [])))
    state = {'schema': 1, 'existing': True, 'name': name, 'cluster': args.cluster, 'address': address,
             'lan': lan, 'interface': interface['ifname'], 'arch': node.architecture(), 'machineID': node.machine_identity(),
             'installationID': secrets.token_hex(16), 'siteState': str(site), 'workers': worker_count,
             'cpContainer': container, 'cpHost': cp_host,
             'networks': {'cp': cp['nodeIP'], 'docker': subnet, 'pod': networking['podSubnet'], 'service': networking['serviceSubnet']},
             'steps': {n: 'complete' for n in ['dependencies', 'runtime', 'images', 'cp-runtime', 'cp-agent', 'cluster']},
             'slots': {'control-plane': {'host': cp_host}}}
    for index, host in enumerate(workers, 1):
        state['slots']['worker-' + str(index)] = {'host': host['metadata']['name'], 'adopted': True}
    node.save(path / 'state.json', state)
    return path
