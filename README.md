# RK3588 智能网关

面向工业现场数据采集、边缘 AI 检测、协议转换与安全上云的 ARM 网关项目。  
目标平台：ATK-DLRK3588（RK3588，Ubuntu 22.04.5，Linux 6.12.69）。

> 当前版本：**v1.3.2**（应用/OTA 与整机镜像 `1.3.2-20261217` 一致），内核 `6.12.69 #5`，静态资源 v3.22，MySQL 8.0.46，Apache-2.0 许可证。
> 真机状态：整机重烤、刷机、现场恢复、IMX415 自动曝光、协议接入入口、OPC UA 依赖固化与真机启用、OTA 携带依赖升级/回滚闭环与 v1.3.1 服务名全中文已实测；全量 P0 **41/41** 通过，API 76 条，配置页 15 个（2026-12-17）。

> **公开仓库说明**：本仓库是脱敏后的公开快照，仅包含源码、文档与测试；`.plan-mode/`、`.planwork/`、`logs/`、内部进度总览、现场数据、私有发布产物与站点备份不随仓库提供。`docs/08-使用说明.md` 中的现场口令已替换为占位符，部署时请自行设置强口令。本仓库以 Apache-2.0 许可证发布（见 [LICENSE](LICENSE)）；仓库地址：https://github.com/Coolyangdan/rk3588-gateway。

## 1. 项目定位

RK3588 智能网关部署在工业设备与上层平台之间，负责把现场传感器/从机的数据采集出来，在本地完成规则判断、报警、AI 视觉检测和数据缓存，再通过 MQTT、Modbus TCP、OPC UA 等协议向上层系统提供数据；同时提供现场触摸屏与浏览器两种管理入口。

它解决的核心问题：

- **现场接入**：Modbus TCP/RTU 从机采集、MQTT 从机接入、Modbus TCP 从站、OPC UA Server、MQTT 下行命令；
- **边缘智能**：IMX415 实时相机 + RKNN 推理，按阈值/连续 NG 规则产生检测事件；
- **可靠运行**：队列削峰、断网续传、MySQL 业务库、全量备份、看门狗与审计哈希链；
- **交付与安全**：HTTPS、MQTT TLS/mTLS、三类 IPv4 白名单、有状态/无状态网络隔离、签名 OTA、120 秒确认回滚；
- **现场易用**：Web 管理端 + 800×1280 板端 HMI，支持 PIN 锁屏、息屏唤醒、批量报警处置。

## 2. 当前能力

| 领域 | 能力 |
|---|---|
| 采集与控制 | Modbus TCP/RTU 采集、多从机、点表映射、轮询、控制安全值/回读/心跳 |
| 协议互通 | MQTT 上云、MQTT 从机接入、MQTT 下行命令、Modbus TCP 从站、OPC UA Server |
| 规则与报警 | 阈值、连续 NG 规则；三级严重度；报警确认/清除/筛选；webhook 通知 |
| 边缘 AI | RKNN 推理、相机实时预览、AWB 偏绿修正、检测与相机两个独立开关 |
| 存储 | MySQL 8.0.46 业务库（用户/会话/审计/API 目录/历史/报警）、SQLite 上传队列、JSONL 导入 |
| 数据安全 | 审计日志与哈希链、API 调用记录、配置备份、全量备份包、日志轮转 |
| 网络安全 | 管理端 HTTPS、MQTT TLS/mTLS、管理/业务/转发三类白名单、stateful 防火墙、IPsec VPN |
| 运维与升级 | systemd 服务管理、健康巡检、Prometheus 指标、签名 OTA、OTA 应用/回滚、资源巡检、看门狗 |
| 人机交互 | 中文 Web（15 个配置页、76 条 API）、板端 HMI 8 页、角色权限、PIN 锁屏、息屏 |

## 3. 一分钟看懂架构

```text
现场设备(从机) ──Modbus TCP/RTU──┐
MQTT 从机 ─────MQTT──────────────┤
                                  v
                   ┌─────────────────────────────┐
                   │ 采集/协议层                  │
                   │ gateway-control              │
                   │ gateway-modbus-slave         │
                   │ gateway-mqtt-ingest          │
                   │ gateway-opcua / mqtt-cmd     │
                   └───────────┬─────────────────┘
                               │ 事件 / 历史 / 报警 / 队列
                   ┌───────────v─────────────────┐
                   │ 业务与数据层                 │
                   │ 规则引擎 / 控制安全 / 队列    │
                   │ MySQL 8.0.46 + SQLite 队列    │
                   │ 审计 / 备份 / 健康巡检        │
                   └───────────┬─────────────────┘
                               │
                   ┌───────────v─────────────────┐
                   │ 上云/对外层                  │
                   │ gateway-uplink (MQTT)        │
                   │ Modbus TCP 从站 / OPC UA     │
                   └─────────────────────────────┘
                               ^
         Web 管理端(HTTP/HTTPS) ┼ 板端 HMI(Qt, 800×1280)
         gateway-web            └ board_ui (回环信任通道)
```

