# Problem Solve：free5GC 实验问题与解决记录

> 最后更新：2026-11-19
> 用途：持续记录项目中已实际遇到的问题、根因、完整解决流程、验证证据和复现方法。
> 安全约定：不记录虚拟机密码、SSH 私钥、WebUI 令牌或真实生产密钥。文中的 K、OPc、SUPI 均为封闭实验环境的测试数据。

## 案例索引

| 编号 | 日期 | 问题 | 结论 |
|---|---|---|---|
| PS-001 | 2026-10-05 | 在现有单 UE free5GC Compose 基线上新增第二个 UERANSIM UE | [已解决] 两个 UE 均完成注册、5G AKA 鉴权、PDU Session 和公网连通性验证 |
| PS-002 | 2026-10-05 | 双 PDU Session 中 `PSI[1]` 建立失败，而 `PSI[2]` 正常 | [已解决] 补齐 PCF 的 FlowRule 与 ChargingData 后，UE1、UE2 的两条会话均建立并经 UPF 访问公网 |
| PS-003 | 2026-10-06 | k3s/Helm 单 UPF 部署中 UPF、SMF 和 gNB 依次受阻 | [已解决] 放行 UPF sysctl、修正 SMF 拓扑、关闭非必需的 gNB 前置镜像检查；端到端业务通过 |
| PS-004 | 2026-10-06 | 第二台空白 VM 的 `gtp5g` 编译失败与 k3s 镜像长时间拉取 | [已解决] 补齐匹配内核的 GCC 12，校验后导入同版本镜像缓存；第二台业务端到端通过 |
| PS-005 | 2026-10-07 | VM 重启后 Tailscale 在线但 SSH 与 VS Code Remote-SSH 超时 | [已解决] 重启 `tailscaled` 后普通数据面和 SSH 恢复；VS Code 重新建立 Remote-SSH 会话 |
| PS-007 | 2026-10-15 | CNF 首轮代理验收受镜像显示名、DNS 搜索域、临时目录与日志缓冲阻断 | [已解决，M1 范围] 修正采集和受控配置，`probe-06` 通过；失败轮次保留 |
| PS-008 | 2026-10-15 | M2 固定字节数短会话接收统计不完整 | [已规避，原模式归档] 定时 v4 完成两类各 20/20；原结束语义原因未证明，失败轮次不回填 |
| PS-009 | 2026-10-22 | UE 隧道和注册状态仍存在，但实际业务不通 | [本次已恢复] gNB 报信号丢失与旧上下文冲突；受控恢复 gNB/两个 UE 后重新验收，网站保留失败记录 |
| PS-010 §6 | 2026-11-02 | 收尾丢包被旧验收器误判、节点主机直连也丢包 | [当前已修复并回归] 精确解析统计；PCnet32 RX/TX 调为 512。历史误判重分类，维护前后起点分开，长期稳定性未验收 |
| PS-014 | 2026-11-17 | 组合代理重启后初始化无法覆盖 root 所有的旧 LDS 文件 | [已修复并回归] 原子替换初始化文件，两次重放及独立业务回归通过 |
| PS-010 §8 | 2026-11-19 | 清理前再次出现注册会话保留、隧道探针全部丢包 | [已恢复并回归] 受控重建两 UE 后业务恢复，后续事务与恢复审计通过，本次触发原因继续跟踪 |

---

# PS-001：新增第二个 UERANSIM UE，并完成注册与鉴权

## 1. 目标与验收标准

在现有 free5GC Docker Compose 单机基线上新增第二名独立用户，不停止核心网 NF，并满足：

1. UE1 和 UE2 使用不同的 SUPI、K、OPc 和设备标识；
2. UE2 能通过现有 UERANSIM gNB 接入 AMF；
3. UE2 完成 5G AKA 鉴权和 NAS 安全模式；
4. UE2 收到 `Registration Accept`；
5. UE2 建立 PDU Session 并得到独立地址；
6. UE1 仍然可用；
7. 两个 UE 均能通过各自的 `uesimtun0` 经 UPF 访问公网。

## 2. 实验环境与路径

| 项目 | 本次使用值 |
|---|---|
| 远程工作目录 | `/home/lhm/free5gc-lab/free5gc-compose` |
| free5GC 编排版本 | free5gc-compose `v4.2.2` |
| NF 镜像版本 | `v4.2.1`（官方 Compose v4.2.2 的实际固定值） |
| UERANSIM | `v3.3.0` |
| gtp5g | `v0.9.5` |
| Docker 网络 | `free5gc-compose_privnet` |
| PLMN | MCC `208`、MNC `93`，即 `20893` |
| 成功使用的切片 | SST `1`、SD `112233` |
| DNN | `internet` |

相关文件：

```text
config/gnbcfg.yaml       # gNB 配置
config/uecfg.yaml        # UE1 配置
config/uecfg2.yaml       # 本次新增的 UE2 配置
```

## 3. 最终实现结构

```text
UE1 nr-ue 进程（位于 ueransim 容器）
                     \
                      → 同一个 UERANSIM gNB → AMF → AUSF → UDM → UDR/MongoDB
                     /                           ↓
UE2 独立容器（ue2）                               SMF → UPF → Internet
```

当前采用的是最简实验实现：

- `ueransim` 容器运行 gNB，同时后台运行 UE1；
- `ue2` 是独立 Docker 容器；
- 两个 UE 位于不同网络命名空间，因此都可以拥有名为 `uesimtun0` 的接口，不会冲突；
- UE2 不是当前 Compose 文件中的正式服务，属于手工创建的实验容器；长期方案应把每个 UE 写成 Compose 服务。

## 4. 两名用户的实验身份

| 字段 | UE1 | UE2 |
|---|---|---|
| SUPI | `imsi-208930000000001` | `imsi-208930000000002` |
| IMEI | `356938035643803` | `356938035643804` |
| IMEISV | `4370816125816151` | `4370816125816152` |
| K | `8baf473f2f8fd09487cccbd7097c6862` | `465b5ce8b199b49faa5f0a2ee238a6bc` |
| OP 类型 | `OPC` | `OPC` |
| OPc | `8e27b6af0e692e750f32667a3b14605d` | `e8ed289deba952e4283b54e88e6183ca` |
| AMF | `8000` | `8000` |

这些值仅用于本地实验。真实网络中，每个用户的长期鉴权密钥必须独立生成、受控保存，不能提交到公共仓库。

## 5. 完整实现流程

### 5.1 创建 UE2 配置

从已经验证过的 UE1 配置复制：

```bash
cd ~/free5gc-lab/free5gc-compose
cp config/uecfg.yaml config/uecfg2.yaml
```

在 `config/uecfg2.yaml` 中至少修改：

```yaml
supi: "imsi-208930000000002"
mcc: "208"
mnc: "93"
key: "465b5ce8b199b49faa5f0a2ee238a6bc"
op: "e8ed289deba952e4283b54e88e6183ca"
opType: "OPC"
amf: "8000"
imei: "356938035643804"
imeiSv: "4370816125816152"
```

保留与 UE1 相同的 PLMN、切片、DNN 和 gNB 搜索列表。当前列表包含：

```yaml
gnbSearchList:
  - 127.0.0.1
  - gnb.free5gc.org
```

UE2 在独立容器中无法使用 `127.0.0.1` 访问另一个容器中的 gNB，但可通过 Docker DNS 名称 `gnb.free5gc.org` 访问。

### 5.2 允许独立 UE 容器连接 gNB

原配置为：

```yaml
linkIp: 127.0.0.1
```

这只允许 gNB 容器内部的 UE 进程连接模拟无线链路。按 free5gc-compose 官方说明改为：

```yaml
linkIp: gnb.free5gc.org
ngapIp: gnb.free5gc.org
gtpIp: gnb.free5gc.org
```

三个地址分别服务于：

- `linkIp`：UERANSIM 自己的 UE-gNB 模拟无线链路；
- `ngapIp`：gNB 到 AMF 的 N2/NGAP 接口；
- `gtpIp`：gNB 到 UPF 的 N3/GTP-U 接口。

修改配置后必须重建 gNB 容器，因为运行中的 `nr-gnb` 不会自动重新加载配置：

```bash
cd ~/free5gc-lab/free5gc-compose
docker compose up -d --force-recreate ueransim
```

验证：

```bash
docker logs --tail 30 ueransim
```

应看到：

```text
SCTP connection established
NG Setup procedure is successful
```

### 5.3 在核心网创建完整的 UE2 订阅

核心网中的订阅身份必须与 `uecfg2.yaml` 完全一致。注册和鉴权涉及：

```text
UE2 → gNB → AMF → AUSF → UDM → UDR → MongoDB
```

本次通过 WebUI API 创建，接口为：

```text
POST /api/subscriber/imsi-208930000000002/20893
```

请求需要运行时取得 WebUI Token，不能把 Token 写入文档或仓库。完整请求对象使用与当前 WebUI 版本严格匹配的官方 Postman 样例：

```text
/home/lhm/free5gc-lab/webconsole-v1.4.4/
free5gc-Webconsole.postman_collection.json
```

不要只提交 SUPI、K 和 OPc。一个可正常完成注册和 PDU Session 的订阅至少应完整包含：

```text
AuthenticationSubscription
AccessAndMobilitySubscriptionData
SessionManagementSubscriptionData
SmfSelectionSubscriptionData
AmPolicyData
SmPolicyData
```

本次 UE2 的关键鉴权字段为：

```json
{
  "ueId": "imsi-208930000000002",
  "plmnID": "20893",
  "AuthenticationSubscription": {
    "authenticationManagementField": "8000",
    "authenticationMethod": "5G_AKA",
    "sequenceNumber": "000000000023",
    "permanentKey": {
      "encryptionAlgorithm": 0,
      "encryptionKey": 0,
      "permanentKeyValue": "465b5ce8b199b49faa5f0a2ee238a6bc"
    },
    "milenage": {
      "op": {
        "encryptionAlgorithm": 0,
        "encryptionKey": 0,
        "opValue": ""
      }
    },
    "opc": {
      "encryptionAlgorithm": 0,
      "encryptionKey": 0,
      "opcValue": "e8ed289deba952e4283b54e88e6183ca"
    }
  }
}
```

同时设置非空 GPSI，例如：

```json
"gpsis": ["msisdn-0900000002"]
```

创建成功返回：

```text
HTTP 201 Created
```

更新已存在的完整订阅成功返回：

```text
HTTP 204 No Content
```

回读时不能只检查 HTTP 状态码，必须检查：

- `AuthenticationSubscription.permanentKey.permanentKeyValue`；
- `AuthenticationSubscription.opc.opcValue`；
- `AccessAndMobilitySubscriptionData.nssai.defaultSingleNssais` 非空；
- `SmfSelectionSubscriptionData.subscribedSnssaiInfos` 非空；
- DNN、SST、SD 与 UE/SMF 配置一致。

### 5.4 恢复并验证 UE1

gNB 容器被重建后，原来运行在其中的 UE1 进程会消失，需要重新启动：

```bash
docker exec -d ueransim sh -c \
  'exec ./nr-ue -c ./config/uecfg.yaml > /tmp/ue1.log 2>&1'
```

检查 UE1：

```bash
docker exec ueransim grep -E \
  'Authentication Request|Security Mode|Registration accept|Initial Registration is successful|PDU Session establishment is successful|TUN interface' \
  /tmp/ue1.log
```

### 5.5 启动独立 UE2 容器

```bash
docker run -d \
  --name ue2 \
  --network free5gc-compose_privnet \
  --cap-add NET_ADMIN \
  --device /dev/net/tun \
  -v /home/lhm/free5gc-lab/free5gc-compose/config/uecfg2.yaml:/ueransim/config/uecfg2.yaml:ro \
  free5gc/ueransim:latest \
  ./nr-ue -c ./config/uecfg2.yaml
```

参数含义：

