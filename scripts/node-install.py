#!/usr/bin/python3
"""Install an outbound VXNIP node using only a manager address and invite."""
import argparse
import datetime
import fcntl
import getpass
import hashlib
import hmac
from http.client import IncompleteRead
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

STATE = Path("/var/lib/vxnip-installer")
DEFAULT_STATE = STATE
STATE_CANDIDATES = [DEFAULT_STATE, Path('/home/.vxnip-installer')]
CONFIG = Path("/etc/vxnip-agent/config.json")
RUNTIME = Path("/opt/vxnip/runtime")
AGENT_STATE = Path('/var/lib/vxnip-agent')
RETIRED_STATE = Path('/var/lib/vxnip-retired')
PACKAGES = ["ca-certificates", "curl", "iproute2", "iptables", "kmod", "openvswitch-switch",
            "conntrack", "socat", "ethtool", "nftables", "cloud-init"]


class InstallError(Exception):
    pass


class InvitationError(InstallError):
    pass


def say(message):
    print(message, flush=True)


def atomic(path, content, mode=0o600):
    temporary = path.with_suffix(path.suffix + ".next")
    with temporary.open("wb") as output:
        os.fchmod(output.fileno(), mode)
        output.write(content)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)


def save(path, value):
    atomic(path, json.dumps(value, sort_keys=True).encode())


def secure_directory(path):
    for parent in reversed([path, *path.parents]):
        if parent.exists():
            st = parent.lstat()
            if parent.is_symlink() or not parent.is_dir() or st.st_uid != 0 or st.st_mode & 0o022:
                raise InstallError("安装目录权限不安全：" + str(parent))
        else:
            parent.mkdir(mode=0o700)


def architecture(machine=None):
    machine = machine or platform.machine()
    try:
        return {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}[machine]
    except KeyError:
        raise InstallError("当前仅支持 AMD64 和 ARM64。") from None


def endpoint(value):
    value = value.strip()
    shorthand = "://" not in value
    if shorthand:
        value = "https://" + value
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        raise InstallError("请输入 HTTPS 管理端地址，例如 https://10.0.0.52:19443")
    try:
        port = parsed.port or (19443 if shorthand else 443)
    except ValueError:
        raise InstallError("管理端端口无效。") from None
    if not 1 <= port <= 65535:
        raise InstallError("管理端端口无效。")
    host = parsed.hostname.lower()
    if ":" in host:
        host = "[" + host + "]"
    canonical = "https://" + host + (":" + str(port) if port != 443 else "")
    return canonical, parsed.hostname, port


def invitation(value):
    parts = value.strip().lower().split(".")
    if len(parts) != 3 or parts[0] != "vxnip1" or any(not re.fullmatch(r"[a-f0-9]{64}", p) for p in parts[1:]):
        raise InstallError("邀请码格式无效，请使用管理端新生成的完整邀请码。")
    return parts[1], parts[2]


def trust_manager(host, port, pin):
    # This unauthenticated connection obtains only a certificate, never code or
    # credentials. The invitation authenticates its exact DER SHA-256 digest.
    pem = ssl.get_server_certificate((host, port), timeout=20)
    observed = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    if not hmac.compare_digest(observed, pin):
        raise InstallError("管理端证书与邀请码不匹配。尚未发送邀请码或安装软件，请核对地址。")
    context = ssl.create_default_context(cadata=pem)
    return context, pem


def machine_identity():
    value = Path("/etc/machine-id").read_text().strip()
    if not re.fullmatch(r"[a-fA-F0-9]{32}", value) or int(value, 16) == 0:
        raise InstallError("本机 machine-id 无效，请先完成操作系统初始化。")
    return hashlib.sha256(("vxnip:" + value).encode()).hexdigest()


def local_ip(host, port):
    address = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)[0][4]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect(address)
        result = sock.getsockname()[0]
    if not ipaddress.IPv4Address(result).is_global and not ipaddress.IPv4Address(result).is_private:
        raise InstallError("无法自动选择可路由的本机 IPv4 地址。")
    return result


def early_inventory(identity, node_ip):
    return {"machine_id_hash": identity, "hostname": socket.gethostname(), "os": "Ubuntu",
            "architecture": platform.machine(), "logical_cpus": os.cpu_count() or 1,
            "interfaces": [{"addresses": [node_ip + "/32"]}]}


