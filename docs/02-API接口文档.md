# 功能 API 接口文档

版本 0.21 · 2026-12-17 · 状态：实现基线（v1.3.2：API 契约与 76 个端点不变，OTA 上传请求体上限由 8MB 提升到 24MB（表单 base64 对应 16MB 包），超限返回 413 且消息带当前上限；`/api/version` 返回 1.3.2，静态 v3.22；v1.3.1：API 契约无变化，Web 前端服务名/操作提示/集群/审计对象全中文（静态 v3.21）；v1.3.0：新增 `detect.camera_auto_exposure` 配置字段；`/api/version`、metrics、diagnostics、OTA 统一读取 `/opt/gateway/VERSION`；服务端 `gateway-web` `[已实现]`，76 个端点；业务库 MySQL 8.0.46；v1.2.2 仅为 Web 静态布局修复，API 无变更；v1.2.1 内核内置 xt_policy/xt_limit，网络隔离有状态规则可用；v1.2.0 三类 IP/CIDR 白名单）

## 1. 概览

| 项 | 值 |
|---|---|
| Base URL | `http://<板端 IP>:8080`，默认 `http://192.168.10.48:8080`；启用 HTTPS 后为 `https://<板端 IP>:8443` |
| 协议 | HTTP/1.1；启用 HTTPS 时为 TLS 1.2+ 上的 HTTP/1.1（内网） |
| 默认端口 | 8080（HTTP，HMI/内网）；8443（可选 HTTPS，`security.web` 配置） |
| 数据格式 | 请求/响应均为 `application/json; charset=utf-8`；下载接口除外 |
| 认证 | 会话 Cookie + CSRF 头；板端回环通道除外 |
| 业务库 | MySQL 8.0.46 `127.0.0.1:3306/gateway`；用户、会话、审计、API 目录、历史、报警均在此 |
| 时间格式 | ISO 8601 带时区，如 `2026-12-09T19:40:00+08:00` |
| 版本 | 与镜像版本对齐，`GET /api/version` 返回 |
| 静态资源 | 同进程托管 `/`、`/app.js`、`/app.css`；无 CDN、无外链 |
| 进程 | `gateway-web.service`，root 运行，`Restart=always` |

设计约束：零第三方 Web 框架（仅 Python 标准库 + PyYAML）；所有写操作可审计；命令执行只走白名单。

## 2. 认证与权限

### 2.1 登录与会话

- `POST /api/auth/login` 成功后下发 `gw_session` Cookie：`HttpOnly; SameSite=Lax; Path=/; Max-Age=43200`。
- 会话与 CSRF token 存 MySQL `sessions` 表；登录成功写 `users.last_login_at`，失败累加 `users.failed_attempts`。
- 会话空闲 30 分钟过期，绝对有效期 12 小时；过期后任何 API 返回 401 `AUTH_REQUIRED`。
- 登录连续失败 5 次锁定该用户名 5 分钟，返回 423 `ACCOUNT_LOCKED` 与剩余秒数。
- 首次登录或管理员重置密码后，`must_change_password=true`；除 `POST /api/auth/change-password`、`POST /api/auth/logout`、`GET /api/me` 外，一律返回 403 `PASSWORD_CHANGE_REQUIRED`。

### 2.2 角色

| 角色 | 说明 | 权限 |
|---|---|---|
| `admin` | 管理员 | 全部端点 |
| `engineer` | 工程师 | 除数据库配置/用户/审计/系统设置/备份恢复/重启外的端点 |
| `viewer` | 普通用户 | 只读端点（GET），不含审计、用户、配置写、服务重启 |
| `board` | 板端本地通道 | `bootstrap`/`pin/verify`/报警批量写 + 只读接口 |

角色在服务端逐请求校验，不信任前端隐藏；`engineer` 访问 admin 端点返回 403 `FORBIDDEN`，`viewer` 调用写端点同样 403。

### 2.3 CSRF

- 登录响应与 `GET /api/me` 返回 `csrf_token`。
- 所有 `POST`/`PUT`/`DELETE` 必须带请求头 `X-GW-CSRF: <token>`，缺失或不匹配返回 403 `CSRF_INVALID`。
- `GET`/`HEAD` 不需要；板端回环通道（下文）豁免。

### 2.4 板端回环信任

板端 HMI 与服务端同机，无需用户登录：

- 来源必须是 `127.0.0.1` 或 `::1`；
- 必须带 `X-GW-Board: 1`；
- 只允许 `GET /api/health`、`GET /api/version`、`GET /api/overview`、`GET /api/slaves`、`GET /api/slaves/{id}`、`GET /api/slaves/{id}/history`、`GET /api/alerts`、`GET /api/config`、`GET /api/board/bootstrap`、`GET /api/system`、`GET /api/services`、`GET /api/network`、`GET /api/detect`；
- 写操作只允许 `POST /api/board/bootstrap`（第 8 节白名单字段）、`POST /api/board/pin/verify`（HMI 解锁校验）、`POST /api/board/alerts/ack` 与 `POST /api/board/alerts/delete`（HMI 报警批量确认/清除）；
- 非回环来源带 `X-GW-Board` 一律 403，防止远程伪造。

### 2.5 限流

| 范围 | 限制 |
|---|---|
| 登录 | 每 IP 每分钟 10 次 |
| 写操作 | 每会话每分钟 60 次 |
| 图片读取 | 每 IP 每分钟 120 次 |
| 其他 GET | 每会话每分钟 240 次 |

超限返回 429 `RATE_LIMITED`，带 `Retry-After`。

## 3. 通用约定

### 3.1 请求头

| 头 | 必需 | 说明 |
|---|---|---|
| `Content-Type: application/json` | 写操作 | 字符集 UTF-8 |
| `Cookie: gw_session=...` | 是 | 登录后自动携带 |
| `X-GW-CSRF` | 写操作 | 见 2.3 |
| `X-GW-Board: 1` | 板端 | 仅回环有效 |

### 3.2 响应包络

成功：

```json
{"ok": true, "data": {"...": "..."}}
```

失败：

```json
{"ok": false, "error": {"code": "VALIDATION_FAILED", "message": "字段校验失败", "fields": {"modbus.poll_interval": "必须在 0.2–60 之间"}}}
```

HTTP 状态码与 `error.code` 同时表达语义；前端以 `ok` 为准，禁止只判断 HTTP 200。

### 3.3 错误码

| code | HTTP | 含义 | 前端处理 |
|---|---|---|---|
| `AUTH_REQUIRED` | 401 | 未登录/会话过期 | 跳登录页 |
| `AUTH_FAILED` | 401 | 用户名或密码错误 | 提示，不区分哪个错 |
| `ACCOUNT_LOCKED` | 423 | 连续失败锁定 | 显示倒计时 |
| `PASSWORD_CHANGE_REQUIRED` | 403 | 首次登录未改密 | 跳改密页 |
| `FORBIDDEN` | 403 | 角色不足 | 403 卡片 |
| `CSRF_INVALID` | 403 | CSRF 缺失/不匹配 | 刷新页面重取 token |
| `NOT_FOUND` | 404 | 资源不存在 | 空状态 |
| `METHOD_NOT_ALLOWED` | 405 | 方法不支持 | 提示 |
| `VALIDATION_FAILED` | 422 | 字段校验失败 | 行内标红 `fields` |
| `CONFLICT` | 409 | 唯一性/版本冲突 | 提示重新加载 |
| `RATE_LIMITED` | 429 | 触发限流 | 按 `Retry-After` 重试 |
| `INTERNAL` | 500 | 服务内部错误 | 红色条 + 重试 |
| `UPSTREAM_UNAVAILABLE` | 503 | 依赖不可用（swanctl/control） | 显示“依赖未就绪” |
| `DB_UNAVAILABLE` | 503 | MySQL 不可用/连接超时 | 显示“数据库未就绪”，只读页降级 |
| `DB_MIGRATION_FAILED` | 503 | schema 版本不匹配 | 禁用写操作，提示联系管理员 |
| `PIN_INVALID` | 400 | PIN 格式错误（非 4–6 位数字）或自动锁参数越界 | 提示 4–6 位数字 / 0–120 分钟 |
| `PIN_MISMATCH` | 400 | 修改/清除时当前 PIN 不正确 | 提示重输当前 PIN |
| `PIN_WRONG` | 403 | 解锁 PIN 错误 | 显示剩余次数 `error.attempts_left` |
| `PIN_LOCKED` | 423 | 连续错误已锁定 | 按 `error.retry_after` 倒计时，`error.locked_until` 为 UTC ISO |
| `PIN_NOT_SET` | 400 | 尚未设置 PIN 却尝试解锁/改选项 | 提示先设置 PIN |

### 3.4 查询、分页与筛选

- 严重度筛选：`GET /api/alerts?severity=low|medium|high`（也接受 1/2/3）；响应 `data.items[].severity` 为 1/2/3。
- 分页：`?page=1&size=50`，`size` 最大 500；响应 `data.items`、`data.total`、`data.page`、`data.size`。
- 时间筛选：`?from=2026-12-09T00:00:00%2B08:00&to=...`。
- 排序：默认时间倒序；不接受任意字段排序，仅白名单字段。
- 文字筛选：`?q=` 只匹配名称/ID，最长 64 字符。

### 3.5 幂等与审计

- `POST /api/config/save`、`POST /api/services/{unit}/restart` 非幂等，前端防连点。
- 所有写操作写 MySQL `audit_logs`；每次 API 请求写 `api_calls`（路径、接口名、状态、耗时）；`GET /api/detect/frame` 为高频预览流，不记录。
- 审计/调用记录写失败不阻塞主操作，转 spool 并记录到 journal；审计只读，不提供删除端点。

## 4. 端点总表