| 参数 | 作用 |
|---|---|
| `--network free5gc-compose_privnet` | 让 UE2 能通过 Docker DNS 找到 `gnb.free5gc.org` |
| `--cap-add NET_ADMIN` | 允许 UERANSIM 配置路由和 TUN 接口 |
| `--device /dev/net/tun` | 把宿主机 TUN 设备提供给容器 |
| `-v ...:ro` | 以只读方式挂载 UE2 配置 |
| `./nr-ue -c ...` | 启动 UE2 模拟进程 |

### 5.6 验证注册、鉴权和 PDU Session

```bash
docker logs ue2
```

关键成功标志及其含义：

```text
Authentication Request received
# AMF 已经通过 AUSF/UDM/UDR 获取鉴权向量并向 UE 发起 5G AKA

Security Mode Command received
# 鉴权通过，开始建立 NAS 安全上下文

Registration accept received
Initial Registration is successful
# 核心网注册完成

PDU Session establishment is successful
# SMF/UPF 会话建立成功

TUN interface[uesimtun0, 10.61.0.8] is up
# UE2 获得会话地址并创建用户面接口
```

查看接口：

```bash
docker exec ue2 ip -br addr show uesimtun0
```

验证用户面：

```bash
docker exec ue2 ping -I uesimtun0 -c 3 1.1.1.1
```

绑定 `uesimtun0` 非常重要。否则 Ping 可能直接使用容器的普通 `eth0`，无法证明流量经过 gNB、GTP-U 和 UPF。

## 6. 本次遇到的问题、根因与解决过程

### 问题 1：独立 UE2 无法使用 gNB 的 `127.0.0.1`

**现象**

原来的 UE1 与 gNB 位于同一个容器，`linkIp: 127.0.0.1` 可以工作。但 UE2 位于独立容器，容器内的 `127.0.0.1` 只代表 UE2 自己。

**根因**

容器拥有独立网络命名空间，不同容器不能通过回环地址互访。

**解决**

将 `config/gnbcfg.yaml` 中的 `linkIp` 改为 Docker DNS 名称 `gnb.free5gc.org`，然后重建 gNB 容器。

### 问题 2：查询不存在的订阅者返回 `200 + 空骨架`

**现象**

调用：

```text
GET /api/subscriber/imsi-208930000000002/20893
```

即使底层订阅不存在，WebUI 仍可能返回 HTTP `200`，并填充 URL 中的 `ueId`、`plmnID`，但鉴权字段为空。

**错误判断**

如果只检查 HTTP 200，会误以为用户已存在。

**正确判断**

必须进一步检查 K、OPc、NSSAI 和 SMF 选择信息是否实际存在。

### 问题 3：从不完整订阅对象复制 UE2，导致两名用户数据不全

**现象**

最初直接读取 UE1 聚合对象并复制为 UE2。该对象当时已经缺少部分底层订阅记录，因此 UE2 虽然创建成功，但不是完整订阅模板。

**根因**

WebUI 的聚合 GET 返回值不能保证每个底层 UDR 集合都完整存在。复制“当前对象”会把缺失状态一并复制。

**解决**

改用与 WebUI `v1.4.4` 完全匹配的官方 Postman 完整样例，分别补齐 UE1 和 UE2：

- 鉴权订阅；
- 接入与移动性订阅；
- 会话管理订阅；
- SMF 选择订阅；
- AM/SM 策略；
- GPSI、切片和 DNN。

### 问题 4：UE 显示 `Initial Registration failed [CONGESTION]`

**UE 侧现象**

```text
Initial Registration failed [CONGESTION]
```

**AMF 真实错误**

```text
Nausf_UEAU Authenticate Request Error: 500, Internal Server Error
Authentication procedure failed
```

**UDM/UDR 真实错误**

```text
Error on QueryAuthSubsData: 404, Not Found
QueryAuthSubsDataProcedure err: Data not found
```

**结论**

`CONGESTION` 在这里不是 CPU、内存或链路拥塞，而是 AMF 对内部鉴权失败映射出的通用 NAS 拒绝原因。排错不能停留在 UE 日志，必须沿：

```text
UE → AMF → AUSF → UDM → UDR
```

逐层查看日志。

**解决**

通过 WebUI API 补齐 `AuthenticationSubscription`，并确保 K、OPc 与 UERANSIM 配置一致。

### 问题 5：鉴权成功，但收不到 `Registration Accept`

**UE 侧现象**

```text
Authentication Request received
Security Mode Command received
NAS timer[3510] expired
```

**AMF 真实错误**

```text
SDM_Get Slice Selection Subscription Data Failed
Status:500 Cause:SYSTEM_FAILURE
AMF can not select an target AMF by NRF
```

**根因**

鉴权订阅已经恢复，但切片选择订阅仍缺失。AMF 在完成安全模式后无法获取完整 NSSAI 数据，因此不能完成初始注册。

**解决**

不能只修复 K 和 OPc；必须用完整模板恢复：

```text
AccessAndMobilitySubscriptionData.nssai
SmfSelectionSubscriptionData.subscribedSnssaiInfos
SessionManagementSubscriptionData
```

### 问题 6：WebUI 更新接口返回 500，并出现反射 Panic

**日志**

```text
panic: reflect: call of reflect.Value.Len on zero Value
WebUI.getMsisdn
PUT /api/subscriber/... → 500
```

**根因**

WebUI `v1.4.4` 的更新逻辑会读取 GPSI/MSISDN；当 `gpsis` 为空或字段缺失时，代码对无效反射值调用 `Len()`，触发 Panic。

**解决**

提交 PUT 前保证：

```json
"AccessAndMobilitySubscriptionData": {
  "gpsis": ["msisdn-0900000001"]
}
```

UE2 使用不同值，例如 `msisdn-0900000002`。

### 问题 7：修复数据后 UE 没有立刻恢复

**现象**

UE 连续注册失败后进入 NAS 定时器和退避流程，修复数据库后不一定马上重试。

**解决**

停止并重新启动对应 `nr-ue` 进程，从干净状态重新执行注册：

```bash
docker exec ueransim pkill -f './nr-ue' || true
docker exec -d ueransim sh -c \
  'exec ./nr-ue -c ./config/uecfg.yaml > /tmp/ue1.log 2>&1'
```

UE2 可使用：

```bash
docker restart ue2
```

## 7. 最终验证结果

| 用户 | SUPI | 本次分配地址 | 注册 | 鉴权 | PDU Session | 公网 Ping |
|---|---|---:|---|---|---|---|
| UE1 | `imsi-208930000000001` | `10.61.0.7` | 成功 | 成功 | 成功 | 3/3，0% 丢包 |
| UE2 | `imsi-208930000000002` | `10.61.0.8` | 成功 | 成功 | 成功 | 3/3，0% 丢包 |

UE1 关键日志：

```text
Authentication Request received
Received SQN [000000000048]
Security Mode Command received
Registration accept received
Initial Registration is successful
PDU Session establishment is successful PSI[2]
TUN interface[uesimtun0, 10.61.0.7] is up
```

UE2 关键日志：

```text
Authentication Request received
Received SQN [000000000023]
Security Mode Command received
Registration accept received
Initial Registration is successful
PDU Session establishment is successful PSI[2]
TUN interface[uesimtun0, 10.61.0.8] is up
```

数据面验证：

```text
UE1 → 1.1.1.1：3 transmitted, 3 received, 0% packet loss
UE2 → 1.1.1.1：3 transmitted, 3 received, 0% packet loss
```

IP 地址由 SMF/UPF 动态分配，`10.61.0.7` 和 `10.61.0.8` 只是本次结果，不能作为固定地址写入自动化逻辑。

## 8. 日常检查命令

```bash
# 容器状态
docker ps --filter name=ueransim --filter name=ue2

# UE1 进程与接口
docker exec ueransim pgrep -af './nr-ue'
docker exec ueransim ip -br addr show uesimtun0
docker exec ueransim tail -n 100 /tmp/ue1.log

# UE2 状态、接口与日志
docker logs --tail 100 ue2
docker exec ue2 ip -br addr show uesimtun0

# 分别验证用户面，必须绑定 TUN 接口
docker exec ueransim ping -I uesimtun0 -c 3 1.1.1.1
docker exec ue2 ping -I uesimtun0 -c 3 1.1.1.1

# 查看核心网相关日志
docker logs --tail 100 amf
docker logs --tail 100 ausf
docker logs --tail 100 udm
docker logs --tail 100 udr
docker logs --tail 100 smf
docker logs --tail 100 upf
```

## 9. 停止、重启与清理

停止或重启 UE2：

```bash
docker stop ue2
docker start ue2
```

当前 UE2 不是 Compose 正式服务。执行整套环境的 `docker compose down` 前，先移除 UE2，否则 Compose 网络可能因仍有活动端点而无法删除：

```bash
docker stop ue2
docker rm ue2

cd ~/free5gc-lab/free5gc-compose
docker compose down
```

不要随意执行：

```bash
docker compose down -v
```

`-v` 会删除 MongoDB 命名卷，已创建的订阅者也会丢失。

## 10. 本次沉淀出的通用排错顺序

新增 UE 失败时，按以下顺序排查：

```text
1. 配置层：SUPI、K、OPc、PLMN、SST、SD、DNN 是否一致
2. 接入层：UE 是否发现小区，RRC 是否建立
3. NGAP 层：gNB 是否已向 AMF 完成 NG Setup
4. 鉴权层：AMF → AUSF → UDM → UDR 是否成功
5. 订阅层：鉴权、NSSAI、SMF 选择、DNN 数据是否完整
6. 注册层：是否收到 Security Mode Command 和 Registration Accept
7. 会话层：是否收到 PDU Session Establishment Accept
8. 用户面：是否创建 TUN，绑定 TUN 的 Ping 是否成功
```

不要只看 UE 最后一条错误。`CONGESTION`、超时等终端现象可能只是核心网内部 404/500 的外层表现。

## 11. 后续改进

- [待实现] 将 UE1 和 UE2 都改为正式 Compose 服务，避免手工 `docker run`；
- [待实现] 编写幂等的订阅者创建工具，不能把 HTTP 200 直接解释为“用户存在”；
- [待实现] 工具应校验完整订阅结构，而不只是 SUPI/K/OPc；
- [待实现] 增加优雅注销和会话释放，避免 UPF 遗留旧 PDR/FAR/QER；
- [待验证] 扩展到更多并发 UE，记录注册成功率、会话建立时间和用户面吞吐量；
- [待验证] 将同样的用户目录和验证方法迁移到 Helm/Kubernetes 环境。

---

# PS-002：双 PDU Session 的 `PSI[1]` 因 PCF 策略数据不完整而失败

## 1. 目标与验收标准

让 UE1、UE2 均能同时建立两条 PDU Session，并证明两条会话都实际经过
gNB 与 UPF 访问外部网络：

| 会话 | 切片 | 预期结果 |
|---|---|---|
| `PSI[1]` | SST `1`、SD `010203` | 建立成功，创建独立 TUN 接口，可 Ping `1.1.1.1` |
| `PSI[2]` | SST `1`、SD `112233` | 建立成功，创建独立 TUN 接口，可 Ping `1.1.1.1` |

`PSI`（PDU Session Identity）只是 UE 对一条 PDU Session 的本地编号；它不是
额外的 NF，也不等同于切片编号。本实验中，两条 `sessions` 配置按顺序获得
`PSI[1]`、`PSI[2]`。

## 2. 环境与相关数据

| 项目 | 使用值 |
|---|---|
| 编排环境 | PS-001 的单机 free5GC Compose 基线 |
| PCF 镜像 / 源码版本 | `free5gc/pcf:v4.2.1` / `pcf v1.4.1` |
| 策略数据数据库 | `free5gc.policyData`（MongoDB） |
| UE | UE1：`imsi-208930000000001`；UE2：`imsi-208930000000002` |
| 失败会话 | `PSI[1]`，`1-010203`，DNN `internet` |
| 正常会话 | `PSI[2]`，`1-112233`，DNN `internet` |

本案例处理的是**注册已经成功之后**的 SM 策略与会话建立故障。不能因为
`Registration Accept` 已出现，便推断所有 PDU Session 都已可用。