def preflight(root=Path("/"), check_space=True):
    release = dict(line.split("=", 1) for line in (root / "etc/os-release").read_text().splitlines() if "=" in line)
    if release.get("ID", "").strip('"') != "ubuntu" or release.get("VERSION_ID", "").strip('"') not in {"22.04", "24.04"}:
        raise InstallError("当前支持 Ubuntu 22.04 / 24.04。")
    for path in ["etc/kubernetes/kubelet.conf", "etc/kubernetes/bootstrap-kubelet.conf",
                 "var/lib/vxnip-kubeadm/current.json", "var/lib/homelab-kubeadm/current.json", "var/lib/etcd/member"]:
        if (root / path).exists() or (root / path).is_symlink():
            raise InstallError("这台机器已有集群分配，已保留原状态；请先正常退出原集群。")
    cni = root / "etc/cni/net.d"
    if cni.exists() and any(p.name != ".kubernetes-cni-keep" for p in cni.iterdir()):
        raise InstallError("检测到已有 CNI 网络配置，请先核对现有集群归属。")
    if root == Path("/"):
        if subprocess.run(["systemd-detect-virt", "--container", "--quiet"], check=False).returncode == 0:
            raise InstallError("请在实体机或虚拟机内安装，当前不支持系统容器。")
        if check_space and shutil.disk_usage(STATE if STATE.exists() else STATE.parent).free < 10 * 1024**3:
            raise InstallError("节点安装需要至少 10 GiB 可用磁盘。")