| # | 方法与路径 | 权限 | 用途 |
|---|---|---|---|
| 1 | `GET /api/health` | 公共 | 存活与版本探测 |
| 2 | `GET /api/version` | 公共 | 版本与构建信息 |
| 3 | `POST /api/auth/login` | 公共 | 登录 |
| 4 | `POST /api/auth/logout` | 已登录 | 登出 |
| 5 | `POST /api/auth/change-password` | 已登录 | 修改密码 |
| 6 | `GET /api/me` | 已登录 | 当前用户与 CSRF |
| 7 | `GET /api/board/bootstrap` | 板端 | HMI 启动快照 |
| 8 | `GET /api/overview` | admin/engineer | 总览聚合 |
| 9 | `GET /api/slaves` | admin/engineer | 从机列表 |
| 10 | `GET /api/slaves/{id}` | admin/engineer | 从机详情 |
| 11 | `GET /api/slaves/{id}/history` | admin/engineer | 历史采样 |
| 12 | `GET /api/alerts` | admin/engineer | 报警列表 |
| 13 | `GET /api/config` | admin/engineer | 读取配置 |
| 14 | `GET /api/config/schema` | admin/engineer | 字段 schema |
| 15 | `GET /api/config/backups` | admin | 备份列表 |
| 16 | `POST /api/config/validate` | admin/engineer | 校验配置 |
| 17 | `POST /api/config/save` | admin/engineer | 保存配置 |
| 18 | `POST /api/config/apply` | admin/engineer | 重启生效服务 |
| 19 | `POST /api/config/restore` | admin | 恢复备份 |
| 20 | `GET /api/services` | admin/engineer | unit 状态 |
| 21 | `GET /api/services/{unit}/logs` | admin/engineer | unit 日志 |
| 22 | `GET /api/queue` | admin/engineer | 队列统计 |
| 23 | `POST /api/services/{unit}/restart` | admin/engineer | 重启 unit |
| 24 | `GET /api/system` | admin/engineer | 系统信息 |
| 25 | `POST /api/system/hostname` | admin | 改主机名 |
| 26 | `POST /api/system/timezone` | admin | 改时区 |
| 27 | `POST /api/system/ntp` | admin | 开关 NTP |
| 28 | `POST /api/system/reboot` | admin | 重启板卡 |
| 29 | `GET /api/network` | admin/engineer | 网络诊断 |
| 30 | `GET /api/vpn` | admin/engineer | VPN 状态 |
| 31 | `GET /api/vpn/catalog` | admin/engineer | 档位目录 |
| 32 | `POST /api/vpn/profile` | admin | 切换档位 |
| 33 | `POST /api/vpn/terminate` | admin | 终止连接 |
| 34 | `GET /api/detect` | viewer（板端回环免会话） | 检测状态 |
| 35 | `GET /api/detect/images/{name}` | viewer | 结果图片 |
| 36 | `GET /api/users` | admin | 用户列表 |
| 37 | `POST /api/users` | admin | 新建用户 |
| 38 | `PUT /api/users/{name}` | admin | 修改用户 |
| 39 | `DELETE /api/users/{name}` | admin | 删除用户 |
| 40 | `POST /api/users/{name}/reset-password` | admin | 重置密码 |
| 41 | `GET /api/audit` | admin | 审计与 API 调用记录 |
| 42 | `GET /api/meta/apis` | 已登录 | 功能接口目录 |
| 43 | `GET /api/system/db` | admin/engineer | MySQL 状态与表行数 |
| 44 | `POST /api/system/db/backup` | admin | 备份数据库 |
| 45 | `POST /api/board/pin/verify` | 板端 | HMI 解锁校验 PIN |
| 46 | `PUT /api/system/hmi-pin` | admin | 设置/修改/清除 HMI PIN |
| 47 | `POST /api/services/{unit}/start` | admin/engineer | 启动白名单服务 |
| 48 | `POST /api/services/{unit}/stop` | admin/engineer | 停止白名单服务 |
| 49 | `POST /api/alerts/delete` | admin | 按 id 批量删除报警（写审计） |
| 50 | `POST /api/board/alerts/ack` | 板端 | HMI 批量确认报警（写审计） |
| 51 | `POST /api/board/alerts/delete` | 板端 | HMI 批量清除报警（写审计） |
| 52 | `POST /api/vpn/apply` | admin | 切换 EAP-AKA/PSK/证书并重建隧道（失败回滚） |
| 53 | `POST /api/vpn/certs` | admin | 上传或板端生成 VPN 证书 |
| 54 | `GET /api/security` | admin | 安全与证书状态（脱敏） |
| 55 | `POST /api/security/apply` | admin | 应用 HTTPS / MQTT TLS / 账号与 ACL |
| 56 | `POST /api/security/cert` | admin | 生成或上传 Web 证书 |
| 57 | `GET /api/diagnostics` | viewer | 远程诊断汇总（主机/服务/队列/从机/检查） |
| 58 | `POST /api/diagnostics/probe` | engineer | 只读探测单台从机，返回原始寄存器与工程量 |
| 59 | `POST /api/diagnostics/check` | engineer | 全量诊断检查，可选批量探测从机 |
| 60 | `POST /api/diagnostics/ping` | engineer | Ping 指定 IPv4/主机名（固定 4 包，只读） |
| 61 | `GET /api/diagnostics/export` | admin | 导出脱敏诊断 JSON |
| 62 | `GET /api/fleet/info` | admin | 集群 peer 身份（X-Fleet-Token） |
| 63 | `GET /api/fleet/status` | admin | 批量探测 peer 状态（5 秒缓存） |
| 64 | `POST /api/fleet/action` | admin | 批量巡检/诊断/重启/配置预览/下发/回滚 |
| 65 | `POST /api/network/apply` | admin | 生成并应用网络隔离规则（可 dry-run） |
| 66 | `POST /api/network/confirm` | admin | 确认新策略并取消自动回滚 |
| 67 | `POST /api/network/rollback` | admin | 立即回滚到应用前规则 |
| 68 | `GET /api/ota` | admin | OTA 当前版本、状态与历史 |
| 69 | `POST /api/ota/upload` | admin | 上传签名包并安装（延迟重启） |
| 70 | `POST /api/ota/rollback` | admin | 回滚到上一个可用版本 |
| 71 | `GET /api/protocols` | engineer | 协议服务状态（Modbus/OPC UA/MQTT 下行） |
| 72 | `GET /api/audit/verify` | admin | 校验审计日志哈希链 |
| 73 | `GET /api/metrics` | admin/engineer | 运行指标快照（Prometheus 导出用） |
| 74 | `GET /api/system/backups` | admin | 全量备份列表 |
| 75 | `POST /api/system/backup` | admin | 立即生成全量备份（可选含 MySQL） |
| 76 | `GET /api/detect/frame` | viewer（板端回环免会话） | 相机实时预览 JPEG（只读缓存） |

> 板端写通道 `POST /api/board/bootstrap` 与第 7 项同路径，见 5.3 节。

## 5. 端点详情

### 5.1 公共与认证

#### GET /api/health

- 权限：公共（无需登录）。
- 参数：无。
- 响应：`{"ok":true,"data":{"status":"ok","uptime_s":12345,"version":"0.1.0","device_id":"rk3588-gw-001","board":true}}`。
- 说明：只依赖进程内存与 os-release，不查数据库，保证 50ms 内返回；用于登录页页脚与监控探活。
- 错误：无。

#### GET /api/version

- 权限：公共。
- 响应：`{"ok":true,"data":{"version":"1.3.2","build":"2026-12-17","commit":"dev","image":"rk3588-gateway-1.3.2"}}`。
- 说明：应用版本由 `common.app_version()` 从 `/opt/gateway/VERSION` 读取（缺失时回退 `APP_VERSION=1.3.2`）；构建信息只在镜像发布时存在，开发镜像返回 `dev`。

#### POST /api/auth/login

- 权限：公共。
- 请求：

| 字段 | 类型 | 必需 | 说明 |
|---|---|---|---|
| `username` | string | 是 | 3–32 字符 |
| `password` | string | 是 | 1–128 字符 |

- 响应：`{"ok":true,"data":{"username":"admin","role":"admin","must_change_password":false,"csrf_token":"…"}}` + `Set-Cookie`。
- 错误：`AUTH_FAILED`（401，剩余次数在 `data.remaining` 里不带出用户是否存在）、`ACCOUNT_LOCKED`（423，`data.retry_after_s`）、`RATE_LIMITED`（429）。
- 审计：成功/失败都记录（失败只记用户名与 IP）。

#### POST /api/auth/logout

- 权限：已登录。
- 响应：`{"ok":true,"data":{"logged_out":true}}`，同时使 Cookie 失效。
- 说明：幂等；未登录调用也返回成功。

#### POST /api/auth/change-password

- 权限：已登录。
- 请求：`{"old_password":"…","new_password":"…"}`。
- 校验：新旧不同；新密码 ≥10 位且含四类字符中至少三类；旧密码错误返回 403 `AUTH_FAILED`。
- 响应：`{"ok":true,"data":{"changed":true,"relogin_required":true}}`，并使所有会话失效。
- 审计：记录操作，不记录密码。

#### GET /api/me

- 权限：已登录。
- 响应：`{"ok":true,"data":{"username":"admin","role":"admin","must_change_password":false,"csrf_token":"…","last_login":"2026-12-09T18:00:00+08:00"}}`。
- 说明：页面启动时调用，拿角色与 CSRF token。

### 5.2 板端与总览

#### GET /api/board/bootstrap

- 权限：板端回环通道（`X-GW-Board: 1`）。
- 响应：

```json
{"ok":true,"data":{
  "device":{"id":"rk3588-gw-001","site":"factory-A","time":"2026-12-11T16:20:00+08:00"},
  "host":{"hostname":"ATK-DLRK3588","kernel":"6.12.69","uptime_seconds":81711,
          "cpu_count":8,"cpu":{"count":8,"percent":2.7,"loadavg":[0.10,0.16,0.21]},
          "loadavg":[0.10,0.16,0.21],
          "memory":{"total_bytes":16720760832,"available_bytes":11385815040,"used_bytes":5334945792,"used_percent":31.9},
          "disk":{"total_bytes":118444101632,"used_bytes":5595594752,"free_bytes":112848506880,"used_percent":4.7}},
  "slaves":[{"id":"slave-1","name":"主从机","mode":"tcp","online":false,
             "connection":"unreachable","last_ts":"2026-12-10T17:37:31",
             "values":{"temperature":null,"pressure":null},"level":0,"error":null}],
  "alerts":[],"services":[{"unit":"gateway-web","name":"网页服务","active":"active","enabled":true}],
  "db":{"ok":true,"detail":"正常"},"pin":{"enabled":false},
  "config":{"modbus":{},"detect":{},"rules":{},"gateway":{}}
}}
```

- 说明：HMI 启动与每 5s 刷新读取；`host` 为 `HostSummary`（见第 7 节），`memory/disk` 均为字节；`slaves[].connection` 只有 `online`/`unreachable`（UI 显示“在线/未接入”）；`pin` 对象见第 7 节，HMI 据此决定是否显示锁页；`config` 只暴露白名单字段。
- 降级：主机资源采集失败时 `host` 为 `{}` 或对应子字段为 `null`，不影响 devices/slaves 返回。

- **同路径 POST**：`POST /api/board/bootstrap`，体 `{"settings":{"poll_interval":0.5,"conf_thres":0.6}}`，权限同为板端回环通道；只允许写白名单字段（见第 8 节），返回 `{"ok":true,"data":{"changed":["modbus.poll_interval","detect.conf_thres"],"acked":0}}`。越权字段返回 403 `FORBIDDEN` 并在 `fields` 指明；无变化时 `changed=[]`（不写配置、不重启服务）；检测相关变更会自动重启已 active 的 `gateway-detect`。HMI 无会话、仅凭 `X-GW-Board: 1` 回环调用。

#### POST /api/board/pin/verify

