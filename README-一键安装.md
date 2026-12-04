# ThinkPad + GTX：自己下载、自己安装

这份 README 供你亲自验证新流程。先在 A 安装管理端和业务控制平面，再让 B 主动报到并自动入群。当前不接 C。

| 机器 | 地址 | 角色 |
| --- | --- | --- |
| A：ThinkPad | `10.0.0.52` | VXNIP/NVKE 管理端 + Docker 中的业务控制平面 CP |
| B：GTX | `10.0.0.28` | Worker，保留已有 GPU 驱动和独立运行时 |

旧集群已按你的授权清理，驱动、共享 Docker/containerd、缓存服务和其他容器保留。**新集群尚未安装，本次完整新装验收由你进行。**

## 1. 安装脚本从哪里获得

脚本来自你自己的仓库 [VXAnvil/cluster-api-provider-vxnip](https://github.com/VXAnvil/cluster-api-provider-vxnip)，当前使用开发分支 `codex/agent-enrollment`。

- A：[install-manager.sh](https://github.com/VXAnvil/cluster-api-provider-vxnip/blob/codex/agent-enrollment/install-manager.sh)
- B/C：[install-node.sh](https://github.com/VXAnvil/cluster-api-provider-vxnip/blob/codex/agent-enrollment/install-node.sh)

下面由你自己下载并保存文件，然后执行。此前清理时暂存的维护脚本不用参与新安装。

入口脚本由可读源码生成，不需要你在机器上检出仓库或编译：

- A 编排源码：[scripts/manager-install.py](https://github.com/VXAnvil/cluster-api-provider-vxnip/blob/codex/agent-enrollment/scripts/manager-install.py)
- B/C 安装源码：[scripts/node-install.py](https://github.com/VXAnvil/cluster-api-provider-vxnip/blob/codex/agent-enrollment/scripts/node-install.py)
- NVKE 运行包来自本仓库的固定版本 GitHub Releases，控制器来自本仓库的固定摘要 GHCR 镜像；新节点所需 containerd/runc 来自官方上游，并校验固定 SHA-256。

## 2. 在 A：下载脚本

在 **ThinkPad 本机终端**运行：

```bash
mkdir -p ~/vxnip-install
cd ~/vxnip-install

base=https://raw.githubusercontent.com/VXAnvil/cluster-api-provider-vxnip/codex/agent-enrollment
curl --proto '=https' --proto-redir '=https' -fL --retry 3 "$base/install-manager.sh" -o install-manager.sh
curl --proto '=https' --proto-redir '=https' -fL --retry 3 "$base/install-manager.sh.sha256" -o install-manager.sh.sha256
sha256sum -c install-manager.sh.sha256
```

应显示 `install-manager.sh: OK`。如果校验失败，停止并重新下载脚本和校验文件。开发分支会更新；需要冻结版本时，将 URL 中的分支名换成同一个完整提交 ID。

## 3. 在 A：运行一次安装

ThinkPad 保留了两个镜像缓存服务和四个停止的旧容器。下面的参数显式保护这些资源；安装器会核对它们的身份和状态。

```bash
sudo bash install-manager.sh --gpu-workers \
  --preserve-container registry-k8s-mirror \
  --preserve-container registry-mirror \
  --preserve-container homelab-ovs-wait-amd64-probe \
  --preserve-container homelab-amd64-r3-worker-inspection \
  --preserve-container homelab-amd64-r3-worker \
  --preserve-container homelab-amd64-native-worker
```

在没有这些保留容器的全新 A 上，基本命令是 `sudo bash install-manager.sh`。`--gpu-workers` 为已具备 NVIDIA/CDI 运行时的 GPU Worker 安装设备插件，不安装或升级显卡驱动。

A 会自动完成：

1. 检查 Ubuntu 24.04、地址、资源和现有状态。
2. 下载并校验对应架构的预制管理端运行包，准备依赖。
3. 创建独立管理集群，安装 NVKE、SPIRE、CAPI 和 Agent 控制器。
4. 在本机创建业务 CP 容器；通过本地 Docker API 安装 Agent 并主动报到。
5. 创建业务集群，准备 Worker 路由和 OVN 网络配置。
6. 启动邀请码绑定的 Worker 分配服务，显示管理端地址和 `worker-1` 邀请码。

默认只准备一个 Worker，适用于现在的 GTX。以后需要 B、C 两个 Worker时，可在新站点安装时使用 `--workers 2`。

标准档位需要 16 GiB 内存和 40 GiB 可用磁盘。安装器可根据资源选择轻量档位：至少 8 GiB 内存、14 GiB 可用磁盘，管理集群与 CP 分别限制在 4 GiB、3 GiB；已验证解压完成的下载归档会清理。轻量档位和整个新 A 入口目前仍待此次现场验收。

结束时预期看到：

```text
A 已就绪：管理端和业务 CP 正常。等待工作节点安装并主动报到。
管理端地址：https://10.0.0.52:19443
worker-1 邀请码：vxnip1.…
```

这时只有 A 的 CP 就绪，B 尚未安装，完整集群状态仍会显示未完成。

## 4. 在 B：自己下载节点脚本

在 **GTX 本机终端**运行：

```bash
mkdir -p ~/vxnip-install
cd ~/vxnip-install

base=https://raw.githubusercontent.com/VXAnvil/cluster-api-provider-vxnip/codex/agent-enrollment
curl --proto '=https' --proto-redir '=https' -fL --retry 3 "$base/install-node.sh" -o install-node.sh
curl --proto '=https' --proto-redir '=https' -fL --retry 3 "$base/install-node.sh.sha256" -o install-node.sh.sha256
sha256sum -c install-node.sh.sha256

sudo bash install-node.sh
```

安装器会询问两项：

```text
管理端地址：10.0.0.52
邀请码：复制 A 刚显示的 worker-1 邀请码
```

邀请码输入隐藏，未领取的邀请码有效期为 15 分钟。每台机器使用各自的邀请码。如果过期，在 A 运行 `sudo vxnip-manager invite worker-1` 获取新的未使用邀请码。

B 自动生成机器身份、验证管理端证书、准备依赖和运行时、安装本地 root Agent，然后通过 HTTPS 报到。GTX 已有经过只读校验的独立 GPU 运行时，安装器会再次验证并复用，不覆盖其存储和 GPU/CDI 配置。根分区空间不足时，缓存可自动放到 root 管理的 `/home/.vxnip-installer`。

网络中断后，重新运行同一条安装命令，会使用已保存的地址、邀请码和下载进度。若提示上一次系统变更未确认，先查看日志，不要删除状态目录来强行重试。

## 5. 回到 A：查看 B 自动入群

```bash
sudo vxnip-manager status
sudo vxnip-kubectl get nodes -o wide
sudo vxnip-kubectl get pods -A
sudo vxnip-kubectl get nodes \
  -o 'custom-columns=NODE:.metadata.name,GPU:.status.allocatable.nvidia\.com/gpu'
```

预期业务集群中有两个节点：一个 CP、一个 GTX Worker；两者均为 Ready，GTX 显示一张 GPU。没有 C。管理集群中的 Kind 节点属于另一套管理环境，不计入这两个业务节点。

`status` 中的 `ready` 只表示期望节点数量和 Node Ready 状态满足，还需要后续验证跨节点 Pod 通信、Service DNS/HTTP、出网、HostPort 和实际 GPU 调度，才能宣布完整验收通过。

## 6. 为什么整个安装和入退群不用 SSH

```text
A 本地安装器 ──本地 Docker API──> 管理集群与业务 CP

B 本地 Agent ──主动 HTTPS──> A 的 19443 端口
             <──领取固定的入群/退出任务
             ──本机执行并回传结果──>
```

A 不登录 B，不需要节点 SSH 私钥，也不需要普通账号的免密 sudo。首次执行安装时输入本机 sudo 密码，授权安装 root 服务；后续由该服务执行固定操作。

节点报到使用 HTTPS，但 Kubernetes/NVKE 和 Pod 网络仍需要正常互通。安装器准备本次站点所需的 CP 路由及范围受限的转发规则；它不是远程隧道产品。

本机终端也可以由你通过已有远程控制台打开，这与 Provider 是否依赖 SSH 控制节点是两件事。

## 7. 失败时查看哪里

A：

```bash
sudo vxnip-manager status
sudo tail -n 80 /var/lib/vxnip-manager/vxnip-site/install.log
sudo journalctl -u vxnip-manager-reconcile -n 80 --no-pager
sudo journalctl -u vxnip-nvke-vxnip-site-provider -n 80 --no-pager
```

B：

```bash
sudo journalctl -u vxnip-node-agent -n 80 --no-pager
sudo tail -n 80 /home/.vxnip-installer/install.log
```

以安装器实际提示的日志路径为准；空间充足的新节点默认使用 `/var/lib/vxnip-installer/install.log`。不要公开粘贴邀请码、Agent 配置、kubeconfig 或任务 Secret。

## 当前验证边界

旧集群清理和 GTX 预制运行时兼容性检查已实际执行。新安装器已做自动化回归；此前节点入口做过 Ubuntu 22.04/24.04 AMD64 全新安装测试。**新的 A 管理端＋CP＋GTX 自动入群完整链路，尚未现场验收通过，本次由你亲自验证。**