def validate_apt_plan(plan):
    if re.search(r"(?m)^Remv ", plan):
        raise InstallError("依赖安装会移除已有软件，已停止；请先处理软件包冲突。")
    # Ubuntu publishes matching libevent subpackages together. Installing OVS
    # can require its small shared library to match the newly installed half.
    # Do not turn this into an upgrade of host runtimes, drivers or services.
    compatible = re.compile(r"^libevent-(?:core|extra|pthreads|openssl)-2\.1-7(?:t64)?$")
    upgrades = re.findall(r"(?m)^Inst (\S+) \[", plan)
    if any(not compatible.fullmatch(name.split(":")[0]) for name in upgrades):
        raise InstallError("依赖安装会升级已有系统组件，已停止；请管理员先处理软件包冲突。")


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def download(url, target, expected, size=None, context=None, label="组件"):
    if urlsplit(url).scheme != "https":
        raise InstallError("下载地址必须使用 HTTPS。")
    if target.exists() and sha256(target) == expected:
        say(label + "：已校验缓存，继续使用。")
        return target
    partial = target.with_suffix(target.suffix + ".partial")
    for attempt in range(4):
        offset = partial.stat().st_size if partial.exists() else 0
        if offset and size is not None and offset == size and sha256(partial) == expected:
            partial.replace(target)
            return target
        if size is not None and offset >= size:
            partial.unlink()
            offset = 0
        request = Request(url, headers={"User-Agent": "VXNIP-node-installer/1"})
        if offset:
            say(label + "：从 " + str(offset // 1024**2) + " MiB 继续下载。")
            request.add_header("Range", "bytes=" + str(offset) + "-")
        try:
            with urlopen(request, context=context, timeout=60) as response:
                if urlsplit(response.url).scheme != "https":
                    raise InstallError("下载被重定向到非 HTTPS 地址。")
                append = response.status == 206 and offset > 0
                if append and not response.headers.get("Content-Range", "").startswith("bytes " + str(offset) + "-"):
                    raise InstallError("下载续传范围不匹配。")
                received = offset if append else 0
                last_update = time.monotonic()
                with partial.open("ab" if append else "wb") as output:
                    while True:
                        block = response.read(1024 * 1024)
                        if not block:
                            break
                        received += len(block)
                        if received > (size if size is not None else 256 * 1024**2):
                            raise InstallError("下载大小超过预期。")
                        output.write(block)
                        if time.monotonic() - last_update >= 5:
                            total = size or int(response.headers.get("Content-Length", "0")) + (offset if append else 0)
                            percent = str(min(100, received * 100 // total)) + "% · " if total else ""
                            say(label + "：" + percent + str(received // 1024**2) + " MiB")
                            last_update = time.monotonic()
                    output.flush()
                    os.fsync(output.fileno())
            if (size is None or partial.stat().st_size == size) and sha256(partial) == expected:
                partial.replace(target)
                say(label + "：下载完成，校验通过。")
                return target
            # Keep short transfers for resuming, discard a complete bad file.
            if size is None or partial.stat().st_size >= size:
                partial.unlink()
                raise InstallError("下载校验失败；未运行下载的组件，请重新执行安装命令。")
        except HTTPError as error:
            if error.code in {401, 403, 404, 410}:
                raise InstallError(label + "暂不可下载（HTTP " + str(error.code) + "）。进度已保留，请联系管理员检查安装资源。") from None
            if attempt == 3:
                raise InstallError(label + "下载暂时失败，已保留进度；请稍后重新执行同一安装命令。") from None
            say(label + "下载暂时失败，正在重试（" + str(attempt + 1) + "/3）…")
        except ssl.SSLCertVerificationError:
            raise InstallError(label + "下载证书验证失败，请检查系统时间和网络代理；未运行下载内容。") from None
        except (OSError, URLError, IncompleteRead) as error:
            if isinstance(getattr(error, "reason", None), ssl.SSLCertVerificationError):
                raise InstallError(label + "下载证书验证失败，请检查系统时间和网络代理；未运行下载内容。") from None
            if attempt == 3:
                raise InstallError("下载中断，已保留进度；网络恢复后重新执行安装命令。") from None
            say(label + "下载中断，正在续传（" + str(attempt + 1) + "/3）…")
        time.sleep(min(attempt + 1, 3))
    raise InstallError("下载未完成，已保留进度，请重新执行安装命令。")


def extract(archive, destination, limit):
    with tarfile.open(archive, "r:gz") as source:
        members = source.getmembers()
        names = set()
        total = 0
        for member in members:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or not path.parts or member.name in names or not (member.isfile() or member.isdir()):
                raise InstallError("安装包包含不安全路径或链接。")
            names.add(member.name)
            total += member.size
            if total > limit:
                raise InstallError("安装包解压大小超过预期。")
        secure_directory(destination)
        for member in members:
            path = destination / member.name
            secure_directory(path if member.isdir() else path.parent)
            if member.isfile():
                with source.extractfile(member) as stream:
                    atomic(path, stream.read(), member.mode & 0o755)


class Installer:
    def __init__(self, server, code, node_ip=None, reuse_prepared=False):
        self.server, host, port = endpoint(server)
        secret, pin = invitation(code)
        self.tls, self.ca = trust_manager(host, port, pin)
        self.identity, self.arch = machine_identity(), architecture()
        self.node_ip = node_ip or local_ip(host, port)
        self.journal = STATE / "journal.json"
        self.state = json.loads(self.journal.read_text()) if self.journal.exists() else {
            "endpoint": self.server, "machineID": self.identity, "pin": pin,
            "invitation": secret, "credential": secrets.token_hex(32), "steps": {}}
        if any(self.state.get(k) != v for k, v in {"endpoint": self.server, "machineID": self.identity, "pin": pin}.items()):
            raise InstallError("已有另一份安装记录，请保留现场并核对管理端和邀请码。")
        self.state["invitation"] = secret  # A replacement invite keeps downloads and the local credential.
        if reuse_prepared and self.state.get('steps', {}).get('node') == 'started' and not self.state.get('reusePrepared'):
            raise InstallError('上次运行时准备存在未确认变更，未改为复用模式；请保留现场检查。')
        # A clean journal can discover an existing prepared runtime. A journal
        # that already recorded fresh preparation retains its original mode.
        discovered = not self.state.get('steps') and Path('/etc/systemd/system/vxnip-nvke-containerd.service').is_file()
        self.reuse_prepared = bool(reuse_prepared or self.state.get('reusePrepared', discovered))
        self.state['reusePrepared'] = self.reuse_prepared
        save(self.journal, self.state)
        self.tree, self.cache = STATE / "bundle", STATE / "downloads"
        secure_directory(self.cache)

    def run_command(self, args, env=None):
        with (STATE / "install.log").open("ab") as log:
            result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env, check=False)
        if result.returncode:
            raise InstallError("当前步骤未完成，诊断日志：" + str(STATE / 'install.log'))

    def step(self, name, label, action, replay_safe=False):
        phase = self.state["steps"].get(name)
        if phase == "complete":
            say("已完成：" + label)
            return
        if phase == "started" and not replay_safe:
            raise InstallError("上次“" + label + "”中断，已保留现场；请检查安装日志，不会自动重复系统变更。")
        print(label + "…", flush=True)
        self.state["steps"][name] = "started"
        save(self.journal, self.state)
        action()
        self.state["steps"][name] = "complete"
        save(self.journal, self.state)

    def bootstrap(self):
        body = {"hardware": early_inventory(self.identity, self.node_ip), "nodeIP": self.node_ip,
                "credential": self.state["credential"]}
        request = Request(self.server + "/v1/agent/bootstrap", data=json.dumps(body).encode(),
                          headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.state["invitation"]})
        try:
            with urlopen(request, context=self.tls, timeout=30) as response:
                metadata = json.loads(response.read(64 * 1024))
        except HTTPError as error:
            if error.code == 403:
                try:
                    reason = json.loads(error.read(4096)).get("reason")
                except (ValueError, AttributeError):
                    reason = None
                messages = {"InvitationExpired": "邀请码已过期，请输入管理员新生成的邀请码。",
                            "InvitationUsed": "邀请码已被其他机器使用，请申请新的单机邀请码。",
                            "ExistingHost": "管理端已登记这台机器，请管理员核对原有身份；本机状态已保留。",
                            "InvalidInvitation": "邀请码无效，请重新复制管理员提供的完整邀请码。"}
                failure = InstallError if reason == "ExistingHost" else InvitationError
                raise failure(messages.get(reason, "邀请码已过期或已被使用，请输入新邀请码。")) from None
            if error.code >= 500:
                raise InstallError("管理端暂时无法处理安装请求。已保留输入，请稍后重新执行同一安装命令。") from None
            raise InstallError("管理端尚未提供一键安装服务，请管理员更新 Agent 控制器。") from None
        if metadata.get("schema") != 1 or metadata.get("bundlePath") != "/v1/agent/installer-bundle":
            raise InstallError("管理端安装协议不兼容。")
        bundle_hash = self.state.get("bundleSHA256")
        if bundle_hash and bundle_hash != metadata["bundleSHA256"]:
            if any(name in self.state["steps"] for name in ["host", "node", "agent"]):
                original = self.cache / "installer.tar.gz"
                if original.is_file() and sha256(original) == bundle_hash:
                    say("管理端组件已更新，继续使用本次已校验的原安装组件。")
                    extract(original, self.tree, 4 * 1024**2)
                    return
                raise InstallError("安装期间管理端组件已变化，请保留现场并联系管理员。")
            self.state["steps"].pop("downloads", None)
        file = download(self.server + metadata["bundlePath"], self.cache / "installer.tar.gz",
                        metadata["bundleSHA256"], metadata["bundleSize"], self.tls, "安装配置")
        self.state["bundleSHA256"] = metadata["bundleSHA256"]
        save(self.journal, self.state)
        extract(file, self.tree, 4 * 1024**2)

    def dependencies(self):
        missing = [p for p in PACKAGES if subprocess.run(["dpkg-query", "-W", "-f=${db:Status-Status}", p],
                   capture_output=True).stdout.decode().strip() != "installed"]
        if not missing:
            return
        if "cloud-init" in missing:
            cloud = Path("/etc/cloud")
            secure_directory(cloud)
            if not (cloud / "cloud-init.disabled").exists():
                atomic(cloud / "cloud-init.disabled", b"", 0o644)
        self.run_command(["apt-get", "update", "-qq"])
        plan = subprocess.check_output(["apt-get", "-s", "--no-remove", "install", *missing], text=True)
        validate_apt_plan(plan)
        env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", NEEDRESTART_MODE="l")
        self.run_command(["apt-get", "-y", "--no-remove", "install", *missing], env)

    def runtimes(self):
        node = json.loads((self.tree / "config/node-artifacts.json").read_text())["assets"]["node-" + self.arch]
        native = json.loads((self.tree / "config/node-install-runtime.json").read_text())
        archive = download(node["url"], self.cache / ("node-" + self.arch + ".tar.gz"), node["sha256"], node["size"], label="节点运行时")
        extract(archive, STATE / "node", node["unpacked_size"] + 1024**2)
        if self.reuse_prepared:
            return
        secure_directory(RUNTIME)
        containerd = native["containerd"][self.arch]
        archive = download(containerd["url"], self.cache / ("containerd-" + self.arch + ".tar.gz"), containerd["sha256"], label="容器运行时")
        extract(archive, RUNTIME, 512 * 1024**2)
        spec = native["runc"][self.arch]
        runc = download(spec["url"], self.cache / ("runc-" + self.arch), spec["sha256"], label="容器执行组件")
        atomic(RUNTIME / "bin/runc", runc.read_bytes(), 0o755)

    def host_preparation(self):
        profile = self.tree / 'config/site-network.json'
        if profile.exists():
            manager = socket.gethostbyname(urlsplit(self.server).hostname)
            self.run_command(['python3', str(self.tree / 'scripts/node-network.py'), 'prepare',
                              '--profile', str(profile), '--manager-ip', manager])
        if self.reuse_prepared:
            return
        swaps = []
        for line in Path("/proc/swaps").read_text().splitlines()[1:]:
            fields = line.split()
            swaps.append({"path": fields[0], "type": fields[1], "used": int(fields[3])})
        if swaps:
            if any(d["type"] != "file" or d["used"] != 0 or Path(d["path"]).is_symlink() for d in swaps):
                raise InstallError("检测到正在使用或不支持的 swap，请先在本机处理后继续。")
            fstab = Path("/etc/fstab")
            original = fstab.read_text()
            paths = {d["path"] for d in swaps}
            found, lines = set(), []
            for line in original.splitlines(keepends=True):
                parts = line.split()
                if parts and not line.lstrip().startswith("#") and len(parts) > 2 and parts[2] == "swap":
                    if parts[0] not in paths or parts[0] in found:
                        raise InstallError("swap 与 fstab 不匹配，请先在本机核对。")
                    found.add(parts[0]); line = "# VXNIP: original retained in installer state\n# " + line
                lines.append(line)
            if found != paths:
                raise InstallError("swap 与 fstab 不匹配，请先在本机核对。")
            atomic(STATE / "fstab.before", original.encode())
            for item in swaps:
                self.run_command(["swapoff", item["path"]])
            atomic(fstab, "".join(lines).encode(), 0o644)
        self.run_command(["bash", str(self.tree / "scripts/prepare-nvke-baremetal-cloud-init.sh")])
        self.run_command(["modprobe", "openvswitch"])
        self.run_command(["modprobe", "br_netfilter"])
        atomic(Path("/etc/sysctl.d/90-vxnip-agent.conf"), b"net.ipv4.ip_forward=1\nnet.bridge.bridge-nf-call-iptables=1\n", 0o644)
        self.run_command(["sysctl", "-p", "/etc/sysctl.d/90-vxnip-agent.conf"])

    def node_command(self):
        env = dict(os.environ, VXNIP_PREPARE_AGENT="1", VXNIP_STANDALONE_AGENT="1",
                   VXNIP_CONTAINERD_BINARY=str(RUNTIME / "bin/containerd"),
                   PATH=str(RUNTIME / "bin") + ":/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
        args = ["bash", str(self.tree / "scripts/prepare-agent-node.sh"), "baremetal"]
        return args, env

    def prepare_node(self):
        args, env = self.node_command()
        self.run_command([*args, "--apply", str(STATE / "node/artifacts")], env)

    def verify_prepared(self):
        self.run_command(['python3', str(self.tree / 'scripts/verify-prepared-node.py'), str(STATE / 'node/artifacts')])

    def install_agent(self):
        secure_directory(STATE / "invitation")
        save(STATE / "invitation/config.json", {"endpoint": self.server, "nodeIP": self.node_ip,
             "machineID": self.identity, "credential": self.state["credential"], "invitation": self.state["invitation"]})
        atomic(STATE / "invitation/ca.crt", self.ca.encode())
        if CONFIG.exists():
            existing = json.loads(CONFIG.read_text())
            if existing.get("credential") != self.state["credential"] or existing.get("endpoint") != self.server:
                raise InstallError("已有另一份 Agent 配置，已保留原身份。")
            if existing.get("invitation"):
                existing["invitation"] = self.state["invitation"]
                save(CONFIG, existing)
            self.run_command(["systemctl", "enable", "--now", "vxnip-node-agent.service"])
        else:
            self.run_command(["bash", str(self.tree / "scripts/install-node-agent.sh"), str(STATE / "invitation")])

    def run(self):
        print("检测到 " + self.arch.upper() + "，将安装本机节点服务。", flush=True)
        self.bootstrap()
        self.step("dependencies", "准备软件依赖", self.dependencies, replay_safe=True)
        self.step("downloads", "下载并校验节点组件", self.runtimes, replay_safe=True)
        profile = self.tree / 'config/site-network.json'
        if 'host' not in self.state['steps'] and profile.exists():
            self.run_command(['python3', str(self.tree / 'scripts/node-network.py'), 'check',
                              '--profile', str(profile), '--manager-ip', socket.gethostbyname(urlsplit(self.server).hostname)])
        if self.reuse_prepared:
            self.verify_prepared()
        elif "node" not in self.state["steps"]:
            args, env = self.node_command()
            self.run_command([*args, "--check", str(STATE / "node/artifacts")], env)
        self.step("host", "准备节点网络和系统配置", self.host_preparation)
        if self.reuse_prepared:
            self.step('node', '核对并保留原独立运行时', self.verify_prepared, replay_safe=True)
        else:
            self.step("node", "启动独立节点运行时", self.prepare_node)
        self.step("agent", "安装并启动节点服务", self.install_agent, replay_safe=True)
        print("等待管理端接收报到…", flush=True)
        registered = wait_for_registration(self.server, timeout=120)
        if registered:
            print("安装完成，机器已主动报到：host-" + self.identity[:32], flush=True)
            print("管理员分配后会自动入群；服务已设置开机启动。", flush=True)
            self.state.pop("invitation", None)
            save(self.journal, self.state)
            return
        raise InstallError("组件已安装，暂未完成报到。请查看 journalctl -u vxnip-node-agent；网络恢复后服务会重试。")


def wait_for_registration(server, minimum_seen=0, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if CONFIG.exists():
            config = json.loads(CONFIG.read_text())
            if not config.get("invitation"):
                context = ssl.create_default_context(cafile=str(CONFIG.parent / "ca.crt"))
                request = Request(server + "/v1/agent/status?machineID=" + config["machineID"],
                                  headers={"Authorization": "Bearer " + config["credential"]})
                try:
                    with urlopen(request, context=context, timeout=8) as response:
                        status = json.loads(response.read(65536))
                    observed = status.get("observedAt")
                    seen = datetime.datetime.fromisoformat(observed.replace("Z", "+00:00")).timestamp() if observed else 0
                    if status.get("verified") and status.get("host") == "host-" + config["machineID"][:32] and seen >= minimum_seen:
                        return True
                except HTTPError as error:
                    if error.code == 403:
                        raise InstallError("管理端未认可本机身份。请管理员检查身份是否被撤销；原配置和分配已保留。") from None
                    if error.code == 404:
                        raise InstallError("管理端尚不支持在线状态检查，请管理员更新 Agent 网关；本机配置已保留。") from None
                except (OSError, URLError) as error:
                    if isinstance(error, ssl.SSLCertVerificationError) or isinstance(getattr(error, "reason", None), ssl.SSLCertVerificationError):
                        raise InstallError("管理端证书验证失败，请检查系统时间、访问地址和管理端证书；本机身份已保留。") from None
                    pass
        time.sleep(2)
    return False


def installed_node(server):
    config = json.loads(CONFIG.read_text())
    if endpoint(config.get("endpoint", ""))[0] != server or config.get("machineID") != machine_identity():
        raise InstallError("本机已有另一份管理端或机器身份配置，原状态已保留；请先核对原有分配。")
    active = subprocess.run(["systemctl", "is-active", "--quiet", "vxnip-node-agent.service"], check=False).returncode == 0
    minimum_seen = 0
    if not active:
        say("发现已安装的节点服务未运行，正在恢复启动…")
        minimum_seen = time.time() - 1
    subprocess.run(["systemctl", "enable", "--now", "vxnip-node-agent.service"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    say("正在核对本机服务和管理端报到状态…")
    if not wait_for_registration(server, minimum_seen):
        raise InstallError("节点服务已运行，暂未得到管理端的在线确认。请检查网络后重新执行同一命令；无需重新安装。")
    say("本机已安装且在线，无需重复安装。原机器身份和集群分配已保留。")


def terminal_available():
    try:
        descriptor = os.open("/dev/tty", os.O_RDWR)
        os.close(descriptor)
        return True
    except OSError:
        return False


def ask_server():
    while True:
        # A TTY is not seekable: Python's r+ BufferedRandom mode fails here.
        with open("/dev/tty", "w") as output:
            output.write("管理端地址（IP/域名，默认端口 19443）：\n> ")
            output.flush()
        with open("/dev/tty", "r") as source:
            value = source.readline()
        if not value:
            raise InstallError("未读取到管理端地址，请在终端内重新执行安装命令。")
        try:
            return endpoint(value)[0]
        except (InstallError, ValueError) as error:
            say(str(error))


def ask_invitation():
    while True:
        value = getpass.getpass("邀请码（输入隐藏）：").strip()
        try:
            secret, pin = invitation(value)
            return "vxnip1." + secret + "." + pin
        except InstallError as error:
            say(str(error))


def switch_manager(server=None, code=None):
    """Retire a released old connection before touching local credentials."""
    old = json.loads(CONFIG.read_text())
    if old.get('machineID') != machine_identity() or old.get('invitation'):
        raise InstallError('原连接身份或报到状态异常，原配置已保留。')
    preflight(check_space=False)
    saved_journal = STATE / 'journal.json'
    if saved_journal.exists():
        steps = json.loads(saved_journal.read_text()).get('steps', {})
        if any(steps.get(name) == 'started' for name in ('host', 'node')):
            raise InstallError('原安装存在未确认的系统变更，请先检查日志，未更换管理端。')
    # Validate the new manager's certificate before retiring a working identity.
    if server is not None:
        _, pin = invitation(code)
        _, host, port = endpoint(server)
        trust_manager(host, port, pin)
        save(STATE / 'reconnect.json', {'endpoint': server, 'code': code})
    context = ssl.create_default_context(cafile=str(CONFIG.parent / 'ca.crt'))
    request = Request(old['endpoint'].rstrip('/') + '/v1/agent/retire',
                      data=json.dumps({'machineID': old['machineID']}).encode(),
                      headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + old['credential']})
    try:
        with urlopen(request, context=context, timeout=20) as response:
            retired = json.loads(response.read(4096))
    except HTTPError as error:
        if error.code == 409:
            raise InstallError('旧管理端尚未释放本机分配或仍有任务。请先正常退出集群，再重复同一换绑命令；原配置已保留。') from None
        if error.code == 404:
            raise InstallError('旧管理端需要先更新到支持连接退役的版本；原配置已保留。') from None
        raise InstallError('旧管理端未确认身份退役，原配置已保留。') from None
    if retired != {'retired': True}:
        raise InstallError('旧管理端未返回明确的退役回执，原配置已保留。')
    subprocess.run(['systemctl', 'disable', '--now', 'vxnip-node-agent.service'], check=True)
    preflight(check_space=False)  # Check again after any old local task has stopped.
    receipts = AGENT_STATE
    if receipts.exists() and any('success' not in json.loads(p.read_text()) for p in receipts.glob('vxnip-task-*.json')):
        raise InstallError('本机仍有未确认的 Agent 操作回执，原身份已退役，请保留现场检查。')
    backup = RETIRED_STATE / (str(time.time_ns()) + '-' + old['machineID'][:12])
    secure_directory(backup)
    service = Path('/etc/systemd/system/vxnip-node-network.service')
    if service.exists():
        subprocess.run(['systemctl', 'disable', '--now', service.name], check=True, stdout=subprocess.DEVNULL)
    profile_file = CONFIG.parent / 'network.json'
    if profile_file.exists():
        profile = json.loads(profile_file.read_text())
        destination = str(ipaddress.IPv4Address(profile['controlPlaneIP'])) + '/32'
        routes = json.loads(subprocess.check_output(['ip', '-j', '-4', 'route', 'show', 'exact', destination]))
        if len(routes) == 1 and routes[0].get('gateway') == profile['managerIP']:
            subprocess.run(['ip', '-4', 'route', 'del', destination, 'via', profile['managerIP'], 'dev', routes[0]['dev']], check=True)
    if receipts.exists():
        receipts.rename(backup / 'receipts')
    names = ['journal.json', 'invitation']
    if server is None:
        names.append('reconnect.json')
    for name in names:
        path = STATE / name
        if path.exists():
            path.rename(backup / name)
    # Move the active connection last: a crash before this point can retry the
    # old server's idempotent retirement; afterwards no old journal remains.
    CONFIG.parent.rename(backup / 'connection')
    say('旧管理端已确认释放并退役身份。原配置已私下备份，将保留机器身份和已校验下载，接入新管理端。')


def select_state(requested=None, retiring=False):
    if requested:
        return requested
    candidates = STATE_CANDIDATES
    records = [p for p in candidates if (p / 'journal.json').exists() or (p / 'reconnect.json').exists()]
    if len(records) > 1:
        raise InstallError('发现多份安装记录，请用 --state-dir 指定原安装目录；原状态已保留。')
    if records:
        return records[0]
    if retiring or CONFIG.exists():
        return DEFAULT_STATE
    for target in candidates:
        if target.parent.is_dir() and shutil.disk_usage(target.parent).free >= 10 * 1024**3:
            return target
    raise InstallError('节点安装需要至少 10 GiB 可用空间；可使用 --state-dir 指定 root 管理的独立磁盘目录。')


def main():
    global STATE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server")
    parser.add_argument("--invite-file", type=Path)
    parser.add_argument("--node-ip", help=argparse.SUPPRESS)
    parser.add_argument('--switch-manager', action='store_true', help='After normal release, retire the old connection and enroll with a new manager')
    parser.add_argument('--retire', action='store_true', help='After normal release, retire and back up the current connection locally')
    parser.add_argument('--state-dir', type=Path)
    parser.add_argument('--reuse-prepared', action='store_true', help='Verify and preserve existing isolated VXNIP/GPU preparation after normal release')
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("请使用 sudo 运行安装命令。")
    os.umask(0o077)
    production_state = STATE == DEFAULT_STATE
    if production_state:
        STATE = select_state(args.state_dir, args.retire)
    secure_directory(STATE)
    lock_path = Path('/run/vxnip-installer.lock') if production_state else STATE / 'lock'
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InstallError("另一个安装进程仍在运行，请等待它结束。") from None
        if args.retire:
            if CONFIG.exists():
                switch_manager()
            else:
                say('本机没有活动的 Agent 连接，无需重复退役。')
            return
        saved = json.loads((STATE / "journal.json").read_text()) if (STATE / "journal.json").exists() else {}
        current = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
        reconnect = json.loads((STATE / 'reconnect.json').read_text()) if (STATE / 'reconnect.json').exists() else {}
        if reconnect and current and current.get('endpoint') != reconnect.get('endpoint') and not args.switch_manager:
            raise InstallError('上次管理端换绑尚未完成，请使用同一命令加 --switch-manager 继续；原配置和下载已保留。')
        switching = args.switch_manager and bool(current)
        server = args.server or (reconnect.get('endpoint') if args.switch_manager or not current else None) or (None if switching else current.get("endpoint") or saved.get("endpoint"))
        if server:
            canonical, _, _ = endpoint(server)
            if not args.server:
                say("继续已保存的管理端：" + canonical)
        elif terminal_available():
            canonical = ask_server()
        else:
            raise InstallError("请在终端内运行安装命令，或通过 --server 和 --invite-file 提供安装信息。")
        if CONFIG.exists():
            if endpoint(current.get("endpoint", ""))[0] != canonical:
                if not args.switch_manager:
                    raise InstallError("本机已连接另一管理端，请先正常退出，再使用 --switch-manager 换绑；原配置已保留。")
                if args.invite_file:
                    new_code = args.invite_file.read_text().strip()
                elif reconnect.get('endpoint') == canonical and reconnect.get('code'):
                    new_code = reconnect['code']
                elif terminal_available():
                    new_code = ask_invitation()
                else:
                    raise InstallError('换绑需要 --server 和 --invite-file，或在本机终端输入新管理端地址与邀请码。')
                switch_manager(canonical, new_code)
                current, saved = {}, {}
                reconnect = {'endpoint': canonical, 'code': new_code}
            if not current.get("invitation"):
                if CONFIG.exists():
                    installed_node(canonical)
                    (STATE / 'reconnect.json').unlink(missing_ok=True)
                    return
        preflight()
        if args.invite_file:
            code = args.invite_file.read_text().strip()
        elif reconnect.get('endpoint') == canonical and reconnect.get('code'):
            code = reconnect['code']
        elif saved.get("invitation") and saved.get("pin"):
            code = "vxnip1." + saved["invitation"] + "." + saved["pin"]
            say("已读取上次的邀请码和安装记录，将继续未完成的步骤。")
        elif terminal_available():
            code = ask_invitation()
        else:
            raise InstallError("请在终端输入邀请码，或通过 --invite-file 提供邀请码文件。")
        while True:
            try:
                Installer(canonical, code, args.node_ip, args.reuse_prepared).run()
                (STATE / 'reconnect.json').unlink(missing_ok=True)
                return
            except InvitationError as error:
                if args.invite_file or not terminal_available():
                    raise
                say(str(error))
                code = ask_invitation()


if __name__ == "__main__":
    try:
        main()
    except InstallError as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("安装已中断，下载进度和安装记录已保留。", file=sys.stderr)
        sys.exit(130)
    except socket.gaierror:
        print("无法解析管理端地址。请检查地址拼写和 DNS 后重试。", file=sys.stderr)
        sys.exit(1)
    except (ConnectionRefusedError, ConnectionResetError):
        print("管理端连接被拒绝或中断。请核对地址、端口和管理端服务后重试。", file=sys.stderr)
        sys.exit(1)
    except (TimeoutError, socket.timeout):
        print("连接管理端超时。请检查网络和管理端地址后重试；已有下载和安装记录会保留。", file=sys.stderr)
        sys.exit(1)
    except ssl.SSLCertVerificationError:
        print("管理端证书验证失败。请检查系统时间、访问地址和管理端证书。", file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        # No raw network exception: it may contain addresses or credentials.
        print("安装未完成（" + type(error).__name__ + "）。请保留 /var/lib/vxnip-installer 并检查安装日志。", file=sys.stderr)
        sys.exit(1)