关键说明：

- **Web 管理端**：`gateway-web` 使用 Python 标准库 HTTP Server，托管静态页面和 76 条 API；无第三方 Web 框架、无 CDN、无 Node 运行时。
- **板端 HMI**：`board_ui/main.py` 为 Qt 界面，通过本机回环 + `X-GW-Board` 通道读取数据，不依赖外部网络。
- **业务数据**：业务库为 MySQL 8.0.46；SQLite 仅保留为断网/削峰上传队列。
- **配置**：单一 `/etc/gateway/config.yaml`，前端按 `webui/config_schema.py` 自动生成配置页，保存前校验、写前备份。

## 4. 两个入口

### 4.1 Web 管理端

- 地址：`http://<板端IP>:8080`，启用 HTTPS 后为 `https://<板端IP>:8443`；
- 默认管理口 `eth0`，管理白名单在「安全与证书」配置；
- 角色：`admin` / `engineer` / `viewer`，权限在服务端逐请求校验；
- 页面：总览、从机、报警中心、15 个配置页、服务与日志、远程诊断、网关集群、OTA、API 目录等；配置类页面收在 5 个带二级 tab 的入口（14 个配置 tab）加「用户与权限」独立页，15 个配置页均可经侧栏到达；「协议接入」位于「网络与上联」tab（`#/config/protocols`）；
- 凭据：管理员/MySQL/板端账号的部署说明见 [docs/08-使用说明.md](docs/08-使用说明.md)；公开快照中的现场口令已替换为占位符，真实凭据不写入仓库或文档。

### 4.2 板端 HMI

- 800×1280 竖屏，底部 6 个 Tab：总览 / 从机 / 检测 / 报警 / 设置 / 系统（另有详情、首次引导、锁屏页）；
- 设置页只开放 6 个白名单字段；报警页支持批量确认/清除，操作写审计；
- 支持 PIN 锁屏（连续 5 次错误锁 5 分钟）、息屏/触摸唤醒、高危报警弹窗；
- 实时检测页后台线程取帧/解码，防止推理或视频刷新卡住 GUI。

## 5. 版本基线（2026-12-17）

| 项 | 当前值 |
|---|---|
| 应用/OTA 版本 | `v1.3.2`（用户态 OTA；rootfs 整机镜像 `1.3.2-20261217` 同版） |
| rootfs 镜像 | `1.3.2-20261217`，built_at `2026-12-17T11:52:55+0800` |
| 内核 | `6.12.69 #5 SMP Tue Dec 15 20:53:17 CST 2026`（`xt_limit`/`xt_policy` 已内置 `=y`） |
| 操作系统 | Ubuntu 22.04.5 LTS，aarch64 |
| 数据库 | MySQL 8.0.46 |
| API / 配置页 | 76 条 / 15 个 |
| 静态资源 | v3.22（`app.css`/`app.js` 带版本参数，`Cache-Control: no-store`） |
| P0 验收 | 真机 41/41 |
| 版本关系 | rootfs 整机镜像为 `1.3.2-20261217`；应用/OTA 为 **1.3.2**（与镜像同版，OTA 携带完整 vendor 依赖）；应用版本由 `app_version()` 动态读取 `/opt/gateway/VERSION`，Web 页脚/`/api/version`/metrics/OTA 统一显示 1.3.2 |
| 许可证 | Apache-2.0（仓库根 `LICENSE`） |

发布产物、哈希与刷机/OTA 流程见 [docs/03-安装部署手册.md](docs/03-安装部署手册.md) §16–§17。

## 6. 仓库结构