- 权限：板端回环通道（`X-GW-Board: 1`）。
- 请求：`{"pin":"246810"}`。
- 成功：`{"ok":true,"data":{"enabled":true,"view_required":true,"autolock_minutes":0,"locked":false,"locked_until":null,"updated_at":"2026-12-11T08:50:00Z"}}`。
- 失败：未设置 400 `PIN_NOT_SET`；格式错 400 `PIN_INVALID`；PIN 错 403 `PIN_WRONG`（`error.attempts_left` 剩余次数）；连续错 5 次 423 `PIN_LOCKED`（`error.locked_until` UTC ISO、`error.retry_after` 秒）。
- 说明：PIN 仅存于服务端 `/etc/gateway/hmi-pin.json`（`0600`，PBKDF2 哈希），HMI 不落任何明文；校验成功清零失败计数与锁定时间，锁定状态落盘，服务重启不能绕过；服务不可达时 HMI 保持锁定态（错误包络见 3.2）。

#### POST /api/board/alerts/ack

- 权限：板端回环通道（`X-GW-Board: 1`）。
- 请求：`{"ids":[2009,2010]}`（1–200 个正整数，自动去重）。
- 成功：`{"ok":true,"data":{"requested":2,"acked":2}}`；`acked` 为实际更新行数，已确认或已删除的 id 计入 `requested` 但不重复更新。
- 失败：`ids` 缺失/非数组/非法值/超过 200 个 → 400 `VALIDATION_FAILED`；MySQL 不可用 → 503 `DB_UNAVAILABLE`。
- 说明：只在本机回环生效；把勾选报警标记为已确认（`acknowledged_by='board'`），写审计 `board.alerts.ack`；HMI 报警页「确认选中」调用。

#### POST /api/board/alerts/delete

- 权限：板端回环通道（`X-GW-Board: 1`）。
- 请求：`{"ids":[2011]}`（1–200 个正整数，自动去重）。
- 成功：`{"ok":true,"data":{"requested":1,"deleted":1}}`；只删勾选 id，不可恢复。
- 失败：同 ack（400 `VALIDATION_FAILED` / 503 `DB_UNAVAILABLE`）。
- 说明：HMI 报警页「清除选中」调用，删除前需二次确认；PIN 已启用且未解锁时 HMI 先要求解锁；写审计 `board.alerts.delete`。

#### GET /api/overview

- 权限：admin/engineer。
- 响应：聚合对象，字段见第 7 节 `Overview`。
- 说明：单次返回首页所需全部数据，避免页面发 6 个请求；内部并发读取，总超时 1.5s，依赖失败时对应字段为 `null` 并带 `warnings`。

### 5.3 从机与报警

#### GET /api/slaves

- 权限：admin/engineer（板端只读允许）。
- 参数：`online`（true/false）、`q`。
- 响应：`{"ok":true,"data":{"items":[Slave],"total":2}}`。
- 说明：数据来自 `slaves.json`；文件不存在时返回空列表与 `warnings:["运行态未生成"]`。

#### GET /api/slaves/{id}

- 权限：admin/engineer。
- 响应：`{"ok":true,"data":Slave}`。
- 错误：`NOT_FOUND`（从机不存在或未配置）。

#### GET /api/slaves/{id}/history

- 权限：admin/engineer。
- 参数：`minutes`（1–1440，默认 10）、`step`（秒，默认 5）。
- 响应：`{"ok":true,"data":{"items":[{"ts":"…","temperature":25.1,"pressure":0.3,"level":0}],"truncated":false}}`。
- 说明：读 MySQL `slave_history`（`(slave_id, ts)` 索引），最多返回 2000 点；超出置 `truncated=true`；保留 30 天。

#### GET /api/alerts

- 权限：admin/engineer。
- 参数：`severity`（1/2/3 或 low/medium/high）、`ack`（0=仅未确认，1=全部）、`limit`（默认 100，最大 1000）、`offset`；`from`/`to`/`slave_id` 为可选兼容参数。
- 响应：`{"ok":true,"data":{"items":[Alert],"total":3,"limit":100,"offset":0}}`。
- 说明：读 MySQL `alerts`（含 `active`/`acknowledged_at`、`severity`），按 id 倒序分页；保留 365 天，由每日清理任务删除到期记录。

#### POST /api/alerts/delete

- 权限：admin。
- 参数：`{"ids":[1,2,3]}`（必填，1–1000 个正整数，重复自动去重）。
- 响应：`{"ok":true,"data":{"requested":3,"deleted":2}}`；`deleted` 为实际删除行数，id 已不存在时不报错。
- 说明：仅删除勾选的记录，不提供“清空全部”；写审计 `alerts.delete`，detail 记录 requested/deleted。
- 错误：400 `VALIDATION_FAILED`（ids 为空/非数组/含非正整数/超过 1000）；503 `DB_UNAVAILABLE`。

### 5.4 配置

#### GET /api/config

- 权限：admin/engineer。
- 响应：`{"ok":true,"data":{"path":"/etc/gateway/config.yaml","mtime":"…","config":{…},"compat":{"single_slave":true}}}`。
- 说明：`config` 为解析后的对象；`compat.single_slave` 表示当前走顶层 modbus 兼容模式。

#### GET /api/config/schema

- 权限：admin/engineer。
- 响应：`{"ok":true,"data":{"sections":[…],"fields":[{"path":"modbus.poll_interval","type":"float","default":1.0,"min":0.2,"max":60,"unit":"秒","editable":true,"service":"gateway-control"}]}}`。
- 说明：页面按 schema 渲染表单；后端校验使用同一份定义，避免前后端漂移。

#### GET /api/config/backups

- 权限：admin。
- 响应：`{"ok":true,"data":{"items":[{"name":"config-20261209-190000.yaml","ts":"…","size":1234,"summary":"modbus.poll_interval: 1.0 → 0.5"}],"keep":30}}`。

#### POST /api/config/validate

- 权限：admin/engineer。
- 请求二选一：`{"data":{…}}`（表单对象）或 `{"text":"<yaml>"}`（高级模式）。
- 响应：`{"ok":true,"data":{"valid":true,"normalized":{…},"diff":[{"path":"modbus.poll_interval","old":1.0,"new":0.5}]}}`。
- 失败：422 `VALIDATION_FAILED`，`fields` 为 `路径 → 原因`。
- 说明：只校验不落盘；`probe` 字段可选（`modbus` 连接测试），失败只警告不阻断。
- 枚举字段接受原生值与等价字符串（如 QoS `1` 或 `"1"`、波特率 `9600` 或 `"9600"`），服务端按 schema 归一化为原生类型后落盘。

#### POST /api/config/save

- 权限：admin/engineer。
- 请求：同 validate；可选 `{"dry_run":true}`。
- 响应：`{"ok":true,"data":{"saved":true,"backup":"config-20261209-190500.yaml","diff":[…],"hints":["gateway-control"],"restart_required":true}}`。
- 语义：校验 → 备份当前文件 → 写临时文件 → fsync → `os.replace` 原子替换 → 返回 hints；任一步失败旧文件不变。
- 错误：422 校验失败、409 文件被并发修改（`CONFLICT`）、500 IO 失败。

#### POST /api/config/apply

- 权限：admin/engineer。
- 请求：`{"units":["gateway-control"]}`，unit 只允许 `gateway-control`、`gateway-uplink`、`gateway-detect`、`gateway-mqtt-ingest`、`mysql`、`mosquitto`。
- 响应：`{"ok":true,"data":{"restarted":["gateway-control"],"failed":[]}}`。
- 说明：逐个 `systemctl restart`，间隔 300ms；失败不中断后续，返回失败列表。

#### POST /api/config/restore

- 权限：admin。
- 请求：`{"name":"config-20261209-190000.yaml"}`。
- 响应：`{"ok":true,"data":{"restored":true,"backup_current":"config-20261209-191000.yaml","hints":["gateway-control","gateway-uplink"]}}`。
- 说明：先校验目标文件，再把当前配置备份，最后替换；文件名必须匹配 `^config-[0-9]{8}-[0-9]{6}\.yaml$`，防路径穿越。

### 5.5 服务与队列

#### GET /api/services

- 权限：admin/engineer。
- 响应：`{"ok":true,"data":{"items":[{"unit":"gateway-control","name":"网关主控","active":"active","enabled":true,"since":"…","restarts":2,"main_pid":1234}]}}`；`name` 为固定中文展示名（未登记 unit 为“其他服务”），HMI 与 Web 均只显示中文名，不再显示原始 unit；API、日志路径与系统操作仍使用原始 unit。
- 说明：白名单固定 9 个 unit（`gateway-control`/`gateway-uplink`/`gateway-detect`/`gateway-mqtt-ingest`/`gateway-web`/`mysql`/`mosquitto`/`strongswan`/`gateway-health`）；`systemctl show` 解析，不执行任意命令。

#### GET /api/services/{unit}/logs

- 权限：admin/engineer。
- 参数：`lines`（1–500，默认 200）、`since`（可选）。
- 响应：`{"ok":true,"data":{"unit":"gateway-control","lines":["…"],"truncated":false}}`。
- 说明：`journalctl -u <unit> -n <lines> --no-pager -o short-iso`；unit 不在白名单返回 400 `VALIDATION_FAILED`。

#### GET /api/queue

- 权限：admin/engineer。
- 响应：`{"ok":true,"data":{"rows":12,"bytes":4096,"oldest_ts":"…","max_rows":50000,"db_path":"/var/lib/gateway/queue.db","disk_free_mb":98304}}`。
- 说明：SQLite 只读查询 `count(*)`/`min(ts)`，超时 1s。

#### POST /api/services/{unit}/restart

- 权限：admin/engineer。
- 响应：`{"ok":true,"data":{"unit":"gateway-control","restarted":true}}`。
- 说明：非白名单 unit 400；重启后 200ms 再查一次状态，失败返回 503 `UPSTREAM_UNAVAILABLE`。

#### POST /api/services/{unit}/start

- 权限：admin/engineer。
- 响应：`{"ok":true,"data":{"unit":"gateway-detect","started":true,"config_synced":true}}`。
- 说明：仅 `strongswan`/`gateway-detect`/`gateway-uplink`；其余 400 `SERVICE_NOT_TOGGLEABLE`；启动后 200ms 复查，失败 503。
- `config_synced` 表示是否同步写了 `config.yaml` 的 `vpn.enabled`；`gateway-detect` 的启停只操作进程、不回写 `detect.enabled`/`detect.camera_enabled`，成功时该字段为 `true`（表示无需同步配置），检测/相机开关由检测页或 `config/save` 控制。

#### POST /api/services/{unit}/stop

- 权限：admin/engineer。
- 响应：`{"ok":true,"data":{"unit":"strongswan","stopped":true,"config_synced":true}}`。
- 说明：白名单与 start 相同；停止 `gateway-uplink` 只影响上云，本地采集继续；`gateway-detect` 停止只停检测服务进程，不修改检测/相机配置开关（Web 对运行中的 `gateway-detect` 不提供停止按钮，仅在 inactive 时提供启动）；审计 `service.start`/`service.stop`。

