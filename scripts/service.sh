#!/usr/bin/env bash
# 神仙道自动化服务 (sxd-bot) 生产环境全生命周期管理脚本
# 统一提供 start/stop/restart/update/status/logs/health/pull/backup 子命令。
#
# @author Ateng
# @since 2026-12-23
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "${SCRIPT_DIR}/docker-compose.yml" ] || [ -f "${SCRIPT_DIR}/compose.yml" ]; then
  DEPLOY_DIR="${SXD_DEPLOY_DIR:-$SCRIPT_DIR}"
elif [ -f "${SCRIPT_DIR}/../docker-compose.yml" ] && [ -d "${SCRIPT_DIR}/../data" ]; then
  DEPLOY_DIR="${SXD_DEPLOY_DIR:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
else
  DEPLOY_DIR="${SXD_DEPLOY_DIR:-/data/sxd-bot}"
fi

HEALTH_TIMEOUT_SEC="${DEPLOY_HEALTH_TIMEOUT:-90}"
BACKUP_KEEP_COUNT="${SXD_BACKUP_KEEP:-7}"
CONTAINER_NAME="${SXD_CONTAINER_NAME:-sxd-bot-server}"

log_info() { printf "[INFO] %s\n" "$1"; }
log_ok() { printf "[OK] %s\n" "$1"; }
log_warn() { printf "[WARN] %s\n" "$1"; }
log_err() { printf "[ERROR] %s\n" "$1" >&2; }

require_deploy_dir() {
  if [ ! -d "$DEPLOY_DIR" ]; then
    log_err "部署目录不存在: $DEPLOY_DIR"
    exit 1
  fi
  if [ ! -f "$DEPLOY_DIR/docker-compose.yml" ] && [ ! -f "$DEPLOY_DIR/compose.yml" ]; then
    log_err "部署目录缺少 docker-compose.yml: $DEPLOY_DIR"
    exit 1
  fi
  cd "$DEPLOY_DIR"
}

compose_cmd() {
  docker compose "$@"
}

cmd_start() {
  require_deploy_dir
  log_info "启动 sxd-bot 容器服务..."
  compose_cmd up -d --remove-orphans
  wait_for_health
  compose_cmd ps
}

cmd_stop() {
  require_deploy_dir
  log_info "停止 sxd-bot 容器服务..."
  compose_cmd stop
  compose_cmd ps
}

cmd_restart() {
  require_deploy_dir
  log_info "重启 sxd-bot 容器服务..."
  compose_cmd restart
  wait_for_health
  compose_cmd ps
}

cmd_pull() {
  require_deploy_dir
  log_info "拉取最新生产容器镜像..."
  compose_cmd pull
}

cmd_status() {
  require_deploy_dir
  compose_cmd ps
}

cmd_logs() {
  require_deploy_dir
  local lines="${1:-100}"
  if [[ ! "$lines" =~ ^[0-9]+$ ]]; then
    log_err "logs 行数参数必须为正整数: $lines"
    exit 1
  fi
  compose_cmd logs --tail "$lines"
}

cmd_health() {
  local status
  status="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$CONTAINER_NAME" 2>/dev/null || echo "missing")"
  log_info "容器 [${CONTAINER_NAME}] 当前状态: ${status}"
  if [ "$status" = "healthy" ]; then
    return 0
  fi
  return 1
}

wait_for_health() {
  local timeout="${HEALTH_TIMEOUT_SEC}"
  if [[ ! "$timeout" =~ ^[0-9]+$ ]]; then
    timeout=90
  fi
  local elapsed=0
  local interval=3
  log_info "等待容器 [${CONTAINER_NAME}] 健康检查通过 (超时: ${timeout}s)..."
  while [ "$elapsed" -lt "$timeout" ]; do
    local status
    status="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$CONTAINER_NAME" 2>/dev/null || echo "missing")"
    if [ "$status" = "healthy" ]; then
      log_ok "容器健康检查通过 (${elapsed}s)"
      return 0
    fi
    if [ "$status" = "unhealthy" ] || [ "$status" = "exited" ] || [ "$status" = "dead" ]; then
      log_err "容器异常状态: ${status}，输出近期日志供排查:"
      compose_cmd logs --tail 60 || true
      return 1
    fi
    sleep "$interval"
    elapsed=$((elapsed + interval))
  done
  log_err "等待容器健康检查超时 (${timeout}s)，输出近期日志供排查:"
  compose_cmd logs --tail 60 || true
  return 1
}

