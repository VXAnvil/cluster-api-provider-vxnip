# VXNIP deploy target

[`init-nvke-management.sh`](https://github.com/VXAnvil/vxnip-utils/blob/main/scripts/init-nvke-management.sh) in vxnip-utils installs the NVKE management plane from this folder, which vxnip-utils fetches at a pinned provider commit. It runs NVKE's `controller/hack/ci/deploy-stack.sh` with `DEPLOY_TARGET=vxnip`, which installs each item in the order `nvke-deploy.yaml` lists.

The files come from `controller/deploy/capd-e2e` in [dsx-ai-factory/nvke](https://github.com/dsx-ai-factory/nvke) at the pinned commit `2f31480b360cbd7fc9d9db7a6ba274a8d0fd5049`. VXNIP runs neither the Cluster API Docker provider nor CAPNICo, so three items are left out: `capd-reboot-controller`, `capd-cwe-rbac` and `capnico-crds`. The NVKE controller's access to VXNIP's own resources comes from `config/rbac/nvke.yaml`. The copied files are unchanged except these four:

- `nvke-deploy.yaml` lists the items without those three.
- `spire-server-nodeport/spire-server-nodeport.yaml` serves SPIRE on NodePort 30441.
- `controller/release.yaml` applies `vxnip.yaml` after NVKE's overlay.
- `controller/vxnip.yaml` sets `cni.installAfterInit: true` and SPIRE server port 30441. It also turns off the controller's NiCo controllers and their RBAC (`controllers.nico.enabled`, `capi.rbac.nico`); with them on, the controller exits when the CAPNICo CRDs are missing. The initializer appends the profile image tag from the management bundle.

The `postgresql` and `controller` items read their charts from NVKE's `controller/deploy/charts` in the management bundle, through `chart.path: ../charts/...`.

When the NVKE pin moves, compare `controller/deploy/capd-e2e` at the new commit with this folder. Copy changed files over, keep the four changes above, and review any item added to or removed from NVKE's list.