```text
.
├── README.md
├── LICENSE                         # Apache-2.0
├── .gitignore
├── docs/                           # 9 篇文档 + 文档索引
│   ├── 00-项目说明.md              # 完整项目说明（老板/客户/接手工程师）
│   ├── 01-页面文档.md
│   ├── 02-API接口文档.md
│   ├── 03-安装部署手册.md
│   ├── 04-产品功能说明.md
│   ├── 05-技术栈与项目说明.md      # 技术栈 + 工程交接
│   ├── 06-数据模型.md
│   ├── 07-南北向接口说明.md
│   ├── 08-使用说明.md              # 公开版口令为占位符
│   └── README.md                   # 文档索引与阅读顺序
├── project/gateway/                # 网关源码、systemd、镜像构建/烘焙脚本
│   ├── control_service.py          # 采集与控制安全
│   ├── uplink_service.py           # MQTT 上云/队列上传
│   ├── detect_service.py / camera.py / detector.py  # 相机与边缘 AI
│   ├── webui/                      # 76 API、配置 schema、静态页面
│   ├── board_ui/                   # 板端 HMI
│   ├── systemd/                    # 22 个 unit/timer 文件
│   ├── image/                      # rootfs 烘焙、provision、preflight
│   └── install.sh                  # 安装脚本
└── tools/                          # 40 个 test_*.py + 文档/路由检查与通用工具
```

说明：

- 根 `README.md`、`docs/00-项目说明.md` 与 `docs/05-技术栈与项目说明.md` 是三份主交付：前者负责“一眼看懂/快速进入”，中者负责“完整说明/对外介绍/交接”，后者负责“技术栈与工程交接”。
- 公开仓库仅包含源码、文档与测试；内部计划/证据、站点备份、历史日志、构建与发布产物未随仓库提供。
- `docs/08-使用说明.md` 中的现场口令已替换为占位符；实际口令部署时设置，切勿提交真实凭据。对外汇报和客户文档可使用 `docs/00-项目说明.md` 与 `docs/04-产品功能说明.md`。

## 7. 部署与升级

### 7.1 两种路径

- **全量刷机**：将 `update-*.img` 写入板端 eMMC（RKDevTool 升级固件页，或既有刷机流程），用于干净首启/换板/恢复出厂；流程、镜像哈希与现场恢复见 [docs/03-安装部署手册.md](docs/03-安装部署手册.md) §16。
- **OTA 升级**：Web →「OTA 升级」或 `POST /api/ota/upload` 上传签名包，校验通过后应用到 `/opt/gateway` 并自动重启用户态；支持历史版本回滚。v1.3.2 OTA 包 `gateway-1.3.2.tar.gz` 8,189,971 B（sha256 `ef91c86f6634ec2c2377ed5a2688d67aaff5dbb14cec4f7d883da2e0f547d006`，1272 文件，含 17 个 wheel 解包出的 `/opt/gateway/vendor` 依赖）；上传体上限提升到 16MB（表单 base64、后端 `MAX_BODY=24MB`）；因 8.19MB 包超过旧 1.3.1 后端的 8MB 请求体限制（返回 HTTP 413），升级前须先刷 `1.3.2-20261217` 整机镜像或使用 1.3.2 服务端。v1.3.1 的历史 OTA `gateway-1.3.1.tar.gz`（311,994 B，sha256 `ade07ce5...`）保留。

### 7.2 关键命令

```bash
# 查看版本
cat /etc/gateway/image-release
cat /opt/gateway/VERSION

# 服务状态（核心）
systemctl status gateway-web gateway-control gateway-uplink gateway-detect
systemctl --failed

# 网络隔离/防火墙（root）
cat /etc/iptables/rules.v4
iptables-legacy -S FORWARD
cat /proc/net/ip_tables_matches

# 测试（在 PC 仓库根运行）
python tools/test_network_apply.py
python tools/test_webui.py
python tools/test_ota.py
```

### 7.3 发布原则

1. 代码变更先过本地回归，再走镜像/OTA 构建；
2. OTA 包含 `/opt/gateway` 用户态，内置版本文件与文件清单签名；
3. 改内核必须重编 `Image`/`boot.img` 并重烤镜像（内核源不入库，内部证据不随公开仓库提供）；
4. v1.3.0 已把协议接入侧栏入口、IMX415 自动曝光/增益、版本动态显示固化进整机镜像与 OTA；v1.3.1 在 1.3.0 镜像上通过用户态 OTA 更新（服务名全中文、静态 v3.21）；v1.3.2 把 OPC UA（asyncua 2.1.0）及完整依赖 17 个 wheel 固化进镜像 vendor、安装脚本与 OTA 包，重烤整机镜像 `1.3.2-20261217` 并刷机验证；后续镜像发布继续使用发布输入包重新烘焙并把 `GATEWAY_VER` 设置为对应版本。

## 8. 质量与测试

