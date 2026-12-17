#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置字段元数据: 17 个功能配置页的唯一事实源。

服务端:
- GET /api/config/schema 直接返回 pages()
- POST /api/config/validate|save 用 validate_values()/merge_values()

前端:
- app.js 按 page.fields 生成表单, 不写死字段。

约定:
- 每个 field 用点号 path 指向 config.yaml 的键, 例如 "storage.max_rows"。
- type: text | int | float | bool | enum | path | secret
- group: basic(默认) | advanced; advanced 由前端收进折叠区
- format: host | cidr | identity | imsi | iface | video; 用于文本字段的额外校验
- allow_empty: true 允许空字符串(如 eap_id / remote_gw)
- special 页(slaves/rules/users/system/backup/vpn/fleet)由前端专用组件渲染,
  fields 可为空。
"""
import copy
import ipaddress
import re

PAGES = [
    {
        "id": "gateway", "title": "网关身份", "section": "基础配置",
        "path": "#/config/gateway", "restart_units": ["gateway-control", "gateway-uplink"],
        "desc": "设备唯一标识与现场名称; 上云 client_id 与多台设备区分都依赖这里。",
        "fields": [
            {"path": "gateway.device_id", "label": "设备 ID", "type": "text", "default": "rk3588-gw-001",
             "help": "3-64 位字母数字/_.-; 同时作为 MQTT client_id"},
            {"path": "gateway.site", "label": "现场名称", "type": "text", "default": "factory-A",
             "help": "例如 factory-A / 一号线"},
        ],
    },
    {
        "id": "storage", "title": "存储与队列", "section": "基础配置",
        "path": "#/config/storage", "restart_units": ["gateway-control", "gateway-uplink"],
        "desc": "断网续传用的本地 SQLite 队列; 与 MySQL 业务库职责不重叠。",
        "fields": [
            {"path": "storage.db_path", "label": "队列文件", "type": "path", "default": "/var/lib/gateway/queue.db",
             "readonly": True},
            {"path": "storage.max_rows", "label": "队列上限", "type": "int", "default": 50000,
             "min": 1000, "max": 500000, "unit": "条", "help": "超过后优先丢弃最老遥测，尽量保留检测事件"},
            {"path": "storage.queue_warn_percent", "label": "队列告警阈值", "type": "int", "default": 80,
             "min": 50, "max": 95, "unit": "%", "help": "队列占用达到该比例时产生健康告警"},
            {"path": "health.queue_age_warn_seconds", "label": "队列最老事件告警", "type": "int",
             "default": 300, "min": 30, "max": 86400, "unit": "秒", "group": "advanced",
             "help": "最早一条未上传事件超过该时长时产生低等级告警"},
            {"path": "health.disk_free_percent", "label": "磁盘剩余告警", "type": "int",
             "default": 10, "min": 1, "max": 50, "unit": "%", "group": "advanced",
             "help": "根分区剩余空间低于该比例时产生中等级告警"},
            {"path": "health.cert_warn_days", "label": "证书到期告警", "type": "int",
             "default": 30, "min": 1, "max": 365, "unit": "天", "group": "advanced"},
            {"path": "health.backup_warn_hours", "label": "备份过期告警", "type": "int",
             "default": 36, "min": 1, "max": 720, "unit": "小时", "group": "advanced",
             "help": "最近全量备份超过该时长时产生低等级告警"},
        ],
    },
    {
        "id": "slaves", "title": "从机管理", "section": "采集",
        "path": "#/config/slaves", "restart_units": ["gateway-control", "gateway-mqtt-ingest"],
        "special": "slaves",
        "desc": "从机清单; 每台可选 Modbus(tcp/rtu) 或 MQTT 上报。未配置列表时沿用旧版单从机字段。",
        "fields": [],
    },
    {
        "id": "polling", "title": "采集轮询", "section": "采集",
        "path": "#/config/polling", "restart_units": ["gateway-control"],
        "desc": "单从机兼容字段与轮询周期; 多从机时每个从机仍用同一周期。",
        "fields": [
            {"path": "modbus.poll_interval", "label": "轮询周期", "type": "float", "default": 1.0,
             "min": 0.2, "max": 60.0, "unit": "秒"},
            {"path": "modbus.mode", "label": "默认模式", "type": "enum", "default": "tcp",
             "options": [{"value": "tcp", "label": "Modbus TCP"}, {"value": "rtu", "label": "Modbus RTU"}]},
            {"path": "modbus.host", "label": "从机地址", "type": "text", "default": "127.0.0.1"},
            {"path": "modbus.port", "label": "从机端口", "type": "int", "default": 5020,
             "min": 1, "max": 65535},
            {"path": "modbus.unit_id", "label": "从机地址号", "type": "int", "default": 255,
             "min": 0, "max": 247},
            {"path": "modbus.device", "label": "RTU 串口", "type": "path", "default": "/dev/ttyS3"},
            {"path": "modbus.baudrate", "label": "RTU 波特率", "type": "enum", "default": 9600,
             "options": [{"value": 4800, "label": "4800"}, {"value": 9600, "label": "9600"},
                          {"value": 19200, "label": "19200"}, {"value": 115200, "label": "115200"}]},
            {"path": "control.safe_level", "label": "安全值", "type": "int", "default": 0,
             "min": 0, "max": 65535, "group": "advanced",
             "help": "通信中断/停机时写入保持寄存器的值；0 表示不改变"},
            {"path": "control.safe_on_start", "label": "启动先写安全值", "type": "bool", "default": True,
             "group": "advanced"},
            {"path": "control.safe_write_on_offline", "label": "离线写安全值", "type": "bool", "default": True,
             "group": "advanced"},
            {"path": "control.safe_write_on_exit", "label": "退出写安全值", "type": "bool", "default": False,
             "group": "advanced"},
            {"path": "control.verify_readback", "label": "写后回读校验", "type": "bool", "default": True,
             "group": "advanced"},
            {"path": "control.write_on_change", "label": "变化才写", "type": "bool", "default": True,
             "group": "advanced"},
            {"path": "control.heartbeat_register", "label": "心跳寄存器", "type": "int", "default": 0,
             "min": 0, "max": 65535, "group": "advanced",
             "help": "0 表示关闭；非 0 时按周期写递增计数"},
            {"path": "control.heartbeat_period", "label": "心跳周期", "type": "int", "default": 1,
             "min": 1, "max": 3600, "unit": "秒", "group": "advanced"},
        ],
    },
    {
        "id": "rules", "title": "规则与报警", "section": "采集",
        "path": "#/config/rules", "restart_units": ["gateway-control"],
        "special": "rules",
        "desc": "阈值规则与连续 NG 停机规则; 报警等级 1=报警 2=停机。",
        "fields": [],
    },
    {
        "id": "mqtt", "title": "MQTT 上行", "section": "上行",
        "path": "#/config/mqtt", "restart_units": ["gateway-uplink", "gateway-mqtt-ingest"],
        "desc": "遥测/报警发布到 broker 的参数。",
        "fields": [
            {"path": "mqtt.host", "label": "Broker 地址", "type": "text", "default": "127.0.0.1"},
            {"path": "mqtt.port", "label": "Broker 端口", "type": "int", "default": 1883,
             "min": 1, "max": 65535},
            {"path": "mqtt.topic_prefix", "label": "主题前缀", "type": "text", "default": "gateway/rk3588"},
            {"path": "mqtt.keepalive", "label": "Keepalive", "type": "int", "default": 60,
             "min": 5, "max": 3600, "unit": "秒"},
            {"path": "mqtt.reconnect_delay", "label": "重连间隔", "type": "int", "default": 5,
             "min": 1, "max": 300, "unit": "秒"},
            {"path": "mqtt.qos", "label": "QoS", "type": "enum", "default": 1,
             "options": [{"value": 0, "label": "0"}, {"value": 1, "label": "1"}, {"value": 2, "label": "2"}]},
            {"path": "mqtt.tls_enabled", "label": "启用 TLS (8883)", "type": "bool", "default": False},
            {"path": "mqtt.tls_ca", "label": "CA 证书", "type": "path",
             "default": "/etc/gateway/tls/mqtt-ca.crt", "group": "advanced"},
            {"path": "mqtt.tls_cert", "label": "Broker 服务端证书", "type": "path", "default": "",
             "allow_empty": True, "group": "advanced",
             "help": "留空使用 Web 证书；mTLS 时不能填写客户端证书"},
            {"path": "mqtt.tls_key", "label": "Broker 服务端私钥", "type": "path", "default": "",
             "allow_empty": True, "group": "advanced"},
            {"path": "mqtt.client_ca", "label": "网关客户端 CA", "type": "path",
             "default": "/etc/gateway/tls/mqtt-ca.crt", "allow_empty": True,
             "group": "advanced", "help": "留空回退 mqtt.tls_ca；用于校验 Broker 证书"},
            {"path": "mqtt.client_cert", "label": "网关客户端证书", "type": "path",
             "default": "/etc/gateway/tls/gateway-client.crt",
             "allow_empty": True, "group": "advanced",
             "help": "双向 TLS 时网关作为客户端使用的证书（由安全页签发）"},
            {"path": "mqtt.client_key", "label": "网关客户端私钥", "type": "path",
             "default": "/etc/gateway/tls/gateway-client.key",
             "allow_empty": True, "group": "advanced"},
            {"path": "mqtt.mtls_enabled", "label": "启用双向 TLS", "type": "bool", "default": False,
             "group": "advanced",
             "help": "Broker 要求客户端证书；启用后 MQTT 客户端必须提供客户端证书与私钥"},
            {"path": "mqtt.mtls_gateway_cn", "label": "网关证书 CN", "type": "text", "default": "gateway",
             "allow_empty": True, "group": "advanced",
             "help": "网关客户端证书 CN；从机证书用 slave-<id>", "format": "host"},
            {"path": "mqtt.mqtts_host", "label": "MQTTS 监听地址", "type": "text", "default": "0.0.0.0",
             "group": "advanced"},
            {"path": "mqtt.mqtts_port", "label": "MQTTS 端口", "type": "int", "default": 8883,
             "min": 1024, "max": 65535, "group": "advanced"},
            {"path": "mqtt.username", "label": "网关账号", "type": "text", "default": "gateway",
             "group": "advanced"},
            {"path": "mqtt.password", "label": "网关密码", "type": "secret", "format": "password",
             "group": "advanced"},
            {"path": "mqtt.slave_username", "label": "从机账号", "type": "text", "default": "slave",
             "group": "advanced"},
            {"path": "mqtt.slave_password", "label": "从机密码", "type": "secret", "format": "password",
             "group": "advanced"},
            {"path": "mqtt.ingest_enabled", "label": "MQTT 从机接入", "type": "bool", "default": True,
             "help": "作用：接收 MQTT 从机上报的温压数据，写入实时、历史、报警和上传队列。\n主题：主题前缀 + /slave/ + 从机ID + /telemetry\n示例：gateway/rk3588/slave/slave-1/telemetry\n前提：从机模式设为 MQTT，且从机 ID 与「从机管理」一致。"},
            {"path": "mqtt.offline_timeout", "label": "从机离线超时", "type": "int", "default": 15,
             "min": 5, "max": 300, "unit": "秒",
             "help": "超过该时间没有遥测就标记为未接入"},
        ],
    },
    {
        "id": "protocols", "title": "协议接入", "section": "上行",
        "path": "#/config/protocols",
        "restart_units": ["gateway-modbus-slave", "gateway-opcua", "gateway-mqtt-cmd"],
        "desc": "把网关数据开放给 SCADA/OPC UA 客户端，并允许 MQTT 下行控制；默认全部关闭。",
        "fields": [
            {"path": "protocols.modbus_slave.enabled", "label": "Modbus TCP 从站", "type": "bool", "default": False,
             "help": "开启后 SCADA 可读取网关寄存器；只读，除非显式允许写入控制"},
            {"path": "protocols.modbus_slave.host", "label": "从站监听地址", "type": "text", "default": "0.0.0.0"},
            {"path": "protocols.modbus_slave.port", "label": "从站端口", "type": "int", "default": 15020,
             "min": 1024, "max": 65535},
            {"path": "protocols.modbus_slave.unit_id", "label": "从站单元号", "type": "int", "default": 1,
             "min": 1, "max": 247},
            {"path": "protocols.modbus_slave.base_address", "label": "起始寄存器", "type": "int", "default": 0,
             "min": 0, "max": 60000},
            {"path": "protocols.modbus_slave.slave_stride", "label": "每台从机跨度", "type": "int", "default": 10,
             "min": 6, "max": 100, "unit": "寄存器", "group": "advanced",
             "help": "温度+0/压力+2/控制+4/在线+5；按从机顺序依次排布"},
            {"path": "protocols.modbus_slave.allow_write", "label": "允许写控制寄存器", "type": "bool", "default": False,
             "group": "advanced", "help": "写入只改变控制命令，不直接写现场寄存器；需控制服务执行"},
            {"path": "protocols.opcua.enabled", "label": "OPC UA 服务", "type": "bool", "default": False,
             "help": "只读 OPC UA server；变量位于 Objects/Gateway/Slaves/<id>"},
            {"path": "protocols.opcua.host", "label": "OPC UA 监听地址", "type": "text", "default": "0.0.0.0"},
            {"path": "protocols.opcua.port", "label": "OPC UA 端口", "type": "int", "default": 4840,
             "min": 1024, "max": 65535},
            {"path": "protocols.opcua.namespace", "label": "命名空间", "type": "text", "default": "urn:rk3588:gateway"},
            {"path": "protocols.opcua.publish_interval", "label": "刷新周期", "type": "float", "default": 1.0,
             "min": 0.2, "max": 60.0, "unit": "秒"},
            {"path": "protocols.mqtt_cmd.enabled", "label": "MQTT 下行控制", "type": "bool", "default": False,
             "help": "订阅 <主题前缀>/cmd/#；命令写入 state.json，由控制服务执行"},
        ],
    },
    {
        "id": "detect", "title": "AI 检测", "section": "上行",
        "path": "#/config/detect", "restart_units": ["gateway-detect"],
        "desc": "RKNN 模型、阈值与图片目录; 修改后重启 gateway-detect。",
        "fields": [
            {"path": "detect.enabled", "label": "启用 AI 检测", "type": "bool", "default": True,
             "help": "关闭后停止推理与 NG 判定；相机模式下预览仍继续（不加载模型、不画框、不产生 NG 事件）。"},
            {"path": "detect.camera_enabled", "label": "启用相机采集", "type": "bool", "default": True,
             "help": "仅相机模式（source=camera）生效；关闭后停止取流与预览，检测服务保持运行。图片目录模式忽略此项。"},
            {"path": "detect.model", "label": "模型文件", "type": "path", "default": "/opt/gateway/models/pcb_finetune_fp16.rknn"},
            {"path": "detect.weight", "label": "权重文件", "type": "path", "default": "/opt/gateway/models/pcb_finetune_fp16.weight"},
            {"path": "detect.conf_thres", "label": "置信度阈值", "type": "float", "default": 0.5,
             "min": 0.05, "max": 0.99, "step": 0.01},
            {"path": "detect.nms_thres", "label": "NMS 阈值", "type": "float", "default": 0.45,
             "min": 0.05, "max": 0.99, "step": 0.01},
            {"path": "detect.source", "label": "图片来源", "type": "enum", "default": "image",
             "options": [{"value": "image", "label": "图片目录"}, {"value": "camera", "label": "相机实时检测"}],
             "help": "图片目录：投递图片后检测；相机：从 /dev/video 实时取流并画框预览。保存后需应用并重启检测服务。"},
            {"path": "detect.camera_device", "label": "相机设备", "type": "text", "default": "/dev/video-camera0",
             "format": "video",
             "help": "默认 /dev/video-camera0（IMX415）；保存不要求相机当前已插入，启动失败会在检测画面提示。"},
            {"path": "detect.camera_width", "label": "相机宽度", "type": "int", "default": 1280, "min": 640, "max": 1920},
            {"path": "detect.camera_height", "label": "相机高度", "type": "int", "default": 720, "min": 480, "max": 1080},
            {"path": "detect.camera_fps", "label": "相机帧率", "type": "float", "default": 8.0, "min": 1.0, "max": 15.0,
             "unit": "fps", "help": "采集/推理帧率；预览按采集帧率实时更新（受写盘与页面轮询能力限制）。"},
            {"path": "detect.camera_event_interval", "label": "结果采样间隔", "type": "float", "default": 2.0,
             "min": 1.0, "max": 60.0, "unit": "秒",
             "help": "每多少秒更新一次 NG 连击并上报事件；连续 3 次 NG 由控制服务触发停机。"},
            {"path": "detect.camera_rotate", "label": "画面旋转（顺时针）", "type": "enum", "default": 270,
             "options": [{"value": 0, "label": "不旋转"}, {"value": 90, "label": "顺时针 90°"},
                         {"value": 180, "label": "旋转 180°"}, {"value": 270, "label": "逆时针 90°"}],
             "help": "270 = 逆时针旋转 90°（板端安装方向）。只影响预览显示，不影响检测推理。"},
            {"path": "detect.camera_mirror", "label": "画面左右镜像", "type": "bool", "default": False,
             "help": "将预览画面左右翻转，并同步翻转检测框；只影响显示画面，不影响检测推理。保存后需应用并重启 gateway-detect。"},
            {"path": "detect.camera_color_fix", "label": "预览自动白平衡/亮度", "type": "bool", "default": True,
             "help": "修正 IMX415 预览偏绿、发暗；只改显示画面，不改检测输入和结果。"},
            {"path": "detect.camera_auto_exposure", "label": "暗光自动曝光/增益", "type": "bool", "default": True,
             "help": "按画面亮度自动调节 IMX415 曝光与模拟增益，低光下改善预览和检测输入；\n零光照仍需补光灯。仅相机模式生效，需重启 gateway-detect。"},
            {"path": "detect.image_dir", "label": "待检测目录", "type": "path", "default": "/var/lib/gateway/inbox"},
            {"path": "detect.processed_dir", "label": "已处理目录", "type": "path", "default": "/var/lib/gateway/processed"},
            {"path": "detect.output_dir", "label": "结果目录", "type": "path", "default": "/var/lib/gateway/out"},
            {"path": "detect.poll_interval", "label": "扫描间隔", "type": "float", "default": 1.0,
             "min": 0.2, "max": 60.0, "unit": "秒"},
        ],
    },
    {
        "id": "vpn", "title": "VPN / IPsec", "section": "安全",
        "path": "#/config/vpn", "restart_units": [], "special": "vpn",
        "desc": "支持 EAP-AKA / PSK / 证书三种认证，可随时切换发起、响应或双向角色；密钥和私钥不回显。",
        "fields": [
            {"path": "vpn.enabled", "label": "启用隧道", "type": "bool", "default": True},
            {"path": "vpn.auth", "label": "认证方式", "type": "enum", "default": "eap-aka",
             "options": [{"value": "eap-aka", "label": "EAP-AKA"}, {"value": "psk", "label": "PSK"},
                          {"value": "cert", "label": "证书"}]},
            {"path": "vpn.mode", "label": "隧道角色", "type": "enum", "default": "initiator",
             "options": [{"value": "initiator", "label": "主动连对端"},
                          {"value": "responder", "label": "接受对端连入"},
                          {"value": "both", "label": "双向（both）"}],
             "help": "EAP-AKA 固定主动；PSK/证书可选发起、响应或双向"},
            {"path": "vpn.psk", "label": "预共享密钥（PSK）", "type": "secret", "format": "psk",
             "default": "", "help": "仅 PSK 使用；留空保持不变，填写后切换会轮换 psk.txt"},
            {"path": "vpn.remote_gw", "label": "IPSEC网关", "type": "text", "default": "",
             "allow_empty": True, "format": "host", "help": "对端公网 IP 或主机名；responder 模式可空"},
            {"path": "vpn.local_id", "label": "IPSEC左侧ID", "type": "text", "default": "gateway@atk",
             "format": "identity", "help": "本端 IKE 身份, 如 0469990000010035 或 gateway@atk"},
            {"path": "vpn.remote_id", "label": "IPSEC右侧ID", "type": "text", "default": "peer@plant",
             "format": "identity", "help": "对端 IKE 身份, 如 eapaka"},
            {"path": "vpn.remote_net", "label": "IPSEC右侧掩码", "type": "text", "default": "0.0.0.0/0",
             "format": "cidr", "help": "对端允许的流量网段, 如 0.0.0.0/0"},
            {"path": "vpn.vendor", "label": "安全网关厂家", "type": "enum", "default": "geband",
             "options": [{"value": "geband", "label": "Geband"}, {"value": "generic", "label": "通用"}]},
            {"path": "vpn.ike_proposal", "label": "Ipsec-IKE算法", "type": "enum",
             "default": "aes128-sha1-modp1024",
             "options": [
                 {"value": "aes128-sha1-modp1024", "label": "aes128-sha1-modp1024"},
                 {"value": "aes256-sha1-modp1024", "label": "aes256-sha1-modp1024"},
                 {"value": "aes256-sha256-modp1024", "label": "aes256-sha256-modp1024"},
                 {"value": "aes128-sha256-modp2048", "label": "aes128-sha256-modp2048"},
                 {"value": "aes256-sha256-modp2048", "label": "aes256-sha256-modp2048"},
                 {"value": "aes256gcm16-prfsha256-ecp256", "label": "aes256gcm16-prfsha256-ecp256"}]},
            {"path": "vpn.esp_proposal", "label": "Ipsec-Esp算法", "type": "enum",
             "default": "aes128-sha1-modp1024",
             "options": [
                 {"value": "aes128-sha1-modp1024", "label": "aes128-sha1-modp1024"},
                 {"value": "aes256-sha1-modp1024", "label": "aes256-sha1-modp1024"},
                 {"value": "aes128-sha1", "label": "aes128-sha1"},
                 {"value": "aes256-sha1", "label": "aes256-sha1"},
                 {"value": "aes128-sha256", "label": "aes128-sha256"},
                 {"value": "aes256-sha256", "label": "aes256-sha256"},
                 {"value": "aes256gcm16", "label": "aes256gcm16"},
                 {"value": "3des-sha1", "label": "3des-sha1"}]},
            {"path": "vpn.aka_k", "label": "KI", "type": "secret", "default": "",
             "help": "EAP-AKA Ki, 32 位十六进制; 留空保持不变"},
            {"path": "vpn.aka_opc", "label": "OPC", "type": "secret", "default": "",
             "help": "EAP-AKA OPc, 32 位十六进制; 留空保持不变"},
            {"path": "vpn.local_net", "label": "本地网段", "type": "text", "group": "advanced",
             "default": "192.168.10.0/24", "format": "cidr"},
            {"path": "vpn.pool_cidr", "label": "证书客户端地址池", "type": "text",
             "group": "advanced", "default": "10.98.0.0/24", "format": "cidr",
             "help": "仅证书 responder/both 使用；证书客户端分配到的虚拟 IP 段"},
            {"path": "vpn.eap_id", "label": "EAP 身份（IMSI）", "type": "text",
             "group": "advanced", "default": "", "allow_empty": True, "format": "imsi",
             "help": "14-16 位数字; 留空时若左侧 ID 符合则自动使用"},
            {"path": "vpn.status_cmd", "label": "状态命令", "type": "text", "group": "advanced",
             "default": "swanctl --list-sas"},
            {"path": "vpn.status_timeout", "label": "状态超时", "type": "float", "group": "advanced",
             "default": 2.0, "min": 0.5, "max": 30.0, "unit": "秒"},
            {"path": "vpn.status_interval", "label": "状态间隔", "type": "int", "group": "advanced",
             "default": 30, "min": 5, "max": 3600, "unit": "秒"},
        ],
    },
    {
        "id": "image", "title": "镜像身份", "section": "安全",
        "path": "#/config/image", "restart_units": ["gateway-uplink"],
        "desc": "出厂镜像身份随遥测上报, 用于现场版本排查。",
        "fields": [
            {"path": "image.report", "label": "上报镜像身份", "type": "bool", "default": True},
            {"path": "image.release_file", "label": "身份文件", "type": "path", "default": "/etc/gateway/image-release"},
        ],
    },
    {
        "id": "security", "title": "安全与证书", "section": "安全",
        "path": "#/config/security", "restart_units": ["gateway-web", "gateway-uplink", "gateway-mqtt-ingest"],
        "desc": "管理面 HTTPS、MQTT TLS/账号与报警 webhook；证书可上传或一键生成自签。",
        "fields": [
            {"path": "security.web.enabled", "label": "启用 HTTPS 管理口", "type": "bool", "default": False,
             "help": "启用后额外监听管理口 HTTPS；回环 8080 继续给 HMI"},
            {"path": "security.web.host", "label": "管理口地址", "type": "text", "default": "192.168.10.48",
             "format": "host"},
            {"path": "security.web.port", "label": "管理口端口", "type": "int", "default": 8443,
             "min": 1024, "max": 65535},
            {"path": "security.web.cert", "label": "Web 证书", "type": "path", "default": "/etc/gateway/tls/web.crt",
             "group": "advanced"},
            {"path": "security.web.key", "label": "Web 私钥", "type": "path", "default": "/etc/gateway/tls/web.key",
             "group": "advanced"},
            {"path": "security.web.allowed_cidrs", "label": "管理白名单（IP/CIDR）", "type": "text",
             "default": "127.0.0.1/32,192.168.10.0/24", "group": "advanced",
             "help": "逗号分隔单个 IP 或 CIDR；未列出源默认拒绝；启用 HTTPS 时必填"},
            {"path": "security.network.enabled", "label": "启用管理/业务网络隔离", "type": "bool",
             "default": False,
             "help": "启用后 INPUT 默认拒绝，管理面仅放行白名单；应用后 120 秒内必须确认，否则自动回滚"},
            {"path": "security.network.management_if", "label": "管理口", "type": "text", "default": "eth0",
             "format": "iface", "group": "advanced"},
            {"path": "security.network.wan_if", "label": "WAN 口", "type": "text",
             "default": "wlan0", "format": "iface", "group": "advanced"},
            {"path": "security.network.business_if", "label": "业务口", "type": "text", "default": "",
             "allow_empty": True, "format": "iface", "group": "advanced",
             "help": "现场设备网口；留空表示不启用独立业务区"},
            {"path": "security.network.business_cidrs", "label": "业务白名单（IP/CIDR）", "type": "text", "default": "",
             "allow_empty": True, "group": "advanced",
             "help": "逗号分隔单个 IP 或 CIDR；仅业务口放行 8883/4840；须先设置业务口，未列出默认拒绝，不能与管理网段重叠"},
            {"path": "security.network.forward_whitelist_enabled", "label": "启用转发白名单", "type": "bool",
             "default": False, "group": "advanced",
             "help": "开启后仅白名单源可从管理口访问 WAN；未列出的新连接一律拒绝（即使转发默认策略为放行）"},
            {"path": "security.network.forward_whitelist", "label": "转发白名单（源 IP/CIDR）", "type": "text",
             "default": "", "allow_empty": True, "group": "advanced",
             "help": "逗号分隔单个 IPv4 或 CIDR（如 192.168.10.20,192.168.10.0/24）；启用转发白名单时必填"},
            {"path": "security.network.allow_ssh", "label": "管理网段允许 SSH", "type": "bool", "default": True,
             "group": "advanced"},
            {"path": "security.network.allow_http_8080", "label": "管理网段允许 HTTP 8080", "type": "bool",
             "default": True, "group": "advanced",
             "help": "HMI 走回环不受影响；关闭后 PC 只能通过 HTTPS 8443 访问"},
            {"path": "security.network.forward_default", "label": "转发默认策略", "type": "enum",
             "default": "drop",
             "options": [{"value": "drop", "label": "拒绝"}, {"value": "accept", "label": "放行"}],
             "group": "advanced"},
            {"path": "security.network.rollback_seconds", "label": "确认超时", "type": "int",
             "default": 120, "min": 30, "max": 600, "unit": "秒", "group": "advanced"},
            {"path": "security.metrics_enabled", "label": "启用 Prometheus 指标", "type": "bool",
             "default": False,
             "help": "开启 /metrics；默认关闭，远程抓取必须配置 token"},
            {"path": "security.metrics_token", "label": "指标抓取令牌", "type": "secret", "default": "",
             "allow_empty": True, "group": "advanced",
             "help": "Prometheus 使用 Authorization: Bearer <token>；留空仅回环可读"},
            {"path": "security.alert.webhook_url", "label": "报警 Webhook", "type": "text", "default": "",
             "allow_empty": True, "group": "advanced",
             "help": "新报警/恢复时 POST JSON；留空关闭"},
            {"path": "security.alert.min_severity", "label": "外发最低等级", "type": "enum", "default": 3,
             "options": [{"value": 1, "label": "低"}, {"value": 2, "label": "中"}, {"value": 3, "label": "高"}],
             "group": "advanced"},
            {"path": "security.alert.timeout", "label": "Webhook 超时", "type": "float", "default": 5,
             "min": 1, "max": 30, "unit": "秒", "group": "advanced"},
        ],
    },
    {
        "id": "users", "title": "用户与权限", "section": "安全",
        "path": "#/config/users", "restart_units": [],
        "special": "users",
        "desc": "账号、角色与锁定状态; 角色 admin/engineer/viewer。",
        "fields": [],
    },
    {
        "id": "ota", "title": "OTA 升级", "section": "系统",
        "path": "#/ota", "restart_units": [],
        "special": "ota",
        "desc": "上传带签名的升级包，写入 /opt/gateway 后延迟重启；健康检查失败自动回滚。",
        "fields": [
            {"path": "ota.channel", "label": "升级通道", "type": "enum", "default": "stable",
             "options": [{"value": "stable", "label": "稳定版"},
                         {"value": "beta", "label": "测试版"}]},
            {"path": "ota.allow_downgrade", "label": "允许降级", "type": "bool",
             "default": False, "group": "advanced",
             "help": "默认拒绝安装低于当前版本的包；仅排障时打开"},
        ],
    },
    {
        "id": "fleet", "title": "网关集群", "section": "系统",
        "path": "#/fleet", "restart_units": [],
        "special": "fleet",
        "desc": "主网关纳管其它网关; 共享令牌认证，批量巡检/诊断/重启/配置下发。",
        "fields": [
            {"path": "fleet.enabled", "label": "启用集群控制台", "type": "bool", "default": False},
            {"path": "fleet.cluster_name", "label": "集群名称", "type": "text", "default": "factory-A"},
            {"path": "fleet.token", "label": "集群令牌", "type": "secret",
             "help": "32~128 位，所有被管网关需配置相同令牌；留空保持不变"},
        ],
    },
    {
        "id": "system", "title": "系统设置", "section": "系统",
        "path": "#/config/system", "restart_units": [],
        "special": "system",
        "desc": "主机名、时区、NTP 与重启; 属管理员操作。",
        "fields": [],
    },
    {
        "id": "backup", "title": "配置备份", "section": "系统",
        "path": "#/config/backup", "restart_units": [],
        "special": "backup",
        "desc": "每次保存自动生成备份; 可在此恢复。",
        "fields": [],
    },
    {
        "id": "database", "title": "数据库", "section": "系统",
        "path": "#/config/database", "restart_units": ["gateway-control", "gateway-uplink", "gateway-detect"],
        "desc": "MySQL 连接与保留期; 口令在 /etc/gateway/mysql.env, 页面不可见。",
        "fields": [
            {"path": "database.enabled", "label": "启用数据库", "type": "bool", "default": True},
            {"path": "database.host", "label": "主机", "type": "text", "default": "127.0.0.1"},
            {"path": "database.port", "label": "端口", "type": "int", "default": 3306, "min": 1, "max": 65535},
            {"path": "database.name", "label": "库名", "type": "text", "default": "gateway"},
            {"path": "database.user", "label": "用户", "type": "text", "default": "gateway"},
            {"path": "database.password_file", "label": "口令文件", "type": "path", "default": "/etc/gateway/mysql.env"},
            {"path": "database.connect_timeout", "label": "连接超时", "type": "int", "default": 3, "min": 1, "max": 30, "unit": "秒"},
            {"path": "database.history_retention_days", "label": "历史保留", "type": "int", "default": 30, "min": 1, "max": 3650, "unit": "天"},
            {"path": "database.alerts_retention_days", "label": "报警保留", "type": "int", "default": 365, "min": 1, "max": 3650, "unit": "天"},
            {"path": "database.api_calls_retention_days", "label": "调用记录保留", "type": "int", "default": 30, "min": 1, "max": 3650, "unit": "天"},
            {"path": "database.audit_retention_days", "label": "审计保留", "type": "int", "default": 365, "min": 1, "max": 3650, "unit": "天"},
        ],
    },
]

PAGE_IDS = [p["id"] for p in PAGES]
_BY_ID = {p["id"]: p for p in PAGES}
_FIELDS = {}
for _p in PAGES:
    for _f in _p["fields"]:
        _FIELDS[_f["path"]] = _f


def pages():
    return PAGES


def page(page_id):
    return _BY_ID.get(page_id)


def fields():
    return _FIELDS


def secret_paths():
    return [p for p, f in _FIELDS.items() if f.get("type") == "secret"]


_MISSING = object()


def mask_secrets(cfg):
    """返回配置副本, 把所有 secret 字段置空; 原配置对象不被修改。"""
    out = copy.deepcopy(cfg) if isinstance(cfg, dict) else cfg
    if not isinstance(out, dict):
        return out
    for path in secret_paths():
        if get_path(out, path, _MISSING) is not _MISSING:
            set_path(out, path, "")
    fleet = out.get("fleet")
    if isinstance(fleet, dict):
        for peer in fleet.get("peers") or []:
            if isinstance(peer, dict):
                peer["token"] = ""
    return out


def get_path(doc, path, default=None):
    cur = doc
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def set_path(doc, path, value):
    parts = path.split(".")
    cur = doc
    for part in parts[:-1]:
        if not isinstance(cur.get(part), dict):
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = value


def _coerce(field, value):
    """按元数据把 JSON 值转成 Python 值; 非法抛 ValueError。"""
    typ = field["type"]
    if typ == "bool":
        if isinstance(value, bool):
            return value
        if value in (0, 1, "0", "1", "true", "false", "True", "False"):
            return bool(int(value)) if str(value).isdigit() else str(value).lower() == "true"
        raise ValueError("必须是布尔值")
    if typ == "int":
        if isinstance(value, bool):
            raise ValueError("必须是整数")
        try:
            iv = int(value)
        except (TypeError, ValueError):
            raise ValueError("必须是整数")
        if "min" in field and iv < field["min"]:
            raise ValueError("不能小于 %s" % field["min"])
        if "max" in field and iv > field["max"]:
            raise ValueError("不能大于 %s" % field["max"])
        return iv
    if typ == "float":
        try:
            fv = float(value)
        except (TypeError, ValueError):
            raise ValueError("必须是数字")
        if "min" in field and fv < field["min"]:
            raise ValueError("不能小于 %s" % field["min"])
        if "max" in field and fv > field["max"]:
            raise ValueError("不能大于 %s" % field["max"])
        return fv
    if typ == "enum":
        options = field.get("options", [])
        for opt in options:
            # HTML select 提交的是字符串；数字枚举（QoS/波特率）要按字符串
            # 等价匹配后回写 schema 的原生类型（"1" -> 1）。
            if opt["value"] == value or str(opt["value"]) == str(value):
                return opt["value"]
        allowed = [opt["value"] for opt in options]
        raise ValueError("必须是 %s 之一" % ", ".join(map(str, allowed)))
    if typ == "secret":
        if value is None:
            return ""
        s = str(value).strip()
        if s in ("", "********"):
            return ""
        if field.get("format") in ("psk", "password"):
            if not (8 <= len(s) <= 128) or re.search(r'[\s"\\]', s):
                raise ValueError("需 8-128 位，且不能包含空白、双引号或反斜杠")
            return s
        if not re.fullmatch(r"[0-9a-fA-F]{32}", s):
            raise ValueError("必须是 32 位十六进制")
        return s.lower()
    if not isinstance(value, str):
        raise ValueError("必须是字符串")
    value = value.strip()
    if not value:
        if field.get("allow_empty"):
            return ""
        raise ValueError("不能为空")
    fmt = field.get("format")
    if fmt == "cidr":
        try:
            net = ipaddress.ip_network(value, strict=False)
        except ValueError:
            raise ValueError("必须是 IPv4 网段, 如 192.168.10.0/24")
        if net.version != 4:
            raise ValueError("只支持 IPv4 网段")
        return str(net)
    if fmt == "host":
        try:
            ipaddress.IPv4Address(value)
        except ValueError:
            if not re.fullmatch(
                    r"(?=.{1,253}$)([A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
                    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", value):
                raise ValueError("必须是 IPv4 地址或主机名")
        return value
    if fmt == "identity":
        if value != "%any" and not re.fullmatch(r"[A-Za-z0-9@._:+-]{1,64}", value):
            raise ValueError("只能是 1-64 位字母数字及 @ . _ : + -，或 %any")
        return value
    if fmt == "imsi":
        if not re.fullmatch(r"\d{14,16}", value):
            raise ValueError("必须是 14-16 位数字 IMSI")
        return value
    if fmt == "iface":
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", value):
            raise ValueError("必须是 1-15 位网卡名，如 eth0")
        return value
    if fmt == "video":
        if not re.fullmatch(r"/dev/video[A-Za-z0-9_.-]*", value) or ".." in value:
            raise ValueError("必须是 /dev/video 开头的设备路径，如 /dev/video-camera0")
        return value
    return value


def validate_values(page_id, values):
    """校验页面提交值; 返回 (clean, errors) —— errors 是 [{field,message}]。"""
    page_def = _BY_ID.get(page_id)
    if page_def is None:
        return {}, [{"field": "", "message": "未知配置页 %s" % page_id}]
    clean, errors = {}, []
    if not isinstance(values, dict):
        return {}, [{"field": "", "message": "values 必须是对象"}]
    for path, value in values.items():
        field = _FIELDS.get(path)
        if field is None:
            errors.append({"field": path, "message": "字段不在本页 schema 中"})
            continue
        try:
            clean[path] = _coerce(field, value)
        except ValueError as exc:
            errors.append({"field": path, "message": "%s: %s" % (field.get("label", path), exc)})
    return clean, errors


def merge_values(cfg, page_id, values):
    """把扁平字段写回配置 dict（脏值在此前已校验）。"""
    page_def = _BY_ID.get(page_id)
    if page_def is None:
        raise ValueError("未知配置页 %s" % page_id)
    for path, value in values.items():
        field = _FIELDS.get(path) or {}
        if field.get("type") == "secret" and value in (None, ""):
            # 空密钥表示“沿用已保存值”, 不覆盖原 secret。
            continue
        set_path(cfg, path, value)
    return cfg


def restart_units(page_ids):
    units = []
    for pid in page_ids:
        for unit in (_BY_ID.get(pid) or {}).get("restart_units", []):
            if unit not in units:
                units.append(unit)
    return units
