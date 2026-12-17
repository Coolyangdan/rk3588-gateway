# RK3588 网关代码目录

本目录是 RK3588 智能网关的用户态实现（v1.3.2；rootfs 镜像基线 `1.3.2-20261217`）。

- 项目总览与快速入口：[根 README](../../README.md)
- 完整项目说明：[docs/00-项目说明.md](../../docs/00-项目说明.md)
- 技术栈、模块地图与交接：[docs/05-技术栈与项目说明.md](../../docs/05-技术栈与项目说明.md)
- 页面 / API / 安装 / 数据模型 / 接口：[docs/01](../../docs/01-页面文档.md)、[docs/02](../../docs/02-API接口文档.md)、[docs/03](../../docs/03-安装部署手册.md)、[docs/06](../../docs/06-数据模型.md)、[docs/07](../../docs/07-南北向接口说明.md)

目录要点：

- `common.py`：`app_version()` 从 `/opt/gateway/VERSION` 读取应用版本（缺失回退 `APP_VERSION=1.3.2`）；
- `webui/`：`app.py` 管理服务、`handlers.py` 路由、`config_schema.py` 配置页 schema、`static/` 静态页面；
- `camera.py` / `detect_service.py`：IMX415 采集与用户态自动曝光/增益（`detect.camera_auto_exposure`）；
- `board_ui/`：Qt 板端 HMI；
- `systemd/`：17 个 service + 5 个 timer；
- `image/`：rootfs 烘焙、provision 与 preflight；
- `ipsec/`、`models/`：VPN 模板与模型文件。

> 旧“阶段 1：服务化 + 数据闭环”说明已由根 README 与 `docs/` 下的当前文档替代。
