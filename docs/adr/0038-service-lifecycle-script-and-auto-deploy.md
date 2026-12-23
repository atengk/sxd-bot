# 服务生命周期管理脚本重构与正式版自动部署

为了收敛生产环境的日常运维入口并补齐发版后的自动更新闭环，决定废弃职责单一的 `scripts/update.sh`，替换为统一的服务生命周期管理脚本 `scripts/service.sh`，同时在 GitHub Actions `release.yml` 中新增受正式版门禁控制的 `deploy-server` 自动部署任务。

- **作者**：Ateng
- **日期**：2026-12-23
- **关联修订**：补充并局部修订 [ADR 0034](./0034-oss-template-integration-containerization-and-server-deployment.md)

## 决策背景与核心考量

1. **统一生命周期入口**：原 `scripts/update.sh` 仅封装 `pull` / `up -d` / `image prune`，缺少启停、重启、日志查看、健康检查轮询及 SQLite 备份能力，且更新后无法在容器异常或未达 `healthy` 时返回非零退出码供 CI 感知。
2. **闭环自动部署**：原有 `release.yml` 仅负责推送 GitHub Release 与双仓库镜像（`ghcr.io` 与阿里云 ACR `registry.cn-chengdu.aliyuncs.com/atengk/sxd-bot`），线上宿主机仍需人工登录执行更新脚本。
3. **预发布隔离与依赖顺序**：`deploy-server` 必须严格依赖 `publish-docker` 成功，并且仅在非预发布正式版（`is_prerelease != 'true'`）触发，防止 `alpha`/`beta`/`rc` 标签或镜像推送失败时误动生产容器。
4. **最小依赖与凭据边界**：自动部署步骤直接使用 Ubuntu Runner 内置的原生 `openssh-client`（零第三方 SSH Action 依赖），私钥通过临时 `mktemp` + `chmod 600` 文件注入并在 `trap EXIT` 立即销毁；参数校验覆盖 `SSH_PORT`、`DEPLOY_DIR` 与 `DEPLOY_HEALTH_TIMEOUT`，避免经变量注入非法 Shell 字符。

## 方案选型与权衡 (Considered Options)

- **宿主机脚本形态**：
  - *选项 A (采纳)*: 单一 `scripts/service.sh` 提供 `start`、`stop`、`restart`、`update`、`pull`、`status`、`logs [lines]`、`health`、`backup`、`help` 子命令；`update` 内置 `PRAGMA wal_checkpoint(PASSIVE)` 备份（默认保留 7 份于 `backups/`）、镜像拉取、容器重建、默认 90 秒健康检查轮询（失败输出近期日志并非零退出）以及悬空镜像清理。
  - *选项 B (放弃)*: 保留 `update.sh` 并再拆分多个散落脚本，增加记忆成本与流水线耦合。
- **CI 远程执行方案**：
  - *选项 A (采纳)*: 原生 `ssh` 配合 GitHub Secrets（`SSH_HOST`、`SSH_PORT`、`SSH_USER`、`SSH_PRIVATE_KEY`）与 Variables（`DEPLOY_DIR=/data/sxd-bot`、`DEPLOY_HEALTH_TIMEOUT=90`），无额外供应链风险。
  - *选项 B (放弃)*: 引入第三方 `appleboy/ssh-action` 等插件，增加维护面与凭据流经第三方代码的攻击面。
- **触发范围**：
  - *选项 A (采纳)*: 仅正式版自动部署，预发布跳过并在发版看板摘要中显式标注。
  - *选项 B (放弃)*: 所有 `v*` 标签均自动部署，存在测试版本污染生产数据的风险。

## 与历史记录差异及安全说明

- **宿主机端口映射差异**：[ADR 0034](./0034-oss-template-integration-containerization-and-server-deployment.md) 历史记录的宿主机映射端口为 `18000:8000`；经线上实际核查，生产环境 `/data/sxd-bot/docker-compose.yml` 使用 `38000:8000` 及绝对卷路径（`/data/sxd-bot/{data,config,logs}`）。本次改造**严禁覆盖**线上 `docker-compose.yml` 与 `.env`，仅替换脚本文件。
- **凭据与密钥管理**：连接参数与私钥仅存于 GitHub Repository Secrets / Variables 与本地受控环境，仓库内与日志中不出现明文主机地址、账号或私钥。