### 5.6 系统与网络

#### GET /api/system

- 权限：admin/engineer。
- 响应：`{"ok":true,"data":{"hostname":"rk3588-gateway","os":"Ubuntu 22.04.5 LTS","kernel":"6.12.69","arch":"aarch64","uptime_s":12345,"mem":{"total_mb":7936,"used_mb":1024},"disk":{"total_gb":103,"used_gb":20},"temp_c":45.0,"serial":"…","image":{…}}}`。

#### GET /api/system/db

- 权限：admin/engineer。
- 响应：`{"ok":true,"data":{"healthy":true,"version":"8.0.46","database":"gateway","size_mb":312,"tables":{"users":3,"slave_history":1200,"alerts":8,"api_calls":4200},"retention":{"history_days":30,"alerts_days":365,"api_calls_days":30,"audit_days":365},"spool_files":0,"last_backup":"2026-12-10T02:47:00+08:00"}}`。
- 说明：`healthy=false` 时仍返回 200（诊断页要能显示原因）；不回显口令或连接串。

#### POST /api/system/db/backup

- 权限：admin。
- 请求：无 body。
- 响应：`{"ok":true,"data":{"file":"db-20261210-033000.sql.gz","size_mb":18,"kept":14}}`。
- 说明：`mysqldump --single-transaction` 到 `/etc/gateway/backups/`，保留 14 份；同一时间只允许一个备份，重复调用返回 409 `CONFLICT`。

#### GET /api/metrics

- 权限：admin/engineer。
- 响应：`{"ok":true,"data":{"ok":true,"version":"0.5.0","hostname":"ATK-DLRK3588","cpu_percent":3.3,"memory":{"total_bytes":16720760832,"used_bytes":1618460672,"percent":9.7},"disk":{"free_bytes":107831939072,"used_percent":4.9},"queue":{"rows":0,"oldest_age_seconds":null,"percent":0.0,"level":"ok"},"slaves":{"total":2,"online":0},"alerts":{"total":6,"high":3,"medium":0,"low":3},"units":[{"unit":"gateway-web","active":"active"}],"certs":[{"name":"web","expires_in_days":822.7}],"backups":{"count":1,"last_age_seconds":268}}}`。
- 说明：只读聚合，采集失败的单块降级为 0/空，不使接口 500。Prometheus 文本口为 `GET /metrics`，默认关闭；启用后远程必须带 `Authorization: Bearer <security.metrics_token>`，回环免 token。

#### GET /api/system/backups

- 权限：admin。
- 响应：`{"ok":true,"data":{"ok":true,"keep":7,"backups":[{"file":"/etc/gateway/backups/bundle-20261214-155941.tar.gz","name":"bundle-20261214-155941.tar.gz","bytes":6313583,"mtime":"2026-12-14T15:59:43"}]}}`。
- 说明：按 mtime 从新到旧；只列 `bundle-*.tar.gz`，不返回内容。

#### POST /api/system/backup

- 权限：admin（写操作需 `X-GW-CSRF`）。
- 请求：`{"include_db":true}`；`include_db` 缺省 true。
- 响应：`{"ok":true,"data":{"file":"/etc/gateway/backups/bundle-20261214-155941.tar.gz","bytes":6313583,"files":6,"database":true,"version":"0.5.0"}}`。
- 说明：含 `config.yaml`、`state.json`、公开证书与可选 MySQL 转储；**不打包私钥**。保留最近 7 份，串行执行，失败 409/502。

#### POST /api/system/hostname

- 权限：admin。
- 请求：`{"hostname":"gw-line1"}`；校验 RFC1123（1–63 字符）。
- 响应：`{"ok":true,"data":{"hostname":"gw-line1","applied":true}}`；调用 `hostnamectl set-hostname`，失败 500。

#### POST /api/system/timezone

- 权限：admin。
- 请求：`{"timezone":"Asia/Shanghai"}`；必须在 `timedatectl list-timezones` 结果内。
- 响应：`{"ok":true,"data":{"timezone":"Asia/Shanghai","applied":true}}`。

#### POST /api/system/ntp

- 权限：admin。
- 请求：`{"enabled":true}`。
- 响应：`{"ok":true,"data":{"enabled":true,"applied":true}}`；调用 `timedatectl set-ntp`。

#### POST /api/system/reboot

- 权限：admin。
- 请求：`{"confirm":"<hostname>"}`，必须与当前主机名一致。
- 响应：`{"ok":true,"data":{"rebooting":true}}` 后 1s 执行 `systemctl reboot`。
- 说明：响应先返回，避免连接被重置；60s 内不可再次调用。

#### PUT /api/system/hmi-pin

- 权限：admin。
- 请求：`{"action":"set","pin":"246810","current":"旧PIN","view_required":true,"autolock_minutes":10}`；`action=options` 只改 `view_required`/`autolock_minutes`（需已设置，否则 400 `PIN_NOT_SET`）；`action=clear` 需 `current`。
- 返回：`{"ok":true,"data":{"enabled":true,"view_required":true,"autolock_minutes":10,"locked":false,"locked_until":null,"updated_at":"2026-12-11T08:50:00Z"}}`。
- 说明：已设置 PIN 后再 `set` 必须带正确 `current`（否则 400 `PIN_MISMATCH`）；`pin` 为 4–6 位数字（否则 400 `PIN_INVALID`）；`autolock_minutes` 0–120。PIN 哈希存 `/etc/gateway/hmi-pin.json`（root `0600`，原子写），不写 MySQL、不进日志；`action=clear` 删除该文件即禁用锁屏。

#### GET /api/network

- 权限：admin/engineer。
- 响应：`{"ok":true,"data":{"interfaces":[…],"routes":[…],"dns":[…],"listening":[…],"policy":{"enabled":true,"management_if":"eth0","wan_if":"wlx…","business_if":"","management_cidrs":["127.0.0.1/32","192.168.10.0/24"],"business_cidrs":[],"forward_whitelist_enabled":false,"forward_whitelist":[],"allow_ssh":true,"allow_http_8080":true,"forward_default":"drop","rollback_seconds":120,"rules_present":true,"rules_sha256":"…","applied_at":"…","stateful":true,"pending":null}}}`。
- 说明：接口/路由来自只读命令白名单；`policy` 是 `network_apply.status(cfg)`，含三类白名单当前值、规则 SHA、是否已应用及待确认 token（无 pending 时为 null）。网络策略写操作见 5.12 的 apply/confirm/rollback。

### 5.7 VPN

#### GET /api/vpn

- 权限：admin/engineer。
- 响应：`{"ok":true,"data":{"status":{"state":"down","sas":0,"established":0,"children":0,"bytes_in":0,"bytes_out":0},"config":{"enabled":true,"auth":"psk","mode":"initiator","remote_gw":"","local_id":"gateway@atk","remote_id":"peer@plant","vendor":"generic","ike_proposal":"aes128-sha1-modp1024","esp_proposal":"aes128-sha1-modp1024","psk":"","aka_k":"","aka_opc":""},"auth_mode":"psk","applied":{},"certs":{"local":{"present":true,"subject":"CN = gateway@atk","not_after":"…","fingerprint":"…"},"key":{"present":true,"mode":"0o600"},"ca":{"present":true,"subject":"CN = ATK-Gateway-CA"}},"service":{"unit":"strongswan","active":"active"}}}`。
- 说明：`config`/`applied` 已脱敏；`certs` 只返回证书 subject/有效期/指纹和私钥是否存在，不返回私钥内容；`status` 由 `swanctl --list-sas` 解析，命令不存在时返回 down 而非 500。

#### GET /api/vpn/catalog

- 权限：admin/engineer。
- 响应：`{"ok":true,"data":{"current":"compat","profiles":[{"id":"compat","name":"兼容","proposals":"aes256-sha256-modp1024,…","esp_proposals":"aes256-sha256,aes256-sha1,…","risk":"低"},{"id":"strong","name":"安全","…":""},{"id":"legacy","name":"老设备","…":""}]}}`。

#### POST /api/vpn/profile

- 权限：admin。
- 请求：`{"profile":"strong"}`。
- 响应：`{"ok":true,"data":{"profile":"strong","diff":["conf.d/site-a.conf: proposals …"],"backup":"site-a.conf.bak-20261209-191500","reloaded":true}}`。
- 说明：只改 `/etc/swanctl/conf.d/*.conf` 中 `proposals`/`esp_proposals` 行；写前备份，`swanctl --load-all` 失败回滚并返回 500。

#### POST /api/vpn/terminate

- 权限：admin。
- 请求：`{"name":"site-a"}`，为空表示全部。
- 响应：`{"ok":true,"data":{"terminated":["site-a"]}}`；调用 `swanctl --terminate --ike <name>`。

#### POST /api/vpn/apply

- 权限：admin。
- 请求：`{"dry_run": true}`；`true` 只渲染并打印 `install-ipsec.sh` 将使用的参数，`false` 才写配置并重载 strongSwan。
- 响应（成功）：`{"ok":true,"data":{"ok":true,"dry_run":false,"exit_code":0,"elapsed_ms":842,"output":"…","timed_out":false}}`。
- 响应（失败）：HTTP 502，`{"ok":false,"error":{"code":"VPN_APPLY_FAILED","message":"隧道重建失败，请查看输出","fields":[]},"result":{"ok":false,"exit_code":2,"output":"…","timed_out":false}}`；参数问题返回 400 `VPN_APPLY_INVALID` 并在 `fields` 指出 `vpn.aka_k`、`vpn.eap_id` 等。
- 说明：按 `vpn.auth` 渲染 EAP-AKA/PSK/证书配置，按 `vpn.mode` 生成发起/响应/双向 `conf.d`；切换前快照 `/etc/swanctl`，脚本非 0、`swanctl --list-conns` 失败或异常都会恢复快照并重启 strongSwan（响应带 `rolled_back:true`）。脚本路径默认 `/opt/gateway/ipsec/install-ipsec.sh`，可用 `GATEWAY_IPSEC_SCRIPT` 覆盖；不经过 shell，输出截尾 4000 字符，默认超时 120 秒。

#### POST /api/vpn/certs

- 权限：admin。
- 请求（上传）：`{"action":"upload","kind":"local|key|ca","pem":"-----BEGIN …"}`；PEM ≤ 64KB，私钥不能带口令。
- 请求（生成）：`{"action":"generate","force":true,"local_id":"gateway@atk"}`；调用 `gen-certs.sh`，生成 CA/本端证书/私钥，默认 3650 天。
- 响应（上传）：`{"ok":true,"data":{"ok":true,"certs":{"local":{...},"key":{...},"ca":{...}}}}`。
- 响应（生成）：`{"ok":true,"data":{"ok":true,"output":"…","cert":{...}}}`。
- 失败：`VPN_CERT_INVALID`（PEM 格式/大小/口令/类型）400；`VPN_CERT_FAILED`（openssl 缺失或脚本失败）502。私钥落盘权限 600，证书 644，覆盖前自动备份。