- **真机 P0**：41 项，最近一次 2026-12-17 全量通过（`total=41 nonzero=0`），覆盖编译、API 目录、Web 自检、HMI 离屏截图、部署健康、告警批量、网络隔离、白名单、mTLS、服务中文名、总览、OTA、VPN 等；
- **单元/集成测试**（仓库 `tools/`）：Web 149、相机 30、指标 6、映射 48、诊断 36、队列 14、集群 35、控制安全 18、安全应用 28、集成 26、网络 80、OTA 20、Modbus 从站 24、MQTT 命令 25、OPC UA 12、看门狗 9、审计链 10 等；故障注入 17 项；
- **文档检查**：`check_docs_counts.py` → `DOCS_76_OK`，`check_docs_consistency.py` → `C12_PASS routes=76 config_pages=15`，`test_api_catalog.py` → `OK routes=76 catalog=76`。

真实板端验收清单见 [docs/03-安装部署手册.md](docs/03-安装部署手册.md) §17；内部历史测试日志与索引不随公开仓库提供。

## 9. 文档导航

| 文档 | 适合谁 | 内容 |
|---|---|---|
| [README.md](README.md)（本文件） | 所有人 | 项目定位、架构、版本、仓库结构、快速入口 |
| [docs/00-项目说明.md](docs/00-项目说明.md) | 老板、客户、接手工程师 | 完整项目说明：背景/场景/能力/架构/交付/验收/风险/路线图 |
| [docs/01-页面文档.md](docs/01-页面文档.md) | 前端、测试、产品 | Web 与 HMI 页面布局、交互、字段、验收点 |
| [docs/02-API接口文档.md](docs/02-API接口文档.md) | 后端、集成、测试 | 76 条 API、认证、错误码、配置说明 |
| [docs/03-安装部署手册.md](docs/03-安装部署手册.md) | 运维、交付、现场 | 刷机、烘焙、OTA、升级回滚、验收清单、排障 |
| [docs/04-产品功能说明.md](docs/04-产品功能说明.md) | 产品、客户、售前 | 产品范围、功能矩阵、规格、安全设计、路线 |
| [docs/05-技术栈与项目说明.md](docs/05-技术栈与项目说明.md) | 开发、架构、接手工程师 | 技术栈、模块/代码地图、运行流程、测试与发布 |
| [docs/06-数据模型.md](docs/06-数据模型.md) | 后端、数据、运维 | 配置 15 段、MySQL 8 表、队列、保留/备份 |
| [docs/07-南北向接口说明.md](docs/07-南北向接口说明.md) | 集成、现场、客户 | Modbus/MQTT/OPC UA 主题、载荷、控制/告警/心跳 |
| [docs/08-使用说明.md](docs/08-使用说明.md) | 运维、现场 | 凭据操作（公开版为占位符）、配置页操作、HMI 使用、运维、FAQ |
| [docs/README.md](docs/README.md) | 文档维护者 | 文档索引、阅读顺序、维护规则与基线 |

## 10. 安全与边界

- 不把管理员/MySQL/root 口令、token、私钥复制到新文档或提交记录；
- 管理面仅暴露在管理网段：HTTP 8080、HTTPS 8443，由管理白名单与防火墙限制；生产建议启用 HTTPS；
- MQTT 生产启用 1883 仅回环账号 + 8883 双向证书（mTLS）；ACL 按 CN 授权；
- 现场已启用管理/业务/转发三类 IPv4 白名单；转发白名单启用时对未列出源显式 DROP，修改网络配置需 120 秒内确认否则自动回滚；
- 相机已支持用户态 IMX415 自动曝光/增益（配置字段 `detect.camera_auto_exposure`，目标亮度约 90、死区 8、约 0.5s 调整），低光下可自动提升曝光/增益；仍不是完整 3A，AWB 为预览层软件修正，极低光照或高速/频闪场景仍需现场补光与照度验收；
- 定位为**单机现场网关**：不做云端多租户、手机 App、视频长期录像、无限制的协议并发；对接入协议/从机数量按板端资源与现场验收为准。

## 11. 接手建议

1. 先读本文件 → [docs/00-项目说明.md](docs/00-项目说明.md) 了解全貌；
2. 做开发/改代码前读 [docs/05-技术栈与项目说明.md](docs/05-技术栈与项目说明.md) 与 [docs/01-页面文档.md](docs/01-页面文档.md)、[docs/02-API接口文档.md](docs/02-API接口文档.md)；
3. 上板/发布前读 [docs/03-安装部署手册.md](docs/03-安装部署手册.md) §16–§17（内部烘焙 runbook 不随公开仓库提供）
4. 查阅历史决策与实测记录（内部资料，不随公开仓库提供）；处理现场操作与账号读 [docs/08-使用说明.md](docs/08-使用说明.md)。

---

文档维护规则：改代码必须同步改文档；`docs/02` 必须与 API 注册表一致（76 条）；`docs/03` 必须保留刷机/构建/PIN/字体/自动登录关键字；旧变更记录中的历史数字保留不删。
