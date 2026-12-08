# R3 业务功能容器化目录（可复现打包与部署）

本目录集中维护 R3 三类动态业务功能（`identify`、`steer`、`video`）的独立容器化定义，每个功能一个子目录，做到**源码零侵入、参数集中管理、本地/集群一键复现**。

> 注：`assure`（原生保障）属于 5GC 控制面常驻适配器，不参与业务面按需扩缩容，暂保持 VM1 `host_worker` 运行。

功能源码位于 `services/cnf_functions/`，按 `identify/`、`steer/`、`video/`、`assure/` 和 `common/` 分组；本目录只维护容器入口、最小打包清单及构建／部署资产。三类镜像构建上下文不包含 Agent 源码。源码分离后的新构建会生成新的源码身份与功能 profile，既有镜像和不可变 host_worker release 保持原样，后续部署须按新身份登记，不能用新源码覆盖旧发布包。此次只做本地打包与离线验证，未重建或重新部署线上镜像。

## 目录结构

```text
infra/containers/
├── README.md                 # 本说明文档
├── build.py                  # 一键打包、Docker 构建、容器冒烟与离线 tar 导出脚本
├── identify/                 # 流量识别（traffic-identification）
│   ├── config.json           # 镜像名、端口、资源限额、最小源码文件清单
│   ├── Dockerfile            # 基于 local/python:3.12-slim，纯标准库无特权运行
│   ├── entrypoint.py         # 容器入口（0.0.0.0 绑定 + k8s_pod Downward API 元数据）
│   └── k8s-manifest.yaml     # Namespace(r3-functions) + Deployment + NodePort Service (30775)
├── steer/                    # 业务引导（business-steering）
│   ├── config.json           # 控制/数据双端口、CIDR 放行网段、源码清单
│   ├── Dockerfile            # 基于 local/python:3.12-slim，无特权运行
│   ├── entrypoint.py         # 容器入口（0.0.0.0 控制面 8777 + 数据面 18774）
│   └── k8s-manifest.yaml     # Deployment + NodePort Service (30777 / 30774)
└── video/                    # 边缘视频处理（edge-video-processing）
    ├── config.json           # 1 CPU / 512 MiB 配额、FFmpeg 静态运行时来源、源码清单
    ├── Dockerfile            # 基于 local/python:3.12-slim + 内置静态 ffmpeg/ffprobe
    ├── entrypoint.py         # 容器入口（0.0.0.0 控制面 8781 + 数据面 18782 + CIDR 网关准入）
    └── k8s-manifest.yaml     # Deployment（默认调度 ran-test）+ NodePort Service (30781 / 30782)
```

## 端口与命名空间规划（与现有 host_worker 零冲突）

| 功能 | 命名空间 | Deployment / Service | 容器端口 | NodePort | 镜像名 |
|---|---|---|---|---|---|
| `identify` | `r3-functions` | `r3-identify` | `8775` (control) | `30775` | `local/r3-identify:v1` |
| `steer` | `r3-functions` | `r3-steer` | `8777` (control), `18774` (data) | `30777`, `30774` | `local/r3-steer:v1` |
| `video` | `r3-functions` | `r3-video` | `8781` (control), `18782` (data) | `30781`, `30782` | `local/r3-video:v1` |

## 本地/集群复现步骤

### 1. 构建镜像并导出离线 tar 包（自动执行容器内 `/healthz` 冒烟）

```powershell
# 在 VM1 Docker 一键构建三个镜像并导出至 ~/.work/r3-containers/images/
.\agent\.venv\Scripts\python.exe infra\containers\build.py

# 若仅需在本地生成标准 Docker 构建上下文（供本机 Docker Desktop 构建）
.\agent\.venv\Scripts\python.exe infra\containers\build.py --stage-only
```

### 2. 导入镜像到 k3s 节点 containerd

```bash
# VM1 (lhm-virtual-machine)：导入 identify / steer / video
for img in r3-identify-v1.tar r3-steer-v1.tar r3-video-v1.tar; do
  sudo k3s ctr images import ~/.work/r3-containers/images/$img
done

# VM3 (ran-test)：复制并导入 video（以及可选的 identify/steer 供跨节点调度）
scp ~/.work/r3-containers/images/r3-*.tar lhm3@192.168.244.130:/tmp/
ssh lhm3@192.168.244.130 'for f in /tmp/r3-*-v1.tar; do sudo k3s ctr images import "$f"; done'
```

### 3. 部署到 k3s 集群并验证

```bash
KUBECONFIG=~/.kube/config kubectl apply -f infra/containers/identify/k8s-manifest.yaml
KUBECONFIG=~/.kube/config kubectl apply -f infra/containers/steer/k8s-manifest.yaml
KUBECONFIG=~/.kube/config kubectl apply -f infra/containers/video/k8s-manifest.yaml
KUBECONFIG=~/.kube/config kubectl -n r3-functions get pods,svc -o wide
```