#### GET /api/security

- 权限：admin。
- 响应：`{"ok":true,"data":{"config":{...},"certs":{...},"status":{...}}}`；`config` 中密码/私钥字段为空串。
- 说明：`certs` 给出 Web 证书/私钥是否存在、subject、到期时间、SHA256 指纹；`status` 给出 `security.web.enabled`、监听端口、mosquitto 服务状态。

#### POST /api/security/apply

- 权限：admin。
- 请求：`{"dry_run":false}`。
- 响应：`{"ok":true,"data":{"ok":true,"dry_run":false,"written":["./mosquitto.conf","./acl"],"commands":1,"web_restart_scheduled":true}}`。
- 行为：dry-run 只校验并返回将生成的文件；实际执行时生成 Web 自签证书（仅当缺失或用户明确要求）、写 `/etc/mosquitto/conf.d/gateway.conf` 与 `acl`、用 `mosquitto_passwd -b` 建网关/从机账号；重启 mosquitto/uplink/ingest，并用 `systemd-run --on-active=3` 延迟重启 gateway-web，避免本次响应被切断。
- 错误：`SECURITY_APPLY_INVALID`（400，fields 标出字段）；`SECURITY_APPLY_FAILED`（502，commands/output 截断）。

#### POST /api/security/cert

- 权限：admin。
- 请求（生成）：`{"action":"generate","force":true,"san":"gateway.local,192.168.10.48"}`；默认 CN=`gateway.local`，3650 天。
- 请求（上传）：`{"action":"upload","cert_pem":"-----BEGIN CERTIFICATE-----…","key_pem":"-----BEGIN PRIVATE KEY-----…"}`；两段 PEM 均 ≤64KB，私钥不能带口令。
- 响应：`{"ok":true,"data":{"ok":true,"certs":{...}}}`；私钥只落盘 `/etc/gateway/tls/web.key`（600），接口不回显。
- 错误：`SECURITY_CERT_INVALID` 400；`SECURITY_CERT_FAILED` 502。

### 5.8 AI 检测

#### GET /api/detect

- 权限：viewer（板端 HMI 回环 `X-GW-Board: 1` 免会话）。
- 响应：`{"ok":true,"data":{"config":{...detect 配置...},"state":{...},"recent_images":[{"name":"20261209-190000-1.jpg","bytes":12345,"mtime":"2026-12-09 19:00:00"}],"camera":{"ok":true,"device":"/dev/video-camera0","width":1280,"height":720,"fps":8,"capture_fps":7.5,"frame_age":0.0,"infer_ms":91.2,"last_result":"NG","defects":9,"detect_ts":"2026-12-09T19:00:00","detect_age_ms":120,"error":null,"updated_ts":"…","detect_enabled":true,"camera_enabled":true,"ae_enabled":true,"ae_exposure":2242,"ae_gain":3,"ae_luma":83.5,"ae_subdev":"/dev/v4l-subdev2","ae_error":"","frame_ready":true,"frame_url":"/api/detect/frame"}}}`。
- 说明：`config` 为 detect 配置；`state` 为 `/run/gateway/state.json`；`recent_images` 扫 `output_dir` 的图片（按文件名倒序取 20 条，目录不存在返回空）；`camera` 来自 `/run/gateway/camera_state.json` 并附 `detect_enabled`/`camera_enabled`；`detect_ts`/`detect_age_ms` 表示最近推理帧时间与结果年龄（推理与预览线程解耦，结果超过 2 秒视为过期）。`source=camera` 且 `camera_enabled=false` 时 `camera.ok=false`、`error="相机已关闭"`、`frame_ready=false`；尚未启动相机时 `error="尚未启动相机"`。检测关闭但相机开启时 `camera` 仍返回实时画面状态，`detect_enabled=false`、`infer_ms`/`last_result`/`defects` 为空。

#### GET /api/detect/images/{name}

- 权限：admin/engineer。
- 响应：`image/jpeg` 或 `image/png` 二进制。
- 校验：`name` 必须匹配 `^[A-Za-z0-9._-]+$`，`realpath` 必须在 `output_dir` 内；否则 400 `VALIDATION_FAILED`。
- 说明：只读白名单目录，禁止 `../` 与绝对路径。

#### GET /api/detect/frame

- 权限：viewer（板端 HMI 回环 `X-GW-Board: 1` 免会话）。
- 响应：`image/jpeg` 二进制（相机实时预览，约 1280×720，预览约 7–8fps；`v4l2-ctl --stream-mmap=2`，预览写帧间隔 0.10 秒）。
- 说明：读取 `/run/gateway/camera_latest.jpg`；`source=camera` 且 `detect.camera_enabled=false` 时直接返回 404 `NOT_FOUND`「相机已关闭」；文件不存在返回 404「相机画面未就绪」；超过 10 秒未更新返回 404「相机画面已过期，请检查 gateway-detect」。不触发相机启动，只读预览缓存。Web 约每 40ms 请求最新帧（实际受相机约 8fps 限制），HMI 后台线程约每 30ms 取帧并在后台解码/缩放，短暂 404 保留上一帧；`detect.enabled=false` 不影响本接口（检测关闭仍取实时预览）。本接口为高频预览流，不写入 `api_calls` 调用记录，避免轮询放大数据库负载。
- 相关状态：`GET /api/detect` 的 `camera` 字段返回 `ok/device/width/height/fps/capture_fps/frame_age/infer_ms/last_result/defects/error/updated_ts/detect_enabled/camera_enabled/ae_enabled/ae_exposure/ae_gain/ae_luma/ae_subdev/ae_error/frame_ready/frame_url`；`source=camera` 时 Web 每 8 次取帧刷新一次状态、HMI 每 8 次 tick（约 1 秒）刷新；检测服务约每 250ms 写一次相机状态，`detect_ts`/`detect_age_ms` 可用；相机/检测关闭时跳过取帧但仍约每秒轮询状态，以便开关恢复后自动继续。

### 5.9 用户与审计

#### GET /api/users

- 权限：admin。
- 响应：`{"ok":true,"data":{"items":[{"username":"admin","role":"admin","created":"…","last_login":"…","enabled":true,"must_change_password":false}],"total":2}}`。
- 说明：数据来自 MySQL `users`；不含密码哈希，含 `role`/`display_name`/`locked_until`。

#### POST /api/users

- 权限：admin。
- 请求：`{"username":"ops1","role":"engineer","password":"…"}`。
- 校验：用户名 `[a-zA-Z0-9_-]{3,32}` 且唯一；密码复杂度同改密；角色枚举 `admin`/`engineer`/`viewer`。
- 响应：`{"ok":true,"data":{"username":"ops1","role":"engineer","created":true}}`。
- 错误：409 `CONFLICT`（重名）、422。

#### PUT /api/users/{name}

- 权限：admin。
- 请求：`{"role":"admin","enabled":false}`（字段可选）。
- 响应：`{"ok":true,"data":{"username":"ops1","role":"admin","enabled":false}}`。
- 约束：不能修改自己的角色；系统至少保留一个启用的 admin；改密码走 reset-password。

#### DELETE /api/users/{name}

- 权限：admin。
- 响应：`{"ok":true,"data":{"deleted":true}}`。
- 约束：不能删除自己；不能删最后一个 admin；删除后该用户会话立即失效。

#### POST /api/users/{name}/reset-password

- 权限：admin。
- 请求：无 body，或 `{"password":"…"}` 指定临时密码（不推荐）。
- 响应：`{"ok":true,"data":{"username":"ops1","temporary_password":"Xy7#…","must_change_password":true}}`，仅此一次返回。
- 说明：重置后旧会话失效，用户下次登录强制改密；临时密码只写审计摘要（掩码）。

#### GET /api/audit

- 权限：admin。
- 参数：`from`、`to`、`user`、`action`、`result`、`type`（`actions`/`calls`，默认 `actions`）、`page`、`size`。
- 响应：`{"ok":true,"data":{"items":[{"ts":"…","user":"admin","ip":"192.168.10.20","action":"config.save","target":"modbus.poll_interval","result":"ok","detail":"1.0 → 0.5"}],"total":120,"page":1,"size":50}}`；`type=calls` 时 `items` 为 `{ts,method,path,api_name,status,duration_ms,ip}`。
- 说明：`actions` 读 MySQL `audit_logs`，`calls` 读 `api_calls`；均按时间倒序分页，只读，不提供删除端点。

### 5.10 元数据与数据库

#### GET /api/meta/apis

- 权限：已登录（admin/engineer/viewer）。
- 参数：`q`（模糊匹配 `name`/`path`）、`group`、`page`、`size`（默认 50，最大 200）。
- 响应：`{"ok":true,"data":{"items":[{"id":1,"group":"从机管理","name":"读取从机","method":"GET","path":"/api/slaves","roles":["admin","engineer","viewer"],"description":"分页返回从机状态","status":"planned"}],"total":76,"page":1,"size":50}}`。
- 说明：数据来自 MySQL `api_catalog`，启动时从 `api_registry.py` 同步；页面「接口目录」页按 group 分组展示。

### 5.11 远程诊断与网关集群

#### GET /api/diagnostics

- 权限：viewer。
- 参数：无。
- 响应：`{"ok":true,"data":{"time":"…","version":"0.5.0","device":"rk3588-gw-001","site":"factory-A","host":{…},"services":[…],"queue":{"rows":0,"max_rows":50000,"percent":0.0},"slaves":[…],"checks":[{"key":"config","ok":true,"severity":"info","message":"配置可解析"}]}}`。
- 说明：只读聚合；服务/数据库/证书异常以 `checks` 的 `ok/severity/message` 返回，不抛 5xx。

#### POST /api/diagnostics/probe

- 权限：engineer。
- 请求：`{"slave_id":"slave-1"}`。
- 响应：`{"slave_id":"slave-1","mode":"tcp","ok":true,"latency_ms":18,"values":{"temperature":42.5,"pressure":101.3},"raw":{"temperature":[425],"pressure":[1013]},"error":null}`；mqtt 从机返回 `mode=mqtt, age_seconds, last_ts`，不建 Modbus 连接。
- 错误：未知从机 `NOT_FOUND`；探测失败仍返回 `ok=false`，不抛 502。

#### POST /api/diagnostics/check

- 权限：engineer。
- 请求：`{"probe_all":true}`（可选）。
- 响应：`{"checks":[…],"probes":[…]}`；不传 `probe_all` 时只做配置/服务/数据库/broker/队列/磁盘/证书检查。

#### POST /api/diagnostics/ping