cmd_backup() {
  require_deploy_dir
  local data_dir="${DEPLOY_DIR}/data"
  if [ ! -d "$data_dir" ]; then
    log_warn "未找到 data 目录 (${data_dir})，跳过备份。"
    return 0
  fi
  local backup_dir="${DEPLOY_DIR}/backups"
  mkdir -p "$backup_dir"
  local ts
  ts="$(date +%Y%m%d_%H%M%S)"
  local archive="${backup_dir}/data_${ts}.tar.gz"
  log_info "正在备份持久化数据目录至 ${archive} ..."
  # 若容器运行且内置 python，先对 SQLite 库执行轻量 checkpoint 提高备份一致性
  if docker ps --filter "name=^${CONTAINER_NAME}$" --filter "status=running" -q | grep -q .; then
    docker exec "$CONTAINER_NAME" python -c "
import glob, sqlite3
for p in glob.glob('/app/data/*.sqlite') + glob.glob('/app/data/*.db'):
    try:
        c = sqlite3.connect(p, timeout=5.0)
        c.execute('PRAGMA wal_checkpoint(PASSIVE);')
        c.close()
    except Exception:
        pass
" >/dev/null 2>&1 || true
  fi
  tar -czf "$archive" -C "$DEPLOY_DIR" data
  log_ok "备份完成: ${archive}"

  # 按修改时间倒序保留最近 N 份备份
  local keep="${BACKUP_KEEP_COUNT}"
  if [[ "$keep" =~ ^[0-9]+$ ]] && [ "$keep" -gt 0 ]; then
    # shellcheck disable=SC2012
    ls -1t "${backup_dir}"/data_*.tar.gz 2>/dev/null | tail -n +$((keep + 1)) | xargs -r rm -f || true
  fi
}

cmd_update() {
  require_deploy_dir
  log_info "开始执行 sxd-bot 生产环境无感更新 (目录: ${DEPLOY_DIR})..."
  cmd_backup || log_warn "数据备份出现异常，继续执行滚动更新流程前请留意日志。"
  log_info "[1/3] 拉取最新容器镜像..."
  compose_cmd pull
  log_info "[2/3] 重建并启动容器..."
  compose_cmd up -d --remove-orphans
  if ! wait_for_health; then
    log_err "更新后容器未通过健康检查！"
    exit 1
  fi
  log_info "[3/3] 清理悬空旧镜像..."
  docker image prune -f >/dev/null 2>&1 || true
  log_ok "更新完毕，当前服务状态："
  compose_cmd ps
}

usage() {
  cat <<EOF
用法: bash service.sh <command> [args]

可用命令:
  start           启动容器并等待健康检查通过
  stop            停止容器服务
  restart         重启容器并等待健康检查通过
  update          备份 data/ → 拉取最新镜像 → 重建容器 → 校验健康 → 清理旧镜像
  pull            仅拉取最新容器镜像
  status          查看容器运行状态
  logs [lines]    查看最近容器日志 (默认 100 行)
  health          检查容器健康状态 (healthy 返回 0)
  backup          打包备份 data/ 至 backups/ (默认保留最近 ${BACKUP_KEEP_COUNT} 份)
  help            显示帮助信息

可选环境变量:
  SXD_DEPLOY_DIR          部署目录 (默认自动推断脚本所在目录，回退 /data/sxd-bot)
  SXD_CONTAINER_NAME      容器名 (默认 sxd-bot-server)
  DEPLOY_HEALTH_TIMEOUT   健康检查等待超时秒数 (默认 90)
  SXD_BACKUP_KEEP         保留备份份数 (默认 7)
EOF
}

ACTION="${1:-status}"
shift || true

case "$ACTION" in
  start) cmd_start "$@" ;;
  stop) cmd_stop "$@" ;;
  restart) cmd_restart "$@" ;;
  update) cmd_update "$@" ;;
  pull) cmd_pull "$@" ;;
  status) cmd_status "$@" ;;
  logs) cmd_logs "$@" ;;
  health) cmd_health "$@" ;;
  backup) cmd_backup "$@" ;;
  help|-h|--help) usage ;;
  *)
    log_err "未知子命令: ${ACTION}"
    usage
    exit 1
    ;;
esac
