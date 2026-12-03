#!/usr/bin/python3
"""Install an outbound VXNIP node using only a manager address and invite."""
import argparse
import fcntl
import getpass
import hashlib
import hmac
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
CONFIG = Path("/etc/vxnip-agent/config.json")
RUNTIME = Path("/opt/vxnip/runtime")
PACKAGES = ["ca-certificates", "curl", "iproute2", "iptables", "kmod", "openvswitch-switch",
            "conntrack", "socat", "ethtool", "nftables", "cloud-init"]


class InstallError(Exception):
    pass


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
    if "://" not in value:
        value = "https://" + value
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        raise InstallError("请输入 HTTPS 管理端地址，例如 https://10.0.0.52:19443")
    try:
        port = parsed.port or 443
    except ValueError:
        raise InstallError("管理端端口无效。") from None
    if not 1 <= port <= 65535:
        raise InstallError("管理端端口无效。")
    return value.rstrip("/"), parsed.hostname, port


def invitation(value):
    parts = value.strip().split(".")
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


def preflight(root=Path("/")):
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
        if shutil.disk_usage(STATE).free < 10 * 1024**3:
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


def download(url, target, expected, size=None, context=None):
    if urlsplit(url).scheme != "https":
        raise InstallError("下载地址必须使用 HTTPS。")
    if target.exists() and sha256(target) == expected:
        return target
    partial = target.with_suffix(target.suffix + ".partial")
    for attempt in range(4):
        offset = partial.stat().st_size if partial.exists() else 0
        if offset and size is not None and offset == size and sha256(partial) == expected:
            partial.replace(target)
            return target
        if size is not None and offset > size:
            partial.unlink()
            offset = 0
        request = Request(url, headers={"User-Agent": "VXNIP-node-installer/1"})
        if offset:
            request.add_header("Range", "bytes=" + str(offset) + "-")
        try:
            with urlopen(request, context=context, timeout=60) as response:
                if urlsplit(response.url).scheme != "https":
                    raise InstallError("下载被重定向到非 HTTPS 地址。")
                append = response.status == 206 and offset > 0
                if append and not response.headers.get("Content-Range", "").startswith("bytes " + str(offset) + "-"):
                    raise InstallError("下载续传范围不匹配。")
                received = offset if append else 0
                with partial.open("ab" if append else "wb") as output:
                    while True:
                        block = response.read(1024 * 1024)
                        if not block:
                            break
                        received += len(block)
                        if received > (size if size is not None else 256 * 1024**2):
                            raise InstallError("下载大小超过预期。")
                        output.write(block)
                    output.flush()
                    os.fsync(output.fileno())
            if (size is None or partial.stat().st_size == size) and sha256(partial) == expected:
                partial.replace(target)
                return target
            # Keep short transfers for resuming, discard a complete bad file.
            if size is None or partial.stat().st_size >= size:
                partial.unlink()
                raise InstallError("下载校验失败；未运行下载的组件，请重新执行安装命令。")
        except (OSError, HTTPError, URLError):
            if attempt == 3:
                raise InstallError("下载中断，已保留进度；网络恢复后重新执行安装命令。") from None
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
    def __init__(self, server, code, node_ip=None):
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
        save(self.journal, self.state)
        self.tree, self.cache = STATE / "bundle", STATE / "downloads"
        secure_directory(self.cache)

    def run_command(self, args, env=None):
        with (STATE / "install.log").open("ab") as log:
            result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env, check=False)
        if result.returncode:
            raise InstallError("当前步骤未完成，诊断日志：/var/lib/vxnip-installer/install.log")

    def step(self, name, label, action, replay_safe=False):
        phase = self.state["steps"].get(name)
        if phase == "complete":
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
                raise InstallError("邀请码已过期或已被另一台机器使用，请向管理员申请新邀请码。") from None
            raise InstallError("管理端尚未提供一键安装服务，请管理员更新 Agent 控制器。") from None
        if metadata.get("schema") != 1 or metadata.get("bundlePath") != "/v1/agent/installer-bundle":
            raise InstallError("管理端安装协议不兼容。")
        file = download(self.server + metadata["bundlePath"], self.cache / "installer.tar.gz",
                        metadata["bundleSHA256"], metadata["bundleSize"], self.tls)
        bundle_hash = self.state.get("bundleSHA256")
        if bundle_hash and bundle_hash != metadata["bundleSHA256"]:
            if any(name in self.state["steps"] for name in ["host", "node", "agent"]):
                raise InstallError("安装期间管理端组件已变化，请保留现场并联系管理员。")
            self.state["steps"].pop("downloads", None)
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
        archive = download(node["url"], self.cache / ("node-" + self.arch + ".tar.gz"), node["sha256"], node["size"])
        extract(archive, STATE / "node", node["unpacked_size"] + 1024**2)
        secure_directory(RUNTIME)
        containerd = native["containerd"][self.arch]
        archive = download(containerd["url"], self.cache / ("containerd-" + self.arch + ".tar.gz"), containerd["sha256"])
        extract(archive, RUNTIME, 512 * 1024**2)
        spec = native["runc"][self.arch]
        runc = download(spec["url"], self.cache / ("runc-" + self.arch), spec["sha256"])
        atomic(RUNTIME / "bin/runc", runc.read_bytes(), 0o755)

    def host_preparation(self):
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

    def prepare_node(self):
        env = dict(os.environ, VXNIP_PREPARE_AGENT="1", VXNIP_STANDALONE_AGENT="1",
                   VXNIP_CONTAINERD_BINARY=str(RUNTIME / "bin/containerd"),
                   PATH=str(RUNTIME / "bin") + ":/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
        args = ["bash", str(self.tree / "scripts/prepare-agent-node.sh"), "baremetal"]
        self.run_command([*args, "--check", str(STATE / "node/artifacts")], env)
        self.run_command([*args, "--apply", str(STATE / "node/artifacts")], env)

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
        self.step("host", "准备节点网络和系统配置", self.host_preparation)
        self.step("node", "启动独立节点运行时", self.prepare_node)
        self.step("agent", "安装并启动节点服务", self.install_agent, replay_safe=True)
        print("等待管理端接收报到…", flush=True)
        for _ in range(60):
            if CONFIG.exists() and not json.loads(CONFIG.read_text()).get("invitation"):
                print("安装完成，机器已主动报到：host-" + self.identity[:32], flush=True)
                print("管理员分配后会自动入群；服务已设置开机启动。", flush=True)
                self.state.pop("invitation", None)
                save(self.journal, self.state)
                return
            time.sleep(2)
        raise InstallError("组件已安装，暂未完成报到。请查看 journalctl -u vxnip-node-agent；网络恢复后服务会重试。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server")
    parser.add_argument("--invite-file", type=Path)
    parser.add_argument("--node-ip", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("请使用 sudo 运行安装命令。")
    os.umask(0o077)
    secure_directory(STATE)
    with (STATE / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InstallError("另一个安装进程仍在运行，请等待它结束。") from None
        with open("/dev/tty", "r+") if not args.server else open(os.devnull, "r+") as terminal:
            if args.server:
                server = args.server
            else:
                terminal.write("管理端地址：https://IP:19443\n> "); terminal.flush()
                server = terminal.readline().strip()
        canonical, _, _ = endpoint(server)
        if CONFIG.exists():
            current = json.loads(CONFIG.read_text())
            if current.get("endpoint") != canonical:
                raise InstallError("本机已连接另一管理端，请先正常退出，原配置已保留。")
            if not current.get("invitation"):
                print("本机已完成安装并报到，无需重复安装。")
                return
        preflight()
        if args.invite_file:
            code = args.invite_file.read_text().strip()
        else:
            code = getpass.getpass("邀请码（输入隐藏）：").strip()
        Installer(server, code, args.node_ip).run()


if __name__ == "__main__":
    try:
        main()
    except InstallError as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("安装已中断，下载进度和安装记录已保留。", file=sys.stderr)
        sys.exit(130)
    except Exception as error:
        # No raw network exception: it may contain addresses or credentials.
        print("安装未完成（" + type(error).__name__ + "）。请保留 /var/lib/vxnip-installer 并检查安装日志。", file=sys.stderr)
        sys.exit(1)