- 权限：engineer。
- 请求：`{"target":"192.168.10.48"}`（IPv4 地址或主机名，最长 253 字符）。
- 响应：`{"target":"192.168.10.48","address":"192.168.10.48","ok":true,"sent":4,"received":4,"packet_loss":0.0,"min_ms":0.05,"avg_ms":0.08,"max_ms":0.12,"replies":[{"seq":1,"from":"192.168.10.48","ttl":64,"time_ms":0.05}],"error":null}`。
- 错误：目标为空、IPv6 或非法主机名返回 400 `VALIDATION_FAILED`（fields `target`）；超时、无回复或退出码非 0 仍返回 200 与 `ok=false/error`。
- 说明：固定 4 个 ICMP 包（`-c 4 -W 2`，不用 `-w deadline` 避免到达期限前继续补发），只读、不写业务库；写审计 `diagnostics.ping`；Ping 结果不进入 `/api/diagnostics/export`。

#### GET /api/diagnostics/export

- 权限：admin。
- 响应：`{"filename":"gw-diag-rk3588-gw-001-20261212-101500.json","generated_at":"…","data":{"config":{…脱敏},"state":{…},"checks":[…],"logs":{"gateway-control":["…"]}}}`。
- 说明：配置 secret 与 peer token 置空，日志行过滤 token/password/私钥；超过 1 MB 时丢弃日志段。

#### GET /api/fleet/info

- 权限：admin 或 `X-Fleet-Token`（peer 间调用）。
- 响应：`{"device_id":"rk3588-gw-002","site":"factory-A","cluster_name":"factory-A","version":"0.5.0","time":"…"}`。

#### GET /api/fleet/status

- 权限：admin。
- 响应：`{"peers":[{"id":"gw-2","name":"二号网关","base_url":"https://…","online":true,"latency_ms":35,"version":"0.5.0","device_id":"…","site":"…","error":null}],"online":1,"total":1,"checked_at":"…"}`。
- 说明：最多 4 并发，单 peer 5 秒超时，结果缓存 5 秒；失败不影响其它 peer。

#### POST /api/fleet/action

- 权限：admin。
- 请求：
  - `{"action":"probe","peers":["gw-2"]}`
  - `{"action":"diagnostics","peers":["gw-2"]}`
  - `{"action":"restart","peers":["gw-2"],"unit":"gateway-control"}`
  - `{"action":"config_plan","peers":["gw-2"],"page":"rules","values":{…}}`
  - `{"action":"config_push","peers":["gw-2"],"page":"rules","values":{…}}`
  - `{"action":"config_rollback","peers":["gw-2"],"backups":{"gw-2":"config-20261212-101500.yaml"}}`
- 响应：`{"action":"config_push","results":[{"peer":"gw-2","ok":true,"backup":"config-…yaml","units":["gateway-control"],"errors":[]}]}`；`config_plan` 返回每 peer 的 `diff`，不写盘。
- 限制：`page` 只允许 `slaves/polling/rules`；`restart` 只允许 `services.RESTARTABLE` 且拒绝 `gateway-web`；`config_push` 先 validate→save→apply，失败不回滚但返回 backup 供 rollback。
- 错误：参数非法 `FLEET_INVALID` 400；peer 认证失败/不可达在 `results` 中逐台返回，不整体 502。


### 5.12 网络隔离、OTA、协议与审计链

#### POST /api/network/apply

- 权限：admin。
- 请求：`{"dry_run":false}`；`dry_run=true` 只渲染并返回规则与 SHA256，不改 iptables。
- 响应：`{"ok":true,"data":{"dry_run":false,"sha256":"…","backup":"…","stateful":true,"commit_token":"…","expires_at":1789000000,"rollback_seconds":120,"scheduled":true,"unit":"gw-net-rollback-…"}}`；`dry_run=true` 时返回 `rules`（完整 iptables 文本）、`sha256`、`stateful`、`test_stdout/test_stderr`，不含 `commit_token`。
- 说明：转发白名单启用时，FORWARD 中按源放行 `forward_whitelist` 的 IPv4 单 IP/CIDR（规范化 /32 或去主机位），随后对 mgmt→wan 显式 `-j DROP`，即使 `forward_default=accept` 也拒绝未列出源；规则始终位于 IPsec policy 放行和末尾默认策略之前。关闭时保持原通用 mgmt→wan ACCEPT。先 `iptables-restore --test`：v1.2.1 内核内置 `xt_limit`/`xt_policy`，正常应用返回 `stateful=true`，规则含 `-m limit` 与 `-m policy`；旧内核缺少匹配项时仍自动降级为无状态规则，无状态规则在 INPUT 中依次放行 ICMP echo-request（type 8）与 echo-reply（type 0），均位于末尾 DROP 之前。确认时用 `POST /api/network/confirm` 提交 `{"token":"<commit_token>"}`；应用后写 pending 并启动 `systemd-run --on-active` 自动回滚。`dry_run` 不落盘、不调度。
- 错误：未启用 `security.network.enabled` 且非 dry-run → `NETWORK_DISABLED`；规则校验失败 → `NETWORK_INVALID`。

#### POST /api/network/confirm

- 权限：admin。
- 请求：`{"token":"…"}`。
- 响应：`{"ok":true,"data":{"confirmed":true,"rules_sha256":"…","confirmed_at":"…"}}`。
- 错误：没有待确认策略或 token 不符 → 409 `NETWORK_NO_PENDING` / `NETWORK_TOKEN`。

#### POST /api/network/rollback

- 权限：admin。
- 请求：`{"token":"…"}`（可省略，默认回滚当前 pending）。
- 响应：`{"ok":true,"data":{"rolled_back":true,"rules_sha256":"…"}}`。
- 说明：恢复应用前备份；无旧规则时删除本次新增规则。

#### GET /api/ota

- 权限：admin。
- 响应：`{"ok":true,"data":{"current":"0.5.0","status":"healthy","channel":"stable","allow_downgrade":false,"public_key":true,"last":{…},"history":[…],"backup":{…}}}`。
- 说明：`status` 可为 `idle/installing/restarting/healthy/rollback_scheduled/rolled_back/failed`；只读。

#### POST /api/ota/upload

- 权限：admin。
- 请求：`{"filename":"gateway-0.4.1.tar.gz","data":"<base64>"}`；请求体上限 8 MB。
- 响应：`{"ok":true,"data":{"version":"0.4.1","files":147,"backup":"…","status":"restarting"}}`。
- 说明：包内 `manifest.json` + `manifest.sig` + `payload/`；RSA-2048/SHA256 验签、逐文件哈希、拒绝路径穿越/符号链接/降级；安装后延迟 2 秒重启并由 `ota_finish.py` 健康检查，失败自动回滚。
- 错误：`OTA_INVALID` 400（签名/哈希/路径/版本非法）、`OTA_TOO_LARGE` 413。

#### POST /api/ota/rollback

- 权限：admin。
- 请求：`{"backup":"backup-0.5.0-20261214-121500"}`（可省略，默认最近备份）。
- 响应：`{"ok":true,"data":{"status":"rolling_back","target":"0.5.0"}}`。
- 说明：先写 `rolling_back` 再延迟重启，避免同步重启切断 HTTP 响应；完成后状态 `rolled_back`。

#### GET /api/protocols

- 权限：engineer。
- 响应：`{"ok":true,"data":{"modbus_slave":{"enabled":true,"host":"0.0.0.0","port":15020,"unit_id":1,"listening":true,"status":{"active":"active"}},"opcua":{"enabled":true,"port":4840,"listening":true,"asyncua":true,"status":{…}},"mqtt_cmd":{"enabled":true,"topic":"gateway/rk3588/cmd/<slave>","pending":[],"status":{…}}}}`。
- 说明：`listening` 为 TCP 端口探测；`asyncua` 表示依赖可导入或服务已 active；`pending` 为 `state.control_cmd` 中未过期的下行命令。

#### GET /api/audit/verify

- 权限：admin。
- 响应：`{"ok":true,"data":{"ok":true,"checked":3,"legacy":480,"broken_at":null,"reason":""}}`。
- 说明：逐行重算 `audit_logs` 的 `entry_hash` 并与 `prev_hash` 比对；历史无哈希行计入 `legacy` 并跳过。发现篡改/断链返回 `ok=false, broken_at, reason`，HTTP 仍为 200。

## 6. 配置 schema

配置文件：`/etc/gateway/config.yaml`（0600，root）。字段以下表为准，前端表单与后端校验共用。