## 3. 现象与错误路径

两个 UE 都完成了注册与鉴权；`PSI[2]` 正常获得 `uesimtun0`。但两台 UE 的
`PSI[1]` 均反复超时重传，收不到 `PDU Session Establishment Accept`。

排查路径如下：

```text
UE 的 PSI[1] 重传/超时
→ AMF/SMF 向 PCF 请求 SM Policy
→ PCF 的 /npcf-smpolicycontrol/v1/sm-policies 返回 HTTP 500
→ SMF 无法完成 PSI[1] 建立
```

因此问题不在 UE、gNB、SCTP 或 UPF 数据面，而在该切片/DNN 对应的 PCF 订阅策略。

## 4. 根因

同一会话的策略记录存在三个连续缺陷。前一个修复后，才会暴露下一个：

1. `flowRule` 缺少 `precedence`。PCF `smpolicy.go` 读取
   `flowRule["precedence"].(float64)`，缺失时发生：

   ```text
   interface conversion: interface {} is nil, not float64
   ```

2. 原 `filter` 为：

   ```text
   permit out 17 from 192.168.0.0/24 8000 to 60.60.0.0/24
   ```

   该格式不符合当前 PCF/WebUI 模板所使用的 CIDR 形式。只补 `precedence` 后，
   PCF 又出现：

   ```text
   index out of range [1] with length 1
   ```

3. 没有与该 FlowRule 精确匹配的 `chargingData`。PCF 按
   `ueId + snssai + dnn + filter` 查找；查不到仍读取
   `chargingMethod`，触发：

   ```text
   interface conversion: interface {} is nil, not string
   ```

第 3 点反映了 `pcf v1.4.1` 的空值保护不足；但更直接的配置问题是本实验订阅者的
策略数据确实不完整。

## 5. 最小修复流程

> 风险说明：本次不再通过 WebUI 删除后重建订阅者。该版本 WebUI 曾对空 `gpsis`
> 触发 Panic，且 PUT/PATCH 可能重写其他订阅数据。修复只更新两个 UE 的目标切片、
> DNN 的目标策略字段；操作前必须先导出对应 MongoDB 文档。

### 5.1 备份并确认目标记录

目标集合为：

```text
free5gc.policyData.ues.flowRule
free5gc.policyData.ues.chargingData
```

仅选择以下条件的记录：UE1 或 UE2、`snssai: "01010203"`（SST 1 / SD 010203 的
内部编码）、`dnn: "internet"`。不要对其他切片或其他 UE 批量覆盖。

### 5.2 补齐 FlowRule

对两名 UE 的 `1-010203 / internet` FlowRule 写入以下受当前版本支持的最小字段：

```json
{
  "filter": "1.1.1.1/32",
  "precedence": 128,
  "qosRef": 0
}
```

并确认同一切片/DNN 已有对应的 QoS Flow：

```json
{
  "snssai": "01010203",
  "dnn": "internet",
  "qosRef": 0,
  "5qi": 5,
  "mbrUL": "200 Mbps",
  "mbrDL": "100 Mbps"
}
```

### 5.3 新增精确匹配的 ChargingData

为 UE1、UE2 各增加一条 Flow-level 计费策略；其中 `filter` 必须与 FlowRule 完全相同：

```json
{
  "snssai": "01010203",
  "dnn": "internet",
  "qosRef": 0,
  "filter": "1.1.1.1/32",
  "chargingMethod": "Offline",
  "quota": "0",
  "unitCost": "1"
}
```

### 5.4 重新发起会话

策略数据修复后，已超时的 UE 不一定自动立即重试。重启对应 UE 进程或容器，
让其从干净状态重新注册并建立两条 Session；无需删除用户或重建核心网。

## 6. 验证结果

PCF 的关键接口由失败变为：

```text
POST /npcf-smpolicycontrol/v1/sm-policies → 201 Created
```

最终验证：

| UE | `PSI[2]` | `PSI[1]` | 用户面验证 |
|---|---|---|---|
| UE1 | `uesimtun0`，`10.61.0.1` | `uesimtun1`，`10.60.2.21` | 两接口 Ping `1.1.1.1` 均 `3/3` 成功 |
| UE2 | `uesimtun0`，`10.61.0.2` | `uesimtun1`，`10.60.2.20` | 两接口 Ping `1.1.1.1` 均 `3/3` 成功 |

每条会话都必须绑定自己的 TUN 接口验证，例如：

```bash
# UE1 的两个 PDU Session
docker exec ueransim ping -I uesimtun0 -c 3 1.1.1.1
docker exec ueransim ping -I uesimtun1 -c 3 1.1.1.1

# UE2 的两个 PDU Session
docker exec ue2 ping -I uesimtun0 -c 3 1.1.1.1
docker exec ue2 ping -I uesimtun1 -c 3 1.1.1.1
```

这证明的用户面路径是：

```text
UE 的指定 uesimtunX → gNB → UPF → 外网 1.1.1.1
```

## 7. 复用的排错原则与启动注意事项

1. 区分层次：注册成功只说明 UE 已接入控制面；每个 `PSI` 都必须独立看到
   `PDU Session Establishment Accept`、独立 TUN 接口和绑定接口的连通性。
2. 看完整链路：PDU Session 建立失败时，先查 SMF/PCF 的 HTTP 错误和 PCF 日志，
   不要只在 UE 侧反复重启。
3. 策略数据必须一致：FlowRule、QoS Flow 和 ChargingData 的
   `snssai`、`dnn`、`qosRef`、`filter` 应能够精确关联。
4. 谨慎修改数据：先备份、再做最小更新、回读验证；避免用 WebUI 的全量 PUT/PATCH
   意外覆盖其他订阅集合。
5. 整套 `docker compose restart` 会并行重启 AMF 与 gNB，gNB 可能因 AMF 尚未稳定而
   出现 SCTP association shutdown。应先等待 AMF 稳定，确认 gNB 的 NG Setup 成功，
   再启动 UE。

## 8. 参考实现位置

当前 WebUI 的官方订阅模板可用于核对字段结构：

```text
/home/lhm/free5gc-lab/webconsole-v1.4.4/frontend/src/lib/dtos/subscription.test.ts
```

其中 FlowRule、QoS Flow、ChargingData 示例分别位于约 171、187、209 行之后。模板
适合用于**字段核对**；写入现有用户前仍需按本案例的最小更新原则限定目标范围。

---

# PS-003：k3s/Helm 单 UPF 从 Pod Ready 到真实业务通过

## 1. 目标与现象

目标是把已有 Compose 业务基线迁移到单节点 k3s/Helm，而不是仅让 Helm 返回 `deployed`。部署期间依次遇到：

1. UPF Pod 因 `net.ipv4.ip_forward` sysctl 被 kubelet 拒绝；
2. UPF 改为 Single 后，SMF 仍寻找 ULCL 的 `IUPF1/PSAUPF1/PSAUPF2`；
3. UERANSIM gNB 的 `wait-amf` initContainer 拉取 `towards5gs/sctp_test:latest` 超时。

## 2. 根因与最小修正

- k3s 默认不允许该 unsafe sysctl；在 kubelet 配置中明确放行，验证 `gtp5g` 模块加载，再重建 UPF Pod。先前失败留下的临时 UPF Pod 已清理。
- Helm 顶层 `global.userPlaneArchitecture=single` 只改变 UPF 实例数，SMF 子 Chart 的默认非 Multus 配置仍是 ULCL。受控 Values 覆盖 SMF 拓扑为 `gNB1 → UPF`；SMF wrapper 只解析该 UPF 的 Headless Service，未降级 SMF 镜像版本。
- AMF 已 Ready，`sctp_test` 镜像拉取不是业务必要条件。在 gNB Chart 增加 `waitForAmf` 开关并于本基线关闭，改用真实 gNB 日志核验 SCTP 与 NG Setup。保留开关供后续环境使用。

修正文件、实际版本与复查命令集中在 [k3s/Helm 基线](docs/05-k3s-helm-single-upf-baseline.md)。

## 3. 验收与边界

- free5GC、MongoDB、gNB、UE 的现存 Pod 均 `1/1 Running`；SMF 收到 UPF PFCP Association Accepted。
- gNB 收到 NG Setup Response；UE 完成 5G AKA 鉴权、注册及 `PSI[1]` 的 PDU Session，建立 `uesimtun0`。
- `ping -I uesimtun0 -c 3 -W 4 1.1.1.1` 为 3/3 成功。
- VM 重启后 k3s、`gtp5g` 和全部服务自动恢复；UE 自动重新注册、建会话，TUN 出网再次 3/3 成功。启动初期短暂的小区不可用属于依赖尚未就绪，约一分钟后自动恢复。
- 旧 Compose 环境仅停止，备份已校验；新订阅单独创建，没有整库恢复。
- 尚未验证空白 VM 复现、多节点与 Multus。公网约 207 ms RTT 不可用于证明 edge UPF 优势。

---

# PS-004：第二台 VM 从零重建时的编译器与镜像获取问题

## 1. 现象与根因

- `gtp5g v0.9.5` 首次编译报 `/bin/sh: gcc-12: not found`。内核及头文件均为 `6.8.0-138-generic`，问题是 `build-essential` 默认安装 GCC 11，而当前内核构建需要 GCC 12；无需升级内核。
- k3s 节点虽 Ready，CoreDNS 等系统 Pod 长时间处于 `ContainerCreating`。镜像源请求未立即报错，但 local-path-provisioner 一张镜像耗时约 7 分钟，另外两张超过 13 分钟。节点 Ready 不等于 DNS/存储可用。
- 业务镜像包首次 `ctr images import` 报多架构内容摘要不存在；源 VM 仅缓存了本机平台的内容，需要在导入时限定 `linux/amd64`。

## 2. 修复与验证

1. 安装 `gcc-12` 后重新编译，`make` 成功；`modinfo gtp5g` 显示 `v0.9.5` 和匹配的 vermagic，模块已加载。
2. 从第一台导出同版本缓存镜像、传输并比对 SHA-256；系统镜像导入后重启第二台 k3s，三个系统 Pod 全部 Ready。业务镜像采用 `k3s ctr -n k8s.io images import --platform linux/amd64` 成功导入。
3. free5GC、MongoDB、UERANSIM 全部 Pod `1/1 Running`；SMF/UPF PFCP 成功，UE 鉴权、注册、PDU Session 成功；绑定 `uesimtun0` ping 公网为 3/3 成功。

完整版本、校验值和命令见 [第二台 VM 重建记录](docs/06-clean-vm-rebuild.md)。此验证依赖已缓存镜像，未证明校园网络可以稳定独立拉取全部镜像。

---

# PS-005：VM 重启后 Tailscale 在线但 SSH 超时

## 1. 现象与定位

VM1、VM2 重启后，`tailscale status`仍显示在线，TSMP Ping 也能收到响应，但普通 ICMP 和 SSH 22 端口均超时。VM 内部的`sshd`已监听`0.0.0.0:22`，UFW 未启用；临时在 INPUT 链最前面放行`tailscale0:22`也没有恢复连接。因此故障不在 SSH 服务或普通防火墙规则，而是 Tailscale 普通 IP 数据面没有正确恢复。其更深层触发原因是否与 k3s 启动顺序有关尚未验证。

## 2. 恢复与验证

分别在两台 VM 的本地控制台执行：

```bash
sudo systemctl restart tailscaled
```

重启服务后，Tailscale ICMP 恢复，SSH 能建立连接，使用 SSH 配置中的主机别名和密钥可正常登录。VS Code Remote-SSH 的旧失败会话仍可能保留重启前的超时结果；完全关闭并重新打开 VS Code，再选择`free5gc-vm-1`或`free5gc-vm-2`即可重新连接。

## 3. 复用结论