| 路径 | 类型 | 默认 | 校验/范围 | 生效服务 |
|---|---|---|---|---|
| `gateway.device_id` | string | `rk3588-gw-001` | `[a-z0-9-]{3,64}`，唯一 | uplink |
| `gateway.site` | string | `factory-A` | 1–64 字符 | — |
| `storage.db_path` | string | `/var/lib/gateway/queue.db` | 绝对路径，`.db` 结尾，父目录可写 | uplink |
| `storage.max_rows` | int | `50000` | 1000–500000 | uplink |
| `storage.queue_warn_percent` | int | `80` | 50–95，队列使用率告警阈值 | uplink + health |
| `database.enabled` | bool | `true` | true/false；false 时 Web 只读 | web |
| `database.host` | string | `127.0.0.1` | IPv4/`localhost` | web |
| `database.port` | int | `3306` | 1–65535 | web |
| `database.name` | string | `gateway` | `[a-z0-9_]{1,32}` | web |
| `database.user` | string | `gateway` | 1–32 字符 | web |
| `database.password` | secret | 空 | 只读自 `/etc/gateway/mysql.env`，页面掩码 | web |
| `database.history_days` | int | `30` | 1–365 | web |
| `database.alerts_days` | int | `365` | 30–1095 | web |
| `database.api_calls_days` | int | `30` | 1–365 | web |
| `database.spool_max_mb` | int | `200` | 10–2000 | web |
| `database.backup_keep` | int | `14` | 1–60 | web |
| `modbus.mode` | enum | `tcp` | `tcp`/`rtu` | control |
| `modbus.host` | string | `127.0.0.1` | IPv4/域名 | control |
| `modbus.port` | int | `5020` | 1–65535 | control |
| `modbus.device` | string | `/dev/ttyS3` | `/dev/tty*` | control |
| `modbus.baudrate` | int | `9600` | 1200–115200 | control |
| `modbus.unit_id` | int | `255` | 0–247 | control |
| `modbus.poll_interval` | float | `1.0` | 0.2–60 | control |
| `control.safe_level` | int | `0` | 0–65535 | control |
| `control.safe_on_start` | bool | `true` | — | control |
| `control.safe_write_on_offline` | bool | `true` | — | control |
| `control.safe_write_on_exit` | bool | `false` | — | control |
| `control.verify_readback` | bool | `true` | — | control |
| `control.write_on_change` | bool | `true` | — | control |
| `control.heartbeat_register` | int | `0` | 0–65535，0 关闭 | control |
| `control.heartbeat_period` | int | `1` | 1–3600 | control |
| `modbus.timeout` | float | `1.0` | 0.1–30，且 < 周期×2 | control |
| `modbus.retries` | int | `1` | 0–5 | control |
| `modbus.offline_after` | int | `3` | 1–20 | control |
| `modbus.slaves[].id` | string | — | `[a-z0-9-]{3,32}`，唯一 | control |
| `modbus.slaves[].name` | string | — | 1–32 字符 | control |
| `modbus.slaves[].mode` | enum | `tcp` | `tcp`/`rtu`/`mqtt`；mqtt 忽略地址/串口/unit_id | control + mqtt-ingest |
| `modbus.slaves[].host` | string | `127.0.0.1` | IPv4/域名 | control |
| `modbus.slaves[].port` | int | `5020` | 1–65535 | control |
| `modbus.slaves[].device` | string | `/dev/ttyS3` | `/dev/tty*` | control |
| `modbus.slaves[].baudrate` | int | `9600` | 1200–115200 | control |
| `modbus.slaves[].unit_id` | int | `1` | 0–247 | control |
| `modbus.slaves[].regs.temperature` | int/object | `0` | 旧写法为地址；新写法见下 | control |
| `modbus.slaves[].regs.pressure` | int/object | `1` | 同上 | control |
| `modbus.slaves[].regs.control` | int/object | `10` | 同上 | control |
| `regs.<key>.address` | int | — | 0–65535，且 address+字长≤65536 | control |
| `regs.<key>.function` | int | 读 3；控制 6 | 读点 3/4；控制 5/6/16 | control |
| `regs.<key>.read_function` | int | 控制 3（线圈 1） | 控制回读 1/3 | control |
| `regs.<key>.type` | enum | `uint16` | `uint16/int16/uint32/int32/float32` | control |
| `regs.<key>.order` | enum | `ABCD` | 32 位 `ABCD/CDAB/BADC/DCBA` | control |
| `regs.<key>.scale` | float | 温度/压力 `0.1` | 非 0，绝对值≤1000；工程量=raw×scale+offset | control |
| `regs.<key>.offset` | float | `0` | ±1000000 | control |
| `regs.<key>.decimals` | int | 温度/压力 `1` | 0–4 | control |
| `regs.<key>.unit` | string | `℃`/`kPa` | ≤16 字符 | control |
| `rules[].name` | string | — | 1–32 字符，唯一 | control |
| `rules[].type` | enum | `threshold` | `threshold`/`ng_consecutive` | control |
| `rules[].register` | enum | `temperature` | `temperature`/`pressure`/`control` | control |
| `rules[].op` | enum | `>` | 六种比较符 | control |
| `rules[].value` | float | — | -32768–65535 | control |
| `rules[].window` | int | `3` | 1–100 | control |
| `rules[].level` | int | `2` | 1/2（1 报警/2 停机） | control |
| `rules[].severity` | enum | `medium` | `low`/`medium`/`high`，缺省 L2=high、L1=medium | control |
| `mqtt.host` | string | `127.0.0.1` | IPv4/域名 | uplink |
| `mqtt.port` | int | `1883` | 1–65535 | uplink |
| `mqtt.topic_prefix` | string | `gateway/rk3588` | 无 `+#`，1–128 | uplink |
| `mqtt.keepalive` | int | `60` | 5–600 | uplink |
| `mqtt.reconnect_delay` | int | `5` | 1–300 | uplink |
| `mqtt.qos` | int | `1` | 0/1/2 | uplink |
| `mqtt.username` | string | 空 | 0–64 | uplink |
| `mqtt.password` | secret | 空 | 与 username 同空/同非空 | uplink |
| `mqtt.tls_enabled` | bool | `false` | 启用 MQTT TLS（8883） | uplink + mqtt-ingest |
| `mqtt.tls_ca` | string | `/etc/gateway/tls/ca.crt` | CA 证书路径 | uplink + mqtt-ingest |
| `mqtt.tls_cert` | string | 空 | 客户端证书，空则用 Web 证书 | uplink |
| `mqtt.tls_key` | string | 空 | 客户端私钥，空则用 Web 私钥 | uplink |
| `mqtt.slave_username` | string | `slave` | 从机 ACL 账号 | mqtt-ingest |
| `mqtt.slave_password` | secret | 空 | 8–128 字符，禁空白/引号/反斜杠 | mqtt-ingest |
| `mqtt.ingest_enabled` | bool | `true` | 布尔；关闭后停止 MQTT 从机订阅 | mqtt-ingest |
| `mqtt.offline_timeout` | int | `15` | 5–300 秒 | mqtt-ingest |
| `security.web.allowed_cidrs` | string | `127.0.0.1/32,192.168.10.0/24` | 管理白名单：逗号分隔 IPv4 单 IP/CIDR；未列出源默认拒绝；启用 HTTPS 时必填 | web |
| `security.network.enabled` | bool | `false` | 启用管理/业务网络隔离与防火墙规则 | web |
| `security.network.management_if` | string | `eth0` | 管理口；启用隔离时必填 | web |
| `security.network.wan_if` | string | `wlan0` | WAN 口；启用隔离时必填 | web |
| `security.network.business_if` | string | 空 | 业务口；填写业务白名单前必须设置 | web |
| `security.network.business_cidrs` | string | 空 | 业务白名单：逗号分隔 IPv4 单 IP/CIDR；仅业务口放行 8883/4840，未列出源默认拒绝，不得与管理白名单重叠 | web |
| `security.network.forward_whitelist_enabled` | bool | `false` | 启用转发白名单；需同时启用网络隔离；启用时仅列出源可从管理口转发到 WAN | web |
| `security.network.forward_whitelist` | string | 空 | 转发白名单：逗号分隔 IPv4 单 IP/CIDR；启用时必填；未列出源 mgmt→wan 显式 DROP | web |
| `security.network.allow_ssh` | bool | `true` | 启用隔离时允许管理白名单访问 22 端口 | web |
| `security.network.allow_http_8080` | bool | `true` | 启用隔离时允许管理白名单访问 8080 端口 | web |
| `security.network.forward_default` | enum | `drop` | `drop`/`accept`，FORWARD 末尾策略；转发白名单启用时不影响未列出源的 DROP | web |
| `security.network.rollback_seconds` | int | `120` | 30–600 秒，应用新规则后未确认自动回滚时限 | web |
| `detect.enabled` | bool | `true` | true/false | detect |
| `detect.camera_enabled` | bool | `true` | true/false；仅相机模式生效，关闭后停取流但服务保持 active | detect |
| `detect.camera_auto_exposure` | bool | `true` | true/false；IMX415 用户态自动曝光/增益（V4L2 subdev exposure/analogue_gain；失败时禁用 AE 不阻塞检测） | detect |
| `detect.model` | string | `/opt/gateway/models/pcb_finetune_fp16.rknn` | `.rknn` 存在 | detect |
| `detect.weight` | string | 同目录 | 存在 | detect |
| `detect.conf_thres` | float | `0.5` | 0.01–0.99 | detect |
| `detect.nms_thres` | float | `0.45` | 0.01–0.99 | detect |
| `detect.source` | enum | `image` | `image`/`camera`（camera 未启用） | detect |
| `detect.image_dir` | string | `/var/lib/gateway/inbox` | 目录可写 | detect |
| `detect.processed_dir` | string | `/var/lib/gateway/processed` | 目录可写 | detect |
| `detect.output_dir` | string | `/var/lib/gateway/out` | 目录可写 | detect |
| `detect.poll_interval` | float | `1.0` | 0.2–60 | detect |
| `detect.max_image_mb` | int | `20` | 1–100 | detect |
| `vpn.enabled` | bool | `true` | true/false；关闭时拒绝非预览应用 | — |
| `vpn.remote_gw` | string | 空 | IPv4/主机名，可空 | — |
| `vpn.local_id` | string | `gateway@atk` | 1–64 字符 | — |
| `vpn.remote_id` | string | `peer@plant` | 1–64 字符 | — |
| `vpn.remote_net` | string | `0.0.0.0/0` | IPv4 网段 | — |
| `vpn.vendor` | enum | `geband` | `geband`/`generic` | — |
| `vpn.ike_proposal` | enum | `aes128-sha1-modp1024` | 6 种组合 | — |
| `vpn.esp_proposal` | enum | `aes128-sha1-modp1024` | 8 种组合 | — |
| `vpn.aka_k` | secret | 空 | 32 位 hex；空表示保持原值 | — |
| `vpn.aka_opc` | secret | 空 | 32 位 hex；空表示保持原值 | — |
| `vpn.local_net` | string | `192.168.10.0/24` | IPv4 网段 | — |
| `vpn.auth` | enum | `eap-aka` | `eap-aka`/`psk`/`cert` | — |
| `vpn.mode` | enum | `initiator` | `initiator`/`responder`/`both`；EAP-AKA 固定 initiator | — |
| `vpn.psk` | secret | 空 | 8–128 字符；PSK 用，空表示沿用 psk.txt | — |
| `vpn.pool_cidr` | string | `10.98.0.0/24` | 证书 responder/both 的客户端地址池 | — |
| `vpn.eap_id` | string | 空 | 14–16 位数字，可空 | — |
| `vpn.status_cmd` | string | `swanctl --list-sas` | `swanctl ` 前缀 | — |
| `vpn.status_timeout` | float | `2.0` | 0.5–30 | — |
| `vpn.status_interval` | int | `30` | 5–3600 | — |
| `fleet.enabled` | bool | `false` | 启用集群控制台 | web |
| `fleet.cluster_name` | string | `factory-A` | 1–64 字符 | web |
| `fleet.token` | secret | 空 | 32–128 位，无空白；peer 调用 `X-Fleet-Token` | web |
| `fleet.peers[]` | array | `[]` | 最多 32 个 peer | web |
| `fleet.peers[].id` | string | — | `[A-Za-z0-9_-]{1,32}`，唯一 | web |
| `fleet.peers[].name` | string | — | 1–64 字符 | web |
| `fleet.peers[].base_url` | string | — | `http(s)://host[:port][/path]` | web |
| `fleet.peers[].enabled` | bool | `true` | 是否参与批量操作 | web |
| `fleet.peers[].verify_tls` | bool | `true` | HTTPS 证书校验 | web |
| `fleet.peers[].token` | secret | 空 | 可选覆盖全局 token；空表示沿用 | web |
| `image.report` | bool | `true` | true/false | control |
| `image.release_file` | string | `/etc/gateway/image-release` | `/etc/gateway/*.json` 存在 | control |

补充规则：

- 顶层 `modbus` 与 `modbus.slaves` 二选一：`slaves` 非空时忽略顶层连接字段；为空时走兼容模式。
- 未知字段：保存时拒绝并提示（防止拼写错误静默生效）；升级时允许读取未知字段但页面只展示已知字段。
- 秘密字段读取时返回 `"••••"` 或 `null`，前端提交空串表示不修改。
- `database.*` 仅 `gateway-web` 读取；`database.password` 不接受页面写入，由 `/etc/gateway/mysql.env` 提供。

## 7. 数据对象

### Slave

```json
{"id":"slave-1","name":"1号从机","mode":"tcp","host":"127.0.0.1","port":5020,
 "unit_id":1,"regs":{"temperature":0,"pressure":1,"control":10},
 "online":true,"connection":"online","last_ts":"2026-12-09T19:40:00+08:00",
 "values":{"temperature":25.1,"pressure":0.3},"level":0,"ng_streak":0,"error":null}
```

### HostSummary

总览/板端共用的主机资源快照；字节字段由 `/proc/meminfo`、`statvfs(/etc/gateway)`、`/proc/stat`、`os.getloadavg()` 计算。

```json
{"hostname":"ATK-DLRK3588","kernel":"6.12.69","uptime_seconds":81711,"cpu_count":8,
 "cpu":{"count":8,"percent":2.7,"loadavg":[0.10,0.16,0.21]},
 "loadavg":[0.10,0.16,0.21],
 "memory":{"total_bytes":16720760832,"available_bytes":11385815040,"used_bytes":5334945792,"used_percent":31.9},
 "disk":{"total_bytes":118444101632,"used_bytes":5595594752,"free_bytes":112848506880,"used_percent":4.7}}
```

- `cpu.percent` 为两次 `/proc/stat` 采样差值（首次为 `null`）；`loadavg` 为 1/5/15 分钟。
- `memory.used_bytes = total_bytes - available_bytes`；`disk` 取网关数据所在分区；四个容量字段均为字节。

### Alert

`severity`：1 低（蓝）/ 2 中（黄）/ 3 高（红）；`level` 保留 1 报警/2 停机语义，两者独立。

```json
{"id":"a-20261209-1940","ts":"2026-12-09T19:40:00+08:00","slave_id":"slave-1","slave_name":"1号从机",
 "rule":"高温报警","level":1,"severity":2,"message":"temperature 62.0 > 60","acked":false,"recovered_at":null}
```

### ServiceStat

```json
{"unit":"gateway-control","name":"网关主控","active":"active","enabled":true,"since":"2026-12-09T18:00:00+08:00","restarts":0,"main_pid":1234}
```

### VpnSa

```json
{"name":"site-a","state":"ESTABLISHED","local":"192.168.10.0/24","remote":"192.168.20.0/24",
 "in_bytes":12345,"out_bytes":67890,"established":"2026-12-09T18:00:00+08:00","rekey":"2026-12-09T19:00:00+08:00"}
```

### DetectItem

```json
{"name":"20261209-190000-1.jpg","ts":"2026-12-09T19:00:00+08:00","class":"defect","conf":0.87,"ms":40}
```

### Overview

```json
{"device":{"id":"rk3588-gw-001","site":"factory-A","image":"1.0.0-20261209"},
 "time":"2026-12-11T16:20:00+08:00",
 "host":{HostSummary},
 "slaves":[Slave],"slaves_total":1,"slaves_online":0,
 "db":{"ok":true,"detail":"正常"},"counts":{"alerts":0},
 "alert_stats":{"total":0,"high":0,"medium":0,"low":0},
 "queue":{"rows":0,"bytes":12288},"services":[ServiceStat],
 "recent":[{"slave_id":"slave-1","temperature":85.5,"pressure":4.2,"level":2,"ts":"2026-12-10T17:37:31"}]}
```

- `host` 为 `HostSummary`，与 `GET /api/board/bootstrap` 同源；采集失败时为 `{}`。
- `slaves[].connection`：`online` / `unreachable`；`unreachable` 在 Web/HMI 统一显示“未接入”。
- `alert_stats`：未确认报警按严重度聚合（`high`=3、`medium`=2、`low`=1，DB 不可用时全 0），Web 总览饼图使用。
- `recent` 为最近 10 条采样；`warnings` 仅在聚合依赖失败时出现。

### User

```json
{"username":"ops1","display_name":"运维一组","role":"engineer","created":"2026-12-09T18:00:00+08:00","last_login":null,"locked_until":null,"enabled":true,"must_change_password":true}
```

### AuditEntry

```json
{"ts":"2026-12-09T19:40:00+08:00","user":"admin","ip":"192.168.10.20","action":"config.save",
 "target":"modbus.poll_interval","result":"ok","detail":"1.0 → 0.5"}
```

### ApiCatalogItem

```json
{"id":1,"group":"从机管理","name":"读取从机","method":"GET","path":"/api/slaves",
 "roles":["admin","engineer","viewer"],"description":"分页返回从机状态","status":"planned"}
```

### PinStatus

```json
{"enabled":true,"view_required":true,"autolock_minutes":10,"locked":false,
 "locked_until":null,"updated_at":"2026-12-11T08:50:00Z"}
```

`locked_until` 为 UTC ISO（`Z`），仅 `locked=true` 时非空；`updated_at` 为最后一次设置/选项变更时间。

### DbStatus

```json
{"healthy":true,"version":"8.0.46","database":"gateway","size_mb":312,
 "tables":{"users":3,"slave_history":1200,"alerts":8,"api_calls":4200},
 "retention":{"history_days":30,"alerts_days":365,"api_calls_days":30,"audit_days":365},
 "spool_files":0,"last_backup":"2026-12-10T02:47:00+08:00"}
```

## 8. 板端白名单

`POST /api/board/bootstrap` 只允许以下字段，且只在本机回环生效：

| 字段 | 类型 | 范围与落盘 |
|---|---|---|
| `settings.poll_interval` | float | 0.2–60 秒；写 `modbus.poll_interval` |
| `settings.temperature_high` | float | -50–200；写所有 `register=temperature,type=threshold,op=>` 规则 |
| `settings.ng_window` | int | 1–100；写 `ng_consecutive` 规则的 `window` |
| `settings.detect_enabled` | bool | true/false；写 `detect.enabled`（启用 AI 检测） |
| `settings.camera_enabled` | bool | true/false；写 `detect.camera_enabled`（启用相机采集，默认 true） |
| `settings.conf_thres` | float | 0.05–0.99；写 `detect.conf_thres` |

拒绝规则：仅本机回环来源可用（非回环 403）；未知字段 403 `FORBIDDEN` 并在 `fields` 列出；`settings` 非对象 400 `BAD_REQUEST`；类型/范围错误（`CONFIG_INVALID`，400，`fields` 指明字段）——温度阈值 `temperature_high` 超出 -50–200、轮询间隔不在 0.2–60、NG 窗口不在 1–100、置信度不在 0.05–0.99。HMI 解锁 `POST /api/board/pin/verify` 不写配置，白名单不适用，body 只接受 `pin`。

写成功后由服务端合并进 `config.yaml` 并先生成备份；`modbus`/`rules` 变更会重启 `gateway-control`，`detect.*` 变更若 `gateway-detect` 为 active 则重启、若为 inactive 且最终 `enabled` 或 `camera_enabled` 为真则启动（两者都关时保持 inactive/idle，不启动）；返回 `{"changed":[...],"acked":0}`，审计 `board.settings`。HMI 保存成功后按服务端实际变更自动应用，提示「已保存并应用。」。

## 9. curl 示例

```bash
# 登录（保存 cookie）
curl -s -c /tmp/gw.cookie -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"***"}' \
  http://192.168.10.48:8080/api/auth/login

# 取总览
curl -s -b /tmp/gw.cookie http://192.168.10.48:8080/api/overview

# 校验并保存（需 CSRF）
CSRF=$(curl -s -b /tmp/gw.cookie http://192.168.10.48:8080/api/me | python3 -c 'import sys,json;print(json.load(sys.stdin)["data"]["csrf_token"])')
curl -s -b /tmp/gw.cookie -H "X-GW-CSRF: $CSRF" -H 'Content-Type: application/json' \
  -d '{"data":{"modbus":{"poll_interval":0.5}}}' \
  http://192.168.10.48:8080/api/config/save

# 板端快照（本机）
curl -s -H 'X-GW-Board: 1' http://127.0.0.1:8080/api/board/bootstrap

# 重启 control
curl -s -b /tmp/gw.cookie -X POST -H "X-GW-CSRF: $CSRF" \
  http://192.168.10.48:8080/api/services/gateway-control/restart
```

## 10. 兼容与版本

- 路径版本化不做 `/v1` 前缀：内网单机、前后端同包发布，升级保证同版本一致。
- 新增响应字段不视为破坏性变更；删除/改名字段必须同步升级页面并写入变更记录。
- `GET /api/health` 的 `version` 可用于页面提示“前端与后端版本不一致，请刷新”。

## 11. 安全注意事项

1. 服务监听 `0.0.0.0:8080`；启用 HTTPS 时另监听 `security.web.host:8443`。两者都用防火墙/允许网段限制到管理网，不暴露到公网。
2. session token 随机 32 字节，Cookie 不落 localStorage。
3. 所有路径参数先做正则白名单再拼接，禁止 `..`、绝对路径、URL 编码绕过。
4. 命令执行使用参数列表（`subprocess.run([...])`），不使用 `shell=True`；unit/接口名来自白名单而非用户输入。
5. 配置写入使用 `os.open(..., 0o600)` + 临时文件 + `os.replace`，避免半写文件。
6. 错误响应不回显堆栈；500 只返回 `INTERNAL`，细节进 journal。
7. 备份目录 `/etc/gateway/backups` 权限 0700，只有 root 可读；`mysql.env` 0600。

## 12. 待确认问题

| 编号 | 问题 | 当前默认 |
|---|---|---|
| Q1 | 板端报警确认是否新增独立端点？ | 已新增独立端点 `POST /api/board/alerts/ack` 与 `POST /api/board/alerts/delete`（见 5.2），`bootstrap` 的 `ack` 字段保留兼容 |
| Q2 | 从机历史是否支持导出 CSV？ | 暂不提供，页面只展示 |
| Q3 | 配置保存是否需要乐观锁版本号？ | 用文件 mtime 做 409 检测 |
| Q4 | MQTT 密码是否支持外部 secret 文件？ | 先支持内联，后续可加 `mqtt.password_file` |
| Q5 | 历史导出 CSV 与数据库备份下载是否开放？ | 暂不提供下载；备份只在服务器本地保留 14 份 |
| Q6 | 会话是否支持“记住我 30 天”？ | 暂不提供，固定 12h 过期 |
| Q7 | 板端 PIN 忘记怎么办？ | 串口删除 `/etc/gateway/hmi-pin.json` 即禁用（无需重启），再在 Web 重新设置 |
| 2026-12-17 | 0.21 | v1.3.2：API 端点与契约不变；OTA 上传上限提升（`MAX_BODY=24MB`、表单 base64 16MB、包上限 16MB），超限 413 消息动态；`/api/version` 示例更新为 1.3.2；静态资源 v3.22 |