遇到“Tailscale 显示在线但 SSH 超时”时，应区分 Tailscale 自身探测与普通 IP 数据面：先确认`sshd`监听，再比较 TSMP、ICMP和SSH结果。若只有TSMP可达，可先重启`tailscaled`，不要反复修改SSH密钥或Chart。该命令是本次有效恢复手段；如果故障反复出现，再补充systemd启动顺序与日志分析。

## 4. 2026-10-22：观测台 SSH 间歇超时，暂时恢复但未根治

本轮为 R2 平台观测支撑的管理连接排查，不改变 CNF 实验配置。20:29 后观测台出现 VM1 `100.118.123.44:22` 连接或 SSH banner 超时；本地 `http://127.0.0.1:8765/healthz` 正常，因此页面后台仍存活，失败环节是本机至 VM1 的远程管理链路。

VM3 可登录，向 VM1 内网 Ping 为 3/3、平均约 0.262 ms；后续从 VM3 读取 VM1 内网 SSH banner 约 0.007 秒，经 VM3 中转也可登录 VM1。VM1 的 `ssh`、`tailscaled`、`k3s` 均持续 active，启动时间仍为 10 月 8 日、`NRestarts=0`。这些证据支持管理路径间歇故障，不支持据此认定 VM1 关机、SSH 服务崩溃或 5GC 业务故障；本轮未重新发流验收业务。

Tailscale 在线状态不能证明实际连接稳定。客户端端点事件中有大量公网端口删除/重新探测，VM1 日志反复出现 DERP 联系、直连重新发现及 STUN 公网端口变化；本机 `netcheck` 的中继探测约 1.09–1.43 秒。本机同时存在 FlyingBird TUN 默认路由，Tailscale 目标的 `/32` 路由仍指向自身接口。VPN/代理路径及 NAT 变化是待核验线索，尚未通过分流对照证明具体触发方；不能把所有超时直接归因于 FlyingBird，也不能照搬历史“重启后故障”的根因判断。

执行一次本机 `tailscale debug rebind`（刷新连接套接字，不修改持久配置）后，20:39 恢复 SSH 和实时采集，但连续三次 SSH 复查仅 1 次成功、2 次 banner 超时，20:41 网站也再次断连；20:43 又自行采集成功。因此状态为**间歇恢复、未根治**。下一步应在两端核对 Tailscale 的外层出口/代理路由，并进行绕过 VPN 的受控对照，再验证多轮 SSH 与网站刷新；单纯增大超时不能作为修复。此次未重启网站、VM 或集群服务，未改变流量上限、队列、策略或 Pod。

原始诊断和复查记录见[管理连接排查证据](results/20261022-cluster-dashboard-traffic-panel/ssh-timeout/)。网站断连时应按数据时间判断新旧，不将保留的健康快照作为实时健康保证。

21:04 用户报告关闭“这个电脑”的 TUN 后再次复测：刷新本机 Tailscale 套接字后的三轮 VM1 SSH 均失败，VM2 成功 1/3、VM3 成功 2/3。执行端 `DESKTOP-DL0VM77` 的 `Find-NetRoute 1.1.1.1` 仍选择 FlyingBird `198.18.0.2` 默认网关，保存的 VPN/TUN 开关也仍为 true，因此本轮尚不能作为“本机已绕过 TUN”的有效对照；需先确认用户操作的是执行端还是 VM 宿主机，以及开关是否实际生效。对应证据为上述目录的 `tun-off-*.json`，不据此宣布 VPN 原因已证明或故障已修复。

21:09–21:12 再次复测时，FlyingBird 默认路由已消失，实际公网出口改为 WLAN `10.175.255.254`；此轮未再刷新连接或修改配置。三轮 SSH 探测前两轮 6/6 成功，第三轮三个进程均超过 14 秒总时限而被探测程序终止（不能等同于已证明 SSH 建连阶段超时）。补充使用 30 秒总时限、仍保留 SSH `ConnectTimeout=8`，三台全部成功，耗时约 9.2/9.6/11.8 秒。21:12 检查网站采集无错误、流量面板可用，最新成功快照为 21:11:24、3 个节点和 29 个 Pod 全部就绪。关闭本机 TUN 后可用性明显改善，但仍有慢连接，尚未完成长期稳定性验证，不能将 VPN 判定为唯一根因。证据见 `retest-20261022-210947.json`、`wlan-retest-network.json`、`wlan-long-*.json` 和 `wlan-retest-final-state.json`。

---

## 5. 2026-11-16：现场核查的管理入口待恢复

按《第一版实施交接说明》开始核查与局部清理准备。初检三台既有 SSH 别名均在建立连接时超时，补充检查历史 VMware 地址 `192.168.244.128`、`.129`、`.130` 的 22 端口也均不可达，当时未取得远端节点、Pod、UPF、会话、Envoy 或队列的状态。

初检时执行端未发现 Tailscale 服务、进程或 IPv4 接口，VMnet8 地址为 `192.168.58.1`。当时本机 VMware 报告运行 VM 数量为 0，登记文件仅列出一台 Ubuntu 18.04.2。上述结果只描述初检执行端，历史 Tailscale 间歇故障的根因不能直接用于本轮。

本地观测台原先未监听，使用既有独立后台入口启动，PID 为 `58376`，`http://127.0.0.1:8765/healthz` 返回正常。初次启动后的 `/api/state` 返回远端连接错误；当时 16443 集群转发和独立 8888 后端均未监听。

23:14 用户说明连接已修复，三台既有 SSH 别名复查均成功，VMware 地址仍为 `.128/.129/.130`。实时采集取得 3 个 Ready 节点和 35 个 Ready Pod，现有 Python Agent 的只读接口与 VM1 worker 均已实际接通。随后发现的会话故障独立归入 [PS-010 §7](#7-2026-11-16现场核查恢复双-ue-会话)。

清理范围及入口归属见 [CNF 模块](docs/cnf-service-chain-orchestration.md#2026-11-16-现场核查与局部清理)。原始命令、连接结果、本机状态、观测台响应与输入哈希见 [现场核查证据](results/20261116-onsite-inspection/)。

---

## 6. 2026-11-17：实际清理后三节点同时离线

11 月 16—17 日实际移除独立的 `mvp-lab` 临时演示 Pod、配置及其权限、配额、策略与命名空间。34 个其他运行 Pod 的 UID、容器标识和重启计数一致。随后准备部署旧 M1 闲置配置的兼容修复时，VM1 SSH 超时，三节点直接连接均失败，经 VM3 中转也在 SSH banner 阶段超时。

执行端 Tailscale 服务为 Running，客户端状态 Running、Self Online 且 Health 为空，目标 `/32` 路由指向 Tailscale；三个 VM 的 Online 均为 false。观测台保留最后成功观测并报告连接超时。11 月 17 日用户确认昨晚电脑突然关机，重新连接后三台 SSH 均成功，三台 uptime 均约 4 分钟，与现场重启一致。

恢复后重新部署并核验内容寻址代码包，再完成旧 `cnf-m1-envoy` ConfigMap 的备份与条件删除。现场恢复中发现并修复的组合代理初始化问题见 [PS-014](#ps-014组合代理重启后初始化无法覆盖旧-lds-文件)。最终 16 次业务、严格收尾和旧快照恢复入口验证通过。原始连接检查、删除命令和兼容修复材料见 [resource-cleanup](results/20261116-onsite-inspection/resource-cleanup/)。

---

# PS-006：受控 TCP 压测触发 UPF OOM，容器重启无法恢复

## 1. 现象与证据

2026-10-08，VM3 UE 经 VM2 UPF 向 VM1 iperf3 进行 TCP 单流压测。首轮未完成，
VM2 内核在 11:19:43 报告 `CONSTRAINT_MEMCG` 并杀死 `upf`，匿名驻留内存约 1Gi，
对应 UPF 容器 1Gi 限制。后续重启出现 `open Gtp5g: ... create: file exists`。

已确定直接失败机制是容器 OOM 及同 Pod 内残留 `upfgtp`。为何负载期间内存增长
尚未确定；SMF 的大量 URR quota 报告只是线索，不足以证明根因。

## 2. 恢复与边界

停止 UE，删除并重建 UPF Pod；等待 Ready 后重启 SMF，以重新解析已变化的 UPF
Pod IP，再启动 UE。恢复后注册、PDU Session、TUN Ping 5/5 成功，5 秒 20 Mbps
UDP 探测零丢包。资源限额、URR 和模块版本均未修改；根因未修复，不能宣称长期稳定。

完整数据、方法和后续诊断边界见[受控数据面基线](docs/10-controlled-data-plane-baseline.md)。

补充取证：当日下午另一次 100 Mbps/30 秒受保护复现捕获 `RemoteSess(node.go:710)`
空指针与首次退出码 1。对应版本的会话删除留下 `nil` 槽，查找时缺少判空；此次直接
失败机制为应用 Panic，不能将上午 OOM 倒推为相同根因。业务已恢复，尚未应用修复；
报告超时和 SEID=0 响应的触发原因仍待定位，证据与源码核对见上述模块文档。

有限排查已找到上游合并的 [go-upf PR #97](https://github.com/free5gc/go-upf/pull/97)：
go-upf v1.2.12/1.2.13 含判空修复及回归测试，当前 v1.2.10 不含。建议最小回移植，
尚未实施。故障时旧 SMF 日志已不在，无法确认 SEID=0 的具体触发分支；本轮不再复压。

后续经授权已完成最小回移植：旧代码回归测试复现 Panic，新代码通过 `TestLocalNode`
和静态检查；独立固定 Digest 的 UPF 镜像已部署，未改资源、URR 或其他 NF 版本。
一次复测中 UPF 无 Panic/重启，但 SMF 重启导致测试中止，不能标记高负载通过。
已恢复注册、PDU Session 与 TUN Ping 5/5；剩余负载故障归档，不继续深挖。
构建证据、修复覆盖文件与回滚顺序统一见上述数据面模块。

---

# PS-007：CNF 首轮代理实验的镜像核验、DNS、临时目录与日志采集问题

适用 `R2.S2/M1`。本轮仅新增 `cnf-lab` 单代理/单后端，既有 5GC Profile、Flannel、UPF 与 SMF 配置不变。
原始材料统一位于 [`results/20261015-cnf-service-chain-m1/`](results/20261015-cnf-service-chain-m1/)，最终配置为 `cnf-m1-v3`。

## 1. 现象、证据与根因

| 轮次 | 观察 | 已证实原因 |
|---|---|---|
| `probe-01` | 发流量前报 `Live M1 image differs from the image lock` | 采集脚本错误地比较 `containerStatuses.image`，该字段可为 Tag 或配置哈希；Pod spec 和实际 `imageID` 均为正确 Digest |
| `probe-02` | UE 控制连接被关闭；代理上游为 `198.18.3.0:5201`，后端未接受连接 | Pod 的 `ndots:5` 与继承搜索域使无末尾点号的 Service 域名先展开到外部搜索域；该查询返回 `198.18.3.0`，未使用预期 Service 地址 |
| `probe-03` | DNS 已正确，后端接受控制连接，随后报 `unable to create a new stream: Read-only file system` | iperf3 3.9 创建流时需要临时文件；只读根文件系统中的 `/tmp` 无法写入 |
| `probe-04/05` | iperf 完成且字节数完整，但自动验收缺少两条代理日志 | 连接关闭和 stdout 日志落盘并不同步；CRI 时间戳显示本轮约 8 秒的缓冲延迟，初设的即时读取/5 秒等待不足 |

DNS 正反例保存在 `probe-02/dns-search.txt`、`dns-absolute.txt` 与 `resolv.conf.txt`：同一 Pod 中，
`getent ahostsv4 cnf-m1-backend.cnf-lab.svc.cluster.local` 返回带外部搜索后缀的 `198.18.3.0`，
末尾加 `.` 后返回正确的 `10.43.108.155`。这证明本次搜索展开问题，不据此确定上游返回该地址的具体组件实现。
日志缓冲证据见 `probe-04/envoy-after-log-drain.txt` 和 `probe-05/envoy-after-log-drain-timestamps.txt`。

## 2. 完整修正流程

1. 镜像核验分别读取 Pod spec 的不可变引用和 `containerStatuses.imageID` 的 Digest；拒绝实际 Digest 不符或 spec 回退为 Tag，不以显示名称作身份判断。
2. 将 Envoy 后端目标改为绝对域名 `cnf-m1-backend.cnf-lab.svc.cluster.local.`，登记 `cnf-m1-v2`；实际镜像配置校验、服务端 dry-run 后仅滚动更新新增 Envoy。
3. 后端挂载 16Mi 内存型 `emptyDir` 到 `/tmp`，使用 `fsGroup=65532` 供非 root 写入，根文件系统保持只读；登记 `cnf-m1-v3`。仅更新新增后端和 Envoy，未重启原有 5GC NF。
4. 采集入口在业务结束后等待两条正确上游的代理日志，上限 15 秒（另加 API 调用耗时）；等待期间继续核对 Pod/容器标识。没有降低双连接、后端来源或 UPF 计数的证据要求。
5. 每次修正使用新结果目录。`probe-01`—`probe-05` 均保留失败状态；采集器旧版本以 `collector-before-*.py` 保存，供核对各轮 metadata 中的 SHA256。

## 3. 最终验收与边界

`probe-06` 在配置 `cnf-m1-v3` 上通过：UE 经隧道向 NodePort 发起单流 TCP 上行，收发各 3,252,220 字节；
Envoy 控制/数据两条日志齐全，后端确认来自 Envoy Pod 的连接，UPF `upfgtp` 双向字节和 NAT 新流计数增长。
原 15 个 5GC Pod UID 从 M0 至收尾未变，重启数仍为 0；新增两 Pod 在本轮未替换或重启，收尾严格业务验收通过。
10 项证据核验测试在 Windows 与 VM1 通过。结果、配置与复现入口见 [CNF 模块](docs/cnf-service-chain-orchestration.md#m0m1-执行入口与验证记录)。

本次不是吞吐基准：发送窗口约 5 秒、接收汇总窗口约 15 秒，两端字节相等但汇总速率不同。
保留原始值，不归因为丢包，也未以本轮证明 `tc`、无线 QoS、长期稳定性或后端隔离。

## 4. M2 日志参数预校验

M2 最初尝试在 Bootstrap 中设置 `file_flush_interval`，实际固定 Envoy 镜像校验报 `no such field`。
此配置未进入集群；移除该字段后恢复 M1 的有界日志等待策略。证据保留于 M2 的 `preflight-01/envoy-validation.txt`，
不将当前版本不接受的字段继续作为首版依赖，也未因此升级 Envoy。

---

# PS-008：M2 固定字节数短会话的接收统计不完整

适用 `R2.S2/M2`。两类入口、Cluster 与后端已部署，问题发生在业务传输完整性核验阶段，不能只因 iperf 返回 0 就判成功。

## 1. 实际观察

- `cnf-m2-v2` 使用 `-n 16384 -l 16384 -b 1M`。两类各完成 6 次后，第 7 次 core 客户端报告发送 16,384 字节，
  发送窗口约 29 微秒，后端接收统计为 0；预期后端已记录该 Cookie 与来自 Envoy 的数据连接。脚本停止整批测量，保留 `measure-01` 失败状态。
- `cnf-m2-v3` 改为 `-n 262144 -l 4096 -b 1M`，发送窗口约 2.065 秒；第一条 core smoke 发送 262,144 字节、接收 258,048 字节，差额恰为一个 4KiB 块。
  Envoy 记录读取 262,181 字节（含 iperf Cookie），数据连接上游重置标记为 `UR`；控制连接正常。仍判失败，保留 `smoke-02`。
- 两次停止后既有 5GC 的严格业务复验均通过，相关 Pod 无重启；没有继续加压或修改 UPF/SMF。

这些数据说明当前固定字节数结束方式不能稳定满足本实验的收发一致要求；与控制/数据连接结束时序有关是排查线索，
尚未通过源码或逐包取证证明具体根因。不能把字节差直接解释为链路丢包，也不能据此认定流量被引导到错误后端。

## 2. 受控调整与验收边界

`cnf-m2-v4` 改用 `-t 1 -l 16384 -b 1M` 固定时长会话，端口、Cluster、后端放置、镜像与资源不变；
新增判定仍要求两端字节非空且完全一致、两条代理记录无错误、预期后端包含该 Cookie、另一后端不含该 Cookie。
初步 smoke 中两类各收发 131,072 字节，代理连接均正常；另开 `measure-02` 从零执行正式 20×2 会话，
不拼接失败批次、不把原记录改为成功。`measure-02` 最终完成两类各 20/20、错误路由 0、收尾严格验收通过，
原有 5GC 身份与重启数未变；这是当前定时负载下的受控规避，不代表修复了固定字节数模式的结束语义。
原始数据见 [`results/20261015-cnf-service-chain-m2/`](results/20261015-cnf-service-chain-m2/)，最终指标与入口统一维护在 [CNF 模块](docs/cnf-service-chain-orchestration.md#m2-分类与引导实验)。

---

# PS-009：Windows 导出源码后的 Helm post-renderer 启动失败

## 1. 目标与验收标准

从主目录 `main` 的 Git 树导出源码，在 VM1 通过真实 Helm 的干净 Chart 克隆、重复渲染和 post-renderer 一致性测试，不修改线上 Release。

## 2. 现象与根因

2026-10-16 首次专项测试报 `permission denied`：`scripts/free5gc-profile.py` 的 Git 模式为 `100644`。只修正为 `100755` 后再次测试，报 `/usr/bin/env: python3\r`：Python 文件未声明 LF，Windows 的 Git 导出引入 CRLF，破坏 Linux shebang。此前文档要求人工 `chmod`，但未固化跨平台导出的完整前提。

## 3. 修复与验证

通过 `git update-index --chmod=+x scripts/free5gc-profile.py` 固定执行位，新增 `.gitattributes` 规则 `*.py text eol=lf`。从修正后的索引树重新 `git archive` 并传到 VM1 解包，没有对远端脚本额外执行 `chmod` 或换行转换；真实 Helm 集成测试 1/1 通过。Python 逻辑和按 LF 规范化的输入哈希不变，不执行线上升级。

原始失败日志为 [首次权限失败](results/20261016-cnf-service-chain-regression/helm-integration-tests.txt) 和 [仅修权限后的换行失败](results/20261016-cnf-service-chain-regression/helm-integration-fixed-tests.txt)；最终结果为 [Linux 入口复验](results/20261016-cnf-service-chain-regression/helm-integration-linux-tests.txt) 及 [渲染一致性报告](results/20261016-cnf-service-chain-regression/helm-integration-linux/integration-report.json)。后续复制方式若丢失文件模式，仍需恢复执行位；不要把跳过集成测试记为通过。

---

# PS-010：UE 保留会话与 IP，但旧 RRC 上下文导致业务不通

## 1. 现象与证据

2026-10-20 A 实验前的严格复查失败：UE1 容器 Running/Ready，CLI 显示已注册、PDU Session 活跃且持有 `10.60.0.2`，但绑定 `uesimtun0` 到 VM1 的 Ping 为 100% 丢包。
gNB 日志出现 `Discarding RRC Setup Request, UE context already exists`，UE 日志记录服务请求/周期注册重试超时。
日志说明存在旧上下文与新请求冲突的现象；本次未证明其更深层触发原因，不将它归因于已经确认的 UPF 故障。

## 2. 恢复与复验

保存诊断后只对 `deployment/ueransim-ue` 执行一次受控 `rollout restart`，未重启 gNB、控制面或 UPF。
首次紧接着的复查仍因 `uesimtun0` 尚未创建而失败，保留为 `preflight-02`；不能将 Deployment Ready 当成业务就绪。
待旧 Pod 完全退出、新 UE 完成鉴权/注册/PDU Session 与 TUN 创建后，`preflight-03` 的原严格 5GC 和 `protected` Profile 检查通过，UE1 地址为 `10.60.0.3`。

证据统一见 [`results/20261020-cnf-multi-ue/`](results/20261020-cnf-multi-ue/) 中 `preflight-01`—`03`、`stale-rrc-gnb.txt`、`stale-rrc-ue.txt`、`ue1-recovery-restart.txt`。
这次 UE1 身份变化属于正式 A 批次之前的恢复操作；A 的“原有 18 个 Pod 身份不变”以恢复后的部署前快照为起点，不外推为整个故障处理期间均未重建。
实验入口在进行下一步前同时核对注册、活跃会话、TUN、绑定选路和实际 Ping；不自动重启所有网元来掩盖失败。

## 3. 2026-10-21 E2 异常验收前再次出现

E2 的只读 `preflight-01` 被原严格 5GC 检查拒绝，故障注入尚未开始。
UE1/UE2 仍分别持有活跃会话和 `.3/.13` 地址，但各 3 次绑定 TUN 的探测均为 100% 丢包；日志出现无线链路丢失、服务请求/周期注册超时及 gNB 拒绝重复 RRC 上下文。
这与此前症状相似，不能据此声称深层触发原因已查明，也不能把 Pod Ready 当作业务基线通过。

保存诊断后分别只重建两个受影响的 UE，其他 24 个 Pod 的 UID、容器标识和重启数不变；未重启 gNB、控制面或 UPF。
两个 UE 的单独隧道探测恢复后，收尾快照仍曾因旧 UE Pod 处于退出状态而拒绝；等待其完全消失再继续，未追加重启。
失败预检、诊断、逐次恢复探测与新快照见 [`results/20261021-cnf-planner-live/`](results/20261021-cnf-planner-live/) 中 `preflight-01`、`stale-rrc-diagnostics` 和 `ue-recovery`。
后续异常验收的稳定性比较以恢复后的正式快照为起点，不外推为从前一天到本轮全过程未重建；本次恢复也不等于长期稳定性故障已根治。

---

## 4. 2026-11-01 组合实验准备阶段再次出现

两 UE 虽保留注册、活跃会话与 `.16/.17` 地址，实际隧道探测仍为 100% 丢包。保存诊断后依次受控重建 gNB 与两个 UE；恢复后地址为 `.18/.19`，原严格基线与 E3 检查通过，再部署独立组合夹具。控制面、UPF 和原 CNF 未重建；触发原因尚未进一步归因。

准备/恢复原始记录见 [`results/20261101-cnf-agent-compose/recovery/`](results/20261101-cnf-agent-compose/recovery/)，恢复后的正式起点见 [`recovered-state.json`](results/20261101-cnf-agent-compose/recovered-state.json)。后续稳定性以这个起点为准，不能外推为跨日或跨恢复全过程未重建。

---

## 5. 2026-11-01 F4 正式测试的瞬时隧道探针失败

正常角色五次和交换角色四次后，最后一次会话在 `inspect_shared` 阶段停止，尚无操作编号，网络写入为零。归档检查中 UE1 的五个隧道探针收到四个，不能将它写成持续全丢包或已确认的旧 RRC 冲突。

后续两 UE 的三次独立探针和两次严格检查均通过，CM/RM/PDU 状态正常；未重启任何 Pod，也没有改写队列或降低严格检查条件。外部触发原因未归因。原始失败检查、诊断及两次复查见 [`recovery-late/`](results/20261101-cnf-agent-compose/recovery-late/)。

补测以新会话及新操作执行，原失败记录保留；最终十次网络测量通过，但对应十一次会话尝试。测量通过不消除这次可用性反例，不据此宣称长期无丢包或底座故障已根治。

---

## 6. 2026-11-02 收尾验收误判与节点丢包

F4 对照独立审计发现，人工结构化交换角色、固定规则正常角色、普通模型正常角色的原严格收尾均为 5 发/4 收、20% 丢包，却被旧代码 `'0% packet loss' in output` 误判成功。该字符串也会匹配 20/40/60/80%。[最终离线审计](results/20261101-cnf-agent-compose/offline-audit-final.json)将三个操作重新分类为 `failed_final_baseline`，原日志/结果保持原字节。业务目标通过与健康基线通过分别计数，不能汇总为完整通过，也不能据旧入口证明历史不安全写入为零。

新增共享 [Ping 解析器](scripts/ping-evidence.py)，要求完整统计行、发送数大于零、收发相等、百分比精确为零；[回归测试](tests/test_ping_evidence.py)覆盖真实零、20/40/60/80/100、小数、缺失和计数矛盾。Profile、双 UE 检查已接入，CNF Profile 来源哈希显式更新。历史 `cnf-contention.py` 的 mapping 检查仍有旧子串，其字节哈希属于冻结的 C1 证据，不能直接更改并伪装成历史同一版本；迁移需另行版本化。本次未修改历史哈希绕过保护，也未将历史 C1 全部追认为精确检查。

修复后的收尾补测 `post-fault-baseline-02` 还遇到接收窗口不完整与严格基线失败，原操作 `33e252d3669e459294be529b988b3d02` 保持 failed、restoration failed、strict_final false。后续只读核对路由/队列/资源/身份及无残留发流进程，配置已恢复，但当时业务基线仍未通过；[配置核对](results/20261101-cnf-agent-compose/final-reconciliation/configuration-summary.json)不覆盖[原始失败](results/20261101-cnf-agent-compose/postcheck-evidence/33e252d3669e459294be529b988b3d02/)。

进一步诊断发现 VM2 主机到 VM1 也有 40% 丢包，已经绕过 5GC。三节点网卡为 `pcnet32`，当前 RX32/TX16、最大512；VM1/VM2 出现累计 RX error/missed。仅受控重建 gNB 和两 UE 未解决；三台主机 RX/TX 调至512后，VM2→VM1 20/20、两 UE 各20/20探测恢复。该证据支持小缓冲/虚拟网卡路径是本次问题的有效修复点，未证明所有历史无线异常都由它触发。

节点调整通过 [操作者脚本](scripts/configure-node-nic-rings.py)实施，安装启用 [systemd 单元](infra/nodes/cnf-lab-nic-rings.service)，三台读取值均为512；维护入口不对 Agent 开放，密码不保存。配置、使用前提和回退统一见[三节点模块](docs/07-three-node-topology-and-acceptance.md#连通性验收与节点网卡缓冲)。未重启 VM 验证持久化启动流程，长期稳定性仍待验证。

最终检查恢复为 **5 包/0.2 秒原强度、精确零丢包**（`exact-zero-loss-5x200ms-v3`）；中途 1 秒诊断与故障测试版本各自留档。维护在全部原正式/对照实验之后进行，仅重建 gNB、UE1、UE2 三个 Pod，其余28个受监测Pod身份不变；新会话地址为 UE1 `.21`、UE2 `.20`，不得混入原31Pod/会话同组审计。[维护后独立真实模型回归](results/20261101-cnf-agent-compose/post-recovery-agent-01/summary.json)交换业务角色，连续150秒、一次更新、实收目标与严格收尾全部通过，[独立审计](results/20261101-cnf-agent-compose/recovery-final/post-recovery-audit.json)通过。它证明修复后该受控流程可用，不消除旧失败，也不代表长期稳定性、稳定带宽保底或研究泛化已完成。

节点诊断、维护、探测和当前只读核对集中见 [recovery-final](results/20261101-cnf-agent-compose/recovery-final/)。实验成功/失败及成本统一汇总在 [Agent 模块](docs/agent-development.md#96-对照故障修复与交付边界)，不在本问题记录重复样本表。

---

## 7. 2026-11-16：现场核查恢复双 UE 会话

连接恢复后的首个严格预检失败。UE1/UE2 分别保留 `.21/.20` 会话，CLI 显示已注册和 `PS-ACTIVE`，实际各 3 次 TUN Ping 全丢。gNB 当前容器累计 1 次重启，日志记录 11 月 10 日的无线链路丢失、旧用户的 AMF 选择失败，以及本轮 `PDU session not found`。这些是当前上下文失配的直接证据，更深层触发原因尚待验证。

保存日志与状态后，仅受控重建两个受影响 UE。恢复后 UE1 为 `10.60.0.22`、UE2 为 `.23`，各一个活跃会话，初次各 5/5 探针通过；其他 33 个 Pod 的 UID、容器标识和累计重启数一致。业务回归采用恢复后的新身份起点。随后修复了实网预检对 gNB 历史累计重启的误拒绝，代码与回归说明见 [CNF 模块](docs/cnf-service-chain-orchestration.md#2026-11-16-现场核查与局部清理)。

准备回归时另一次严格预检因隧道丢包停止。补充的三轮双 UE 各 5 包探测共 30 发、29 收，UE1 最后一轮为 5 发/4 收；失败记录保留在 `onsite-regression-v2.stderr.txt` 和 `tunnel-recheck.json`，不据后续成功回归推导长期无丢包。原始诊断、恢复命令、身份比较及各次回归见 [现场核查证据](results/20261116-onsite-inspection/)。

---

## 8. 2026-11-19：清理前再次出现会话在但业务不通

清理前 3 个节点、34 个 Pod 均就绪，两个 UE 仍显示 `RM-REGISTERED` 和 `PS-ACTIVE`，但各自绑定 `uesimtun0` 到 VM1 的探针均为 5/5 丢包。按既有会话恢复入口，在实验锁内仅受控重建两个 UE，随后地址为 `10.60.0.3/.4`，各自 5/5 收到回复，恢复期间其他 32 个 Pod 的身份、容器标识和重启计数一致。本次触发原因继续跟踪。

恢复后再开展资源退役，组合链事务、配置恢复、严格业务复验和原始证据审计通过。故障探针见[清理前记录](results/20261119-r3-cleanup/tunnel-before.json)，受控恢复见[恢复证据](results/20261119-r3-cleanup/ue-recovery.json)，后续清理结论见[在线编排第一版](docs/online-nf-orchestration.md)。

# PS-011：QoS 探针的 TCP 结束语义与 UE 自动补建会话竞态

## 1. 现象与影响

2026-10-20 B 首轮 `probe-01` 在 UPF QoS 开关仍为 0 时，上行接收速率已约 2.027 Mbps，
发送/接收字节分别为 3,899,392 / 3,817,472。沿用 A 的低负载收发字节完全相等条件，采集停止并恢复原策略；
这不是已证明的用户面断流，也不能据此证明 UPF 开关生效。

`probe-02` 释放 UE2 会话后立即显式 `ps-establish`，与 UERANSIM 自动补建发生竞态，出现 PSI 1/2、
地址 `.7/.8` 两条会话。恢复先还原订阅、关闭开关，但原恢复器拒绝释放多会话，故没有宣称完整恢复成功；
修正后通过 `recovery-02` 仅释放 UE2 的已知两条会话，等待自动恢复一条会话并严格复验。

`probe-03` 已保持单会话，但限速上行定时结束时 Envoy 数据连接标为 `UR`，控制连接正常。
接收端有完整约 15 秒窗口和非空数据；原“全部连接必须无标志”条件停止本轮，恢复成功。
它与 [PS-008](#ps-008m2-固定字节数短会话的接收统计不完整) 的代理结束语义有关，未声称修复 Envoy/iperf3 本身。

## 2. 调整与边界

最终探针 `cnf-qos-probe-v4` 等待配置中的自动建会话，不再主动发送建会话请求；每个检查点要求每 UE 恰好一个活跃会话。
定时限速测量以接收字节/接收窗口计算吞吐，分别保留两端统计；收发差额不当作 UDP 丢包。
只允许达到至少 14.25 秒、代理数据载荷覆盖接收量、独立控制连接正常的数据连接 `UR/DC` 结束记录；
提前中断、连接失败、错误后端或错用户仍失败。报告这些标志，不能将“测量完成”改写成“TCP 干净结束/无损”。
旧 A/M2 的验收条件和已存证据不变，三次失败与各自执行输入均保留。

UERANSIM v3.2.7 的 gNB 源码含独立 Session-AMBR 令牌桶，解释了 UPF 开关为 0 时也可能受限。
源码核查与实验范围分别记在 [B 模块](docs/cnf-service-chain-orchestration.md#b-5g-qos-能力探针)，
证据统一在 [`results/20261020-cnf-qos-probe/`](results/20261020-cnf-qos-probe/)。

---

## 3. 2026-11-01 持续 TCP 测试的控制超时与统计边界

F4 首次 150 秒预检沿用了 Envoy 的 60 秒 TCP 空闲超时，两个控制连接均在约 60,085/60,087 ms 结束（代理各发送 4 字节），UE 报 `control socket has closed unexpectedly`，仅留下约 61 个接收区间。`online-adapter-01` 保留失败，队列和路由恢复、严格基线通过；补采的代理日志保存在该运行目录，不把失败改记成功。

专用持续流在开始前将 listener 空闲超时设为 300 秒并核对已激活，结束恢复为 60 秒；不重建 Pod。修正后 `online-adapter-02` 已跑满 150 秒，但旧采集器的 ±50 ms 边界筛选漏掉 UE2 结束于 62.054 秒的一秒区间，导致“窗口不完整”。这属于采集构造问题，不是已证明的业务断流；该轮仍保留失败和完整原始接收 JSON，恢复及严格复查通过。

正式 F4 前冻结 `f4-receiver-v2`：连续完整接收区间、边界 ±0.2 秒、总支持时间 20±0.2 秒，使用实际字节与实际秒数；额外稳定期缓冲保证窗口不混入更新过程。带宽上下界与聚合门槛不变，不补值、不挑最优窗口；具体公式和后续重新预检见 [Agent 实验规格](docs/agent-development.md#93-第二轮-f4视频需求提高下载按约定让路)。

2026-11-02 新任务实网检查的历史规则 complete-2 再次触发原 F3b ±50毫秒边界：UE1完整30个接收区间，窗口结束25.051995秒，末区间被筛掉。该运行仍为 failed，恢复及严格检查通过；F4口径的离线重算只作诊断，不追认成功、不修改本批判据。证据见[窗口诊断](results/20261102-cnf-agent-decisions/live-v3-01/failed-window-diagnosis.json)，本批计数集中于 [Agent §10.3](docs/agent-development.md#103-执行结果与问题)。后续若统一观测合同，应先离线验证完整/缺失窗口的区别，再冻结新版本预检。

---

## 4. 2026-11-02 Windows 与 VM1 时钟域导致新计划被判来自未来

新任务代表检查 `live-v2-01/complete-2-fixed_rules` 在执行前拒绝，尚无网络操作编号。需求、版本、观测和 release 绑定全部正确；保存的本地收到计划时间为 `09:59:01.234373Z`，VM1 计划创建时间为 `09:59:01.366167Z`，相差约0.132秒。用计划创建时间复算通过，用本地接收时刻复算报 `Expired/future plan`，见[诊断](results/20261102-cnf-agent-decisions/live-v2-01/complete-2-fixed_rules/plan-diagnosis.json)。这次与 UE 连通性无关，前置严格业务检查通过。

`ComposeTransport.clock_now()` 增加固定 VM1 只读时间读取，核对不可变 release 存在，时间与 release 绑定；模型不提供时钟、主机或命令。F3b/F4 在规划后取得同一 VM1 的可信时间，再执行本机方案有效期校验，读取计入查询预算和审计事件；远端写入前仍按自身时间复验。没有扩大30秒计划期限、180秒初始观测期限或接受未来计划。时间读取失败或来源不符则禁止执行；本地虚拟测试显式使用注入时钟。

新增回归覆盖：Windows 比服务器慢时，真实服务器时间可验证刚生成的计划；服务器时间下仍属未来、已过期、时钟不可读及 release 不匹配时均禁止执行。原失败目录和首批离线结果保留，新代码另冻结后复验。结果集中维护在 [Agent 新任务验收](docs/agent-development.md#10-新任务决策验收)，不因跨时钟域问题重启网络功能。

## 5. 2026-11-02 反馈预检的执行前失败与模型输入预算

F5 `preflight-v2`前两项已完成并恢复；第三项只读检查调用失败，无操作编号、无网络配置写入。原汇总用`stopped_unresolved`统称停止，不能据此认定恢复失败；[补充分析](results/20261102-cnf-agent-feedback/preflight-v2/prewrite-failure-analysis.json)与[后续只读核对](results/20261102-cnf-agent-feedback/preflight-v2/post-prewrite-readonly-inspection.json)分别保留。当前证据不足以区分SSH、远端检查或响应传输的具体触发原因。新工作流在任何操作认领前最多允许第二次完整新鲜只读检查，检查强度不变；评测器单独记录执行前失败，不重放已启动事务。

另在正式模型接入前发现，完整观测含重复集群清单约73.8KB，超过模型适配器的保守输入预算；没有因此放大预算或删除原始证据。模型与固定反馈规则改收相同的必要证据视图，完整原观测仍用于绑定、校验与归档。[历史真实证据回放](results/20261102-cnf-agent-feedback/historical-evidence-provider-check.json)正确输出修正建议，无新网络测量或写入。阶段结果集中维护于 [Agent F5](docs/agent-development.md#11-f5测量驱动的有限反馈闭环)。

后续`formal-v4`的模型字段来源校验失败同样发生在操作开始前，原失败调用与3,673 token保留。F5补齐既有F3b/F4的最多两次执行前格式提取尝试，不放宽字段来源约束；`formal-v5`实际一次重试后完成，所有调用计费，逻辑诊断和调整不重放。最终12个场景条件、8次业务达标、4次正确停止及恢复/原始审计结果统一见 [F5验收](docs/agent-development.md#114-验收结果与交付边界)，不将前批失败改写成功。

---

# PS-012：旧版 tc 输出与反向 UDP 汇总字段导致 C 采集失败

## 1. 现象与影响

C 新增测试端点后，`deploy-01` 的资源创建和就绪成功，但采集器未完成读回；原有 24 个 Pod 未变化。
固定镜像中的 iproute2 5.9 对空 class/filter 集合输出空流；HTB class 输出原生文本，u32 的 `-j` 输出还混入未转义文本，不能按完整 JSON 解码。
`pilot-01` 因此在配置后停止，恢复读取也受同一问题影响；`recovery-01`、`pilot-02` 又遇到 FQ-CoDel 动态内部 class。
这几次尚未开始正式竞争测量，残留配置仅在新增 Pod 的网络命名空间内，没有修改宿主机/UPF 网口。

适配后 `recovery-02` 撤销该队列并严格复验通过。`pilot-03` 则在首个未整形测量后发现：iperf3 3.9 反向 UDP 没有 TCP JSON 中的 `start.target_bitrate`，原先取值导致采集停止；恢复成功。

`pilot-04` 已完成未整形及一个真实共享瓶颈组，但“根队列字节须覆盖接收载荷”的检查停止该轮。
进一步核查发现固定镜像的反向 UDP `end.sum` 和 `end.streams[].udp` 即使标记 `sender=false`，字节字段仍可能对应发送数据报：
UE1 汇总为 29,424,000 字节，逐秒接收区间合计只有 18,142,800 字节，稳态实际约 4.827 Mbps。
这不是把根队列计数调低就能接受的问题；若直接使用该结束字节字段，会把发生丢包的接收吞吐误报为接近 8 Mbps。

## 2. 处理、恢复与证据口径

- 保存 `tc` 原生 class/filter 文本与 qdisc JSON，只解析固定 HTB/u32 字段；FQ-CoDel 内部按流虚拟 class 不视为配置的 HTB class，未知非空格式仍拒绝。
- 审计器从原生输出重新核对容量、类、速率、优先级、burst、quantum 和协议/端口/探针分类器；自有根句柄但配置漂移也拒绝覆盖。
- 发送目标同时核对固定命令和服务端返回的 `Target Bitrate`；接收吞吐从客户端逐秒接收字节/实际区间重算，要求 `bytes=(packets-lost_packets)×1200`。
- 完整接收窗口与稳态窗口分别统计；保留旧结束字段作为诊断，明确不把它作为接收字节。重新与各类/根队列的实际发送计数闭合。
- 超额请求验证比较配置结构，不要求后台 ARP 等导致的计数器完全不变；不混淆配置漂移与正常计数增长。
- 各次失败及输入快照独立保存；已完成恢复的记录与正式轮次分开，未改写失败为成功，也未改动既有 A/B 校验器或历史结论。

证据归入 [`results/20261020-cnf-contention/`](results/20261020-cnf-contention/)，采集与实验边界见
[C 模块](docs/cnf-service-chain-orchestration.md#c-共享瓶颈竞争容器化调度与受控需求)。
此前无丢包的 UDP 基线不因本次发现自动失效；未来存在丢包的反向 UDP 测量须采用明确的接收区间口径。

---

### C2 上行入口补充：创建时 alias 未保存

2026-10-20 的 C2 `pilot-01` 在准备 IFB 时，旧版 `ip link add ... alias ... type ifb` 虽返回成功，
实际接口没有 `ifalias`。所有权检查及正常恢复均拒绝处理未标记对象，本次尚未开始业务测量。
核对本次创建前接口不存在、创建后的 ifindex/MAC/类型与保存现场完全一致后，显式 `ip link set ... alias ...`，
再撤销入口及 IFB；`recovery-01` 的严格原业务复验通过。影响仅限新 C2 Pod 网络命名空间。
执行器改为显式设置 alias，并在安装入口规则之前读回确认；增加缺少标记时不启用入口规则的回归检查。
随后 `pilot-02` 完成未整形与共享组，在等额组遇到探针计数校验失败：旧版 ping 同时使用 `-c 150 -w 33` 时，
出现丢失请求后实际发送 151 次、收到 150 次，违反采集器要求的 150 次发送口径。业务数据已采集，但本小批未完成，不能纳入正式结果。
自有入口/IFB 已自动撤销，并以 `check-02` 复验；C2 改为保留 `-c 150 -W 2`、取消 `-w`，由进程护栏约束最长执行时间。
仍要求实际发送 150 次，保留真实探针丢失，不通过放宽发送数来接受该轮；增加命令语义回归检查。
失败和恢复独立保存在 [`C2 证据目录`](results/20261020-cnf-contention-uplink/)，不计为正式网络测量。

# PS-013：C2 低分配用户的 RTT 恶化与观测完整性

2026-10-20 上行 `measure-01/02-guarantee-ue2` 中，低分配 UE1 的 UDP 接收仍约 1.932 Mbps，
高分配 UE2 约 7.726 Mbps；两侧实际发送均约 8 Mbps。但 UE1 探针全程 150 发/40 收（73.33% 丢失），
已收到回复的全程 RTT 均值 208.053 ms、最大 344.428 ms，稳态仅 19 个回复，少于预设 30 个统计样本。
执行器停止该正式批次，自有入口和 IFB 自动撤销，后续严格 `check-03` 通过，26 个 Pod 未重启。

这是一条真实的时延/丢包反例，不能归为 PS-012 的工具兼容问题。低用户 FQ-CoDel 叶队列有大量丢弃、
保留的活动流计数也与高用户不同；尚未采集逐包/流哈希证据，不能确认具体原因，更不能直接归因于 free5GC 不支持。
它说明已验证的带宽分配不自动带来稳定低时延，后续规划器不能将该能力登记为低时延或低丢包保障。

采集器原先因统计样本不足停止整批，会缺失后续对照。C2 观测版本改为 `cnf-contention-uplink-v2`：
保持每会话 150 次发送、30 个稳态回复的统计最低线，不足时明确记录 `insufficient` 与空分位数并保留丢包，继续带宽采集。
网络无回复是可记录的结果；探针未完成或日志损坏仍拒绝。原调度、负载、带宽阈值和 Kubernetes 渲染均保持，
不通过增加探针优待、降低统计样本线或修改带宽目标来隐藏反例。
`measure-01` 仍为失败且不完整批次，原文件哈希未变；诊断、版本差异与后续批次单独归档于
[`C2 证据`](results/20261020-cnf-contention-uplink/)，后续带宽结果不覆盖本反例。

## 新案例追加模板

```markdown
# PS-XXX：问题名称

## 1. 目标与验收标准
## 2. 环境与版本
## 3. 现象
## 4. 错误路径与证据
## 5. 根因
## 6. 完整解决流程
## 7. 验证结果
## 8. 常用命令
## 9. 风险、回滚和后续改进
```


# PS-009：隧道存在但接入链路不通

流量面板首次实测时，两个 UE 的 `uesimtun0` 和 `RM-REGISTERED` / `PS-ACTIVE` 仍存在，但绑定隧道到 VM1 的 Ping 均为 2/2 丢包，TCP 没有建立有效连接。gNB 日志显示此前 `signal lost`，随后 `Discarding RRC Setup Request, UE context already exists`；信号丢失的外部触发原因未完成归因。

本次在持有既有实验锁时，先受控重启 `ueransim-gnb` 并等待就绪，再重启 `ueransim-ue`、`cnf-a-ue2`，未更改核心网、代理、后端、队列或策略。UE 地址由 `10.60.0.14/.15` 变为 `.16/.17`，面板按当前 Pod UID 和接口重新解析；随后单流与四流分段业务成功。恢复动作和正式流量证据见 [面板验收目录](results/20261022-cluster-dashboard-traffic-panel/)。此恢复发生在正式稳定性观察起点之前，不能把前后 Pod 身份变化说成未重建。

面板不会自动重启 NF。连接超时或接收结果缺失时保留失败，不以 Pod Ready、隧道存在或零吞吐代替成功；先核对真实业务、接入日志，再决定恢复范围。开发中另遇 Tailscale SSH 间歇超时，客户端保留未知/连接失败并禁止新发流；该网络问题没有被声称已经修复。

---

# PS-014：组合代理重启后初始化无法覆盖旧 LDS 文件

2026-11-17 电脑关机恢复后，三个节点 Ready，组合代理的 `initial-routes` 持续报 `cp: cannot create regular file '/runtime/lds.json': Permission denied`，其余 33 个 Pod 已就绪。现有队列容器以 root 身份原子更新 LDS 并将权限设为 644，重启时 UID 65532 的初始化容器直接复制到该文件，无法覆盖 root 所有的旧文件。

将 `cnf-compose-fixture.py` 的初始化改为在同一可写目录创建独有临时文件，复制初始 LDS、设为 644 后原子替换目标，退出 trap 清理临时文件。受控修改该 Deployment 的初始化命令并完成一次代理重建，保存修改前 Deployment 和 Pod 状态。旧 Pod 退出前的准备失败及恢复过程材料保留，其他 33 个 Pod 的 UID、容器标识和重启计数一致。

实机通过普通队列写入入口构造 `0:65532:644` 的 LDS 文件，再以 Envoy 的非 root 身份两次执行同一初始化命令，均成功，目标所有者为 `65532:65532:644`，两条基线路由正确。独立 16 次上下行业务、32 条代理连接及严格收尾通过。固定 Profile 的旧快照恢复入口也通过，34 个 Pod 的正式稳定性比较采用本次重启及代理恢复后的起点。

失败诊断见 [reboot-init-diagnostics.json](results/20261116-onsite-inspection/resource-cleanup/reboot-init-diagnostics.json)，修复、原权限复现、两次重放与删除闲置配置的命令见 [finish-cleanup-20261117](results/20261116-onsite-inspection/resource-cleanup/remote-evidence/onsite-20261116/finish-cleanup-20261117/)，最终业务回归见 [final-cleanup-regression-20261117](results/20261116-onsite-inspection/resource-cleanup/remote-evidence/onsite-20261116/final-cleanup-regression-20261117/)。


---

# PS-015：VM3 节点 Ready 但容器查询返回 502

2026-11-19 用户确认三台 VM 快照完成后，开始恢复演练前复查时，节点和原 24 个 Pod 仍 Ready，VM3 的 `kubectl exec/logs` 却返回 `failed to find Session for client ran-test` 和 kubelet proxy 502。VM3 的 SSH、原局域网地址、10250 监听及 VM1 到该端口的 TCP 连接均正常；k3s 日志证明其反向管理会话缺席。该现象出现在快照操作后的复查中，尚未证明具体触发原因，不能归因为 UE 会话已经丢失。

先保留状态和日志，通过既有集群管理身份创建一个固定 Digest、绑定 `ran-test` 的短时维护 Pod，仅在宿主机命名空间请求 `systemctl restart --no-block k3s-agent`，未修改 NF Deployment、UPF、订阅、队列或策略。维护任务容器最终为 Failed/255，保留原失败记录，不把它改写为成功；独立读取的管理服务新启动时间为 22:37:10，之后两个 UE 的注册、PDU 会话和隧道地址均可读。原有 24 Pod 的 UID、容器 ID 和重启数与操作前一致，已按创建 UID 核对后清理该终态临时 Pod。

初版 QoS 采集器把容器查询失败压成 registered/active=false，可能误写成实际未注册/未激活。现改为 unavailable、对应状态为 null，并保留读取错误；预检明确拒绝查询不可用状态。本次管理通路恢复不构成业务性能或 QoS 验收，恢复快照后仍须复查通路、接入和真实业务。

证据见 [管理连接诊断](results/20261119-r3-native-qos/k3s-tunnel-diagnostics.json)、[会话读取错误](results/20261119-r3-native-qos/post-snapshot-session-diagnostics.json)、[受控操作](results/20261119-r3-native-qos/vm3-agent-reconnect.json)、[原维护任务状态](results/20261119-r3-native-qos/vm3-reconnect-task-status.json)、[临时任务清理及原 Pod 比较](results/20261119-r3-native-qos/vm3-reconnect-final.json)及[演练前健康基线](results/20261119-r3-native-qos/drill-baseline.json)。

---

# PS-016：OAI UPF 与现有单 CNI、策略路径及测量工具的适配

2026-11-20，适用 R3.S5。候选固定为 OAI `51aaa508`，实际控制面为 PCF `df6c0daa`、SMF `2232d299`。当前问题、修复与原始材料均归入 [本次验证目录](results/20261120-r3-native-qos-validation/)，业务结论统一见[在线编排模块](docs/online-nf-orchestration.md#原生-qos-替换与受控验证2026-11-20)。

- **原环境的状态残留。** UE 仍显示注册和会话激活，实际 Ping 全丢；gNB 已报 `AMF context not found with id: 0`。重建接入时还发现新旧 gNB 同时存活的退出窗口会再次破坏上下文，因此先停止旧接入、等待退出，再依次启动 gNB、UE。真实双 UE 业务恢复后才切换候选。外部最初触发原因未归因，不能仅凭关机历史下结论。见 `stale-access-recovery.json`、`original-forwarding-recovered.json`。
- **构建与下载。** Windows Git archive 首次导出带 CRLF，Linux shebang 无法执行；改为强制 LF 从固定 Git 对象导出。Docker Hub 和 Git clone 下载曾失败，改用固定 Digest 的 Ubuntu 官方 ECR 镜像，以及校验提交与哈希的官方 GitHub 源码缓存；保持 TLS 验证。构建失败日志保留，后续构建及源补丁重放单独记录。归档器拒绝依赖缓存不完整的情况。
- **策略输入和默认路径。** 直接插入 Mongo 的整数字段被编码成 BSON int32，而部署的 PCF 断言 float64；修正类型后又遇到缺失配套计费记录引发的 nil 断言。本轮撤销该临时数据，使用正常 N5 策略授权接口。PCF 的无 SUPI 查询遍历可能覆盖前一个 UE 的匹配结果，请求须包含真实 SUPI 与当前 UE IP。SMF 的 `ContainsDNAI("")` 要求 UPF 的 DNAI 列表为空，原列表仅含 `mec`，使无路由变更的专用 PCC 规则找不到路径；窗口内临时移除该列表，保留原配置用于收尾恢复。见 `control-gbr-diagnostic.json`、`smf-default-path-adaptation.json`、`af-policy-create-fix1.json`。
- **跨节点 N3 回程。** 上行已解封并 NAT 出网，回包进入 N6 后被丢弃。源码与 BPF 表共同证明：控制代码把下一跳网关 IP 作为 ARP 表键，封装代码却按 gNB IP 查找。临时添加正确键后 Ping 立即恢复，再将键修复写入源码补丁。另修复 N6 TC 对无 QoS 元数据报文的误丢弃，并用显式 SKB XDP 模式适配 Pod 内 veth；未修改宿主机 CNI 接口、宿主机路由或 gtp5g 模块。见 `candidate-first-packet-diagnostic.json`、`candidate-n3-key-diagnostic.json` 及 `source-replay-check.json`。
- **共享调度。** 原候选按虚拟网卡标称 10 Gbps 为每个会话建立父类，不能据此证明共享瓶颈下的保底。本轮增加可选的 UPF 内部测试链路容量和全局预算，流的 GBR/MBR 仍来自 PFCP QER；无 GBR 的流不再取 80% MBR 充当保障值。该补丁只验证当前双 UE 下行场景，不能外推为完整准入控制、任意规模或无线 SLA。
- **媒体组件在线修改。** `competition-02` 中 N5 PATCH 返回 200，但 SMF 保留旧 PCC 规则，新增流与旧规则并存；撤销应用会话后，先前遗留规则仍可能生效。旧采集脚本的 `ok` 只表示完成执行和容器稳定，独立审计明确拒绝其作为 QoS 通过证据，见 `competition-02-audit.json`。本轮不更换控制面，重新建立干净 PDU 会话后，改用部署版本支持的删除/新建接口组合，并要求观察到旧原生 GBR 类消失后才继续；接收速率、角色交换与撤回恢复分别验证。该替代路径不等于 PATCH 或无缝更新已修复。
- **测量口径。** 当前 iproute2 的 HTB 类打印忽略 `-j`，改保存原始文本；`competition-01` 作为采集失败保留。`iperf3 -O 2` 的接收汇总出现预热时间与有效接收字节口径不一致，`competition-02` 留作诊断，正式复测取消预热参数，直接使用完整接收窗口，并核对字节、秒数和速率。不能把诊断批的低估值或重新换算结果混入正式成绩。

恢复虚拟机快照未在本轮得到验证；本次受控还原配置和业务回归不等于快照恢复演练。后续窗口开始时须同时核对 Pod/会话状态与真实业务，不能只看 Ready 或 `PS-ACTIVE`。


**模拟接入时延补充（同日，仍属 R3.S5）。** 三批迭代的故障与修复保存在[时延验证目录](results/20261120-r3-native-qos-latency/)，结果统一见[方向模块](docs/online-nf-orchestration.md#模拟接入时延与原生排队验证2026-11-20)。

- **带宽预留不能直接消除积压。** 原候选在 10 Mbps 共享负载下仍有近秒级成功响应及大量 1 秒连接/回显截止失败。先由 UPF 的 QER 类生命周期创建/撤销 `fq_codel`，成功响应 P99 降至数十毫秒，但仍有约 1%–4% 小请求失败。该改变保留 PFCP 信令中的 GBR/MBR，排队参数本身不是 5QI/PDB 或时延 SLA。
- **GTP 隧道使内层业务聚在同一排队桶。** 只加叶队列时，多次请求下队列 `new_flow_count` 仍为 1。对本次生成的 IPv4/GTP-U/PDU 容器布局，原生 TC 分类器根据内层地址、协议及 TCP/UDP 端口设置流哈希；运行镜像的程序与 BPF 对象均与补丁重放/编译输入一致。复测出现多内层流激活，成功小请求 P99 大幅下降，带宽角色交换保留。此处不覆盖任意 GTP 扩展头、IPv6、分片或上行。
- **残余失败保留。** 最终 `run-03/gbr-6-2/round-1.json` 的 UE2 有 3 次 `connect_timeout`，各约 1 秒；最终批另有 6/4,500 个 ICMP 回包未收到。具体丢失点、迟到与触发原因尚未逐包归因，不能直接归为哈希碰撞或全部算作链路丢包，也不能把成功请求的 P99 当作含失败请求的上界。后续须补关联 SYN/SYNACK、内层流与队列的细粒度证据，再推进时延合同和长期验证。
- **测量和审计语义修正。** UE 镜像缺少高精度 Perl 模块，使用临时静态 C 客户端，单调时钟、50 ms 人工延时、错误载荷和 1 秒超时检查通过。首批 `ping -c 150 -w 17` 在有截止时间时按回包目标等待，拥塞下可发送超过 150 次；按原始实际发/收数对账，后两批移除 `-w` 并固定发送 150 次。策略替换后 QFI 可由 2 递增为 3；接收端排空可超过 25 秒，须核对真实时间与字节而非硬截断；加入叶队列后类输出增加 `leaf` 字段。初版审计拒绝文件保留，修正这些解析假设后重审，未改原始业务结果；成功回包字节从 64 篡改为 63 的独立副本仍被拒绝。上行经代理的结束等待也可能拉长接收汇总，本轮恢复检查采用完整字节送达，不报稳态上行速率。

三个窗口均完成配置恢复及真实业务回归；最终节点、原配置/镜像/内核、空闲队列与原路由正常。运行时临时资源与自有进程已清理，固定镜像和原始材料保留。所有结论仍限于当前模拟路径，不记为无线 SLA、正式两关或虚拟机快照恢复演练通过。


**常驻采用与兼容性补充（同日）。** 用户接受现有样本中的少量异常作为开发基础，常驻采用原生 UPF，无缝更新暂缓。实施与证据归入[常驻底座](docs/online-nf-orchestration.md#原生-qos-常驻开发底座2026-11-20)及[采用目录](results/20261120-r3-native-qos-promotion/)。

- **同 Pod 重启的网络残留。** 原测试入口只适合新建 Pod 的网络命名空间；常驻需要处理容器退出后仍在的自有 veth、路由及队列。增加地址/类型核对后重建自有网络，NAT 使用先查后加。首次重启检查误将 `src=10.60.0.0, srclen=16` 视为外来路由，150 秒内未恢复后自动还原原 UPF；失败采用记录保留。修复前缀标准化后，同镜像隔离容器连续初始化两次、NAT 单条及两条自有路由检查通过，实机同 Pod 容器重启 0→1 后会话/业务/原生策略复验通过。临时诊断尝试使用未缓存镜像而未完成，随失败 Pod 删除，未留下新运行后端。
- **原生运行态不能用 gtp5g 的旧开关代替。** 新校验器核对固定镜像、配置、N3/N6 BPF 和 QER 父类；登记新基线后若回到旧 UPF 会报漂移。历史 Helm apply 被阻止直接覆盖常驻基线；旧 Chart/Values 与原配置备份保留。兼容代码改动对应的共享 CNF 工具哈希已显式更新，新工具和开发配置纳入受控输入。
- **内存路径与接口计数不同。** 特权 UPF 暴露完整 cgroup v2 层级，根目录没有 `memory.current`；按 `/proc/self/cgroup` 定位当前容器自己的计数，继续执行 512 MiB 保护，不用宿主机总量或默认零替代。当前业务内层边界为 `upfdata`，计数和观测台标明 N6 veth 开销，不拿外层 eth0 总量冒充用户 IP 流量。
- **旧代理保障与原生底座隔离。** 当前 compose/online/feedback 的外部 `tc` 写入会在原生基线上被拒绝。不加外部限速的固定路由/发流/恢复回归仍可执行，按当前共享链路的连通和路径验证，不延用旧无约束双 UE 各 10 Mbps 的通过判据。原生 Agent 保障适配另行开发，没有把旧代理限速改名为原生保障。

第二次采用通过 24 个业务窗口及独立审计后常驻保留新 UPF，固定路由工具和观测台回归通过，最终 3 节点/24 Pod 正常，维护窗口/守护已关闭。原 free5GC 可通过当次私有备份和显式回退入口恢复；这些结论不是虚拟机快照恢复、无缝切换或新增时延 SLA 通过。
