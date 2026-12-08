#!/usr/bin/env bash
# Research Hub 原子发布脚本（CONTRACT.md 第 9.4 节）。
#
# 流程：快照代码到发布槽 releases/<ts>-<sha> → 在快照上跑门禁(pytest + node --check，测的就是要发的)
#      → 槽内独立 venv → 写 release.env → 原子切换 live 软链 + live.env
#      → 重启服务（启动时 HubDB.init_schema() 幂等结构迁移）→ 轮询 /health 校验 build_id
#      → 标记 .healthy → 只保留最近 N 个发布槽。
#      严禁写入任何种子/演示数据：线上库内容只由真实用户与 Agent 产生（CONTRACT.md 9.4 / 10.3）。
#      健康检查失败自动回滚到上一个健康槽，失败槽改名 *.failed 留档且永不被回滚选中。
#
# 用法：
#   scripts/deploy.sh                 正式发布
#   scripts/deploy.sh --dry-run       只打印计划，不做任何改动
#   scripts/deploy.sh --rollback      回滚到上一个发布槽并重启
#   scripts/deploy.sh --help
# 调试 / 单测开关：--skip-checks --no-sync --no-restart --keep N
#
# 环境变量：
#   RH_DEPLOY_ROOT   发布根目录（默认 ~/.local/share/research-hub）
#   RH_SERVICE       systemd --user 服务名（默认 research-hub.service）
#   RH_HEALTH_URL    健康检查地址（默认 http://127.0.0.1:8770/health）
#   RH_HEALTH_TIMEOUT 健康检查等待秒数（默认 30）

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
ROOT="${RH_DEPLOY_ROOT:-$HOME/.local/share/research-hub}"
SERVICE="${RH_SERVICE:-research-hub.service}"
HEALTH_URL="${RH_HEALTH_URL:-http://127.0.0.1:8770/health}"
HEALTH_TIMEOUT="${RH_HEALTH_TIMEOUT:-30}"
RELEASES="$ROOT/releases"
LIVE="$ROOT/live"
LIVE_ENV="$ROOT/live.env"

DRY_RUN=0
SKIP_CHECKS=0
NO_SYNC=0
NO_RESTART=0
ROLLBACK=0
KEEP=3

log() { printf '[deploy] %s\n' "$*"; }
die() { printf '[deploy] 错误: %s\n' "$1" >&2; exit "${2:-1}"; }

usage() {
  sed -n '2,22p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --skip-checks) SKIP_CHECKS=1 ;;
    --no-sync) NO_SYNC=1 ;;
    --no-restart) NO_RESTART=1 ;;
    --rollback) ROLLBACK=1 ;;
    --keep)
      shift
      [[ "${1:-}" =~ ^[1-9][0-9]*$ ]] || die "--keep 需要正整数" 2
      KEEP="$1"
      ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知参数: $1（--help 查看用法）" 2 ;;
  esac
  shift
done

run() {
  if [[ $DRY_RUN -eq 1 ]]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

# 只列已落定的发布槽（有 release.env；按名称升序 = 时间升序），忽略未完成 / 失败槽
list_releases() {
  [[ -d "$RELEASES" ]] || return 0
  find "$RELEASES" -mindepth 2 -maxdepth 2 -name release.env -printf '%h\n' \
    | xargs -r -n1 basename | grep -v -e '\.failed$' -e '\.tmp$' | sort || true
}

# 比给定槽更早的最新健康槽（无 .healthy 标记时退化为更早的最新已落定槽）
previous_good_release() {
  local current="$1" rel fallback=""
  while IFS= read -r rel; do
    [[ -n "$current" && ! "$rel" < "$current" ]] && continue
    [[ -z "$fallback" ]] && fallback="$rel"
    if [[ -f "$RELEASES/$rel/.healthy" ]]; then
      printf '%s\n' "$rel"
      return 0
    fi
  done < <(list_releases | sort -r)
  [[ -n "$fallback" ]] && printf '%s\n' "$fallback"
  return 0
}

# 正在运行的服务进程所在发布槽（清理时必须保护，--no-restart 场景下它可能不是 live）
running_release() {
  command -v systemctl >/dev/null || return 0
  local pid cwd
  pid="$(systemctl --user show -p MainPID --value "$SERVICE" 2>/dev/null || true)"
  [[ -n "$pid" && "$pid" != 0 ]] || return 0
  cwd="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
  [[ "$cwd" == "$RELEASES/"* ]] && basename "$cwd"
  return 0
}

mark_failed() {
  local rel="$1"
  [[ -d "$RELEASES/$rel" ]] || return 0
  run rm -rf "$RELEASES/$rel.failed"
  run mv -T "$RELEASES/$rel" "$RELEASES/$rel.failed"
}

current_release() {
  if [[ -L "$LIVE" ]]; then
    basename "$(readlink "$LIVE")"
  fi
}

# 原子切换：先建临时软链再 rename 覆盖（单纯 ln -sfn 会先删后建，存在空窗）
switch_live() {
  local target="$1"
  [[ $DRY_RUN -eq 1 || -f "$target/release.env" ]] || die "发布槽不完整（缺 release.env）：$target"
  run cp "$target/release.env" "$LIVE_ENV.tmp"
  run ln -sfn "$target" "$LIVE.tmp"
  run mv -f "$LIVE_ENV.tmp" "$LIVE_ENV"
  run mv -T "$LIVE.tmp" "$LIVE"
}

unit_uses_live() {
  local exec_start workdir
  exec_start="$(systemctl --user show -p ExecStart --value "$SERVICE" 2>/dev/null || true)"
  workdir="$(systemctl --user show -p WorkingDirectory --value "$SERVICE" 2>/dev/null || true)"
  [[ "$exec_start" == *"$LIVE/"* && "$workdir" == "$LIVE"* ]]
}

health_build_id() {
  curl -fsS --max-time 2 "$HEALTH_URL" 2>/dev/null \
    | python3 -c 'import json,sys; print(json.load(sys.stdin).get("build_id",""))' 2>/dev/null || true
}

restart_and_verify() {
  local expected="$1"
  run systemctl --user restart "$SERVICE"
  [[ $DRY_RUN -eq 1 ]] && return 0
  local deadline=$((SECONDS + HEALTH_TIMEOUT)) got=""
  while (( SECONDS < deadline )); do
    got="$(health_build_id)"
    if [[ "$got" == "$expected" ]]; then
      log "健康检查通过：build_id=$got"
      return 0
    fi
    sleep 0.5
  done
  log "健康检查失败：期望 build_id=$expected，实际='${got}'"
  return 1
}

preflight_restart() {
  [[ $NO_RESTART -eq 1 ]] && return 0
  command -v systemctl >/dev/null || die "找不到 systemctl；如只需准备发布槽请加 --no-restart" 3
  if ! unit_uses_live; then
    die "$SERVICE 尚未切换为从 $LIVE 启动（ExecStart/WorkingDirectory 未指向发布槽），重启后 build_id 无法生效。
请先安装 scripts/research-hub.service 并执行 systemctl --user daemon-reload，或加 --no-restart 只准备发布槽。" 3
  fi
}

# ---------- 回滚 ----------
if [[ $ROLLBACK -eq 1 ]]; then
  current="$(current_release)"
  [[ -n "$current" ]] || die "live 软链不存在，无可回滚的版本"
  previous="$(previous_good_release "$current")"
  [[ -n "$previous" ]] || die "没有比当前 $current 更早的可用发布槽"
  preflight_restart
  log "回滚：$current -> $previous"
  switch_live "$RELEASES/$previous"
  if [[ $NO_RESTART -eq 0 ]]; then
    if ! restart_and_verify "$previous"; then
      log "回滚目标健康检查失败，切回 $current"
      switch_live "$RELEASES/$current"
      restart_and_verify "$current" || true
      die "回滚失败，live 已恢复为 $current，请人工排查（journalctl --user -u $SERVICE）"
    fi
    run touch "$RELEASES/$previous/.healthy"
  fi
  log "回滚完成：live -> $previous"
  exit 0
fi

# ---------- 1. 预检与发布槽命名 ----------
cd "$SRC_DIR"
preflight_restart
IN_GIT=0
if command -v git >/dev/null && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  IN_GIT=1
fi
if [[ $IN_GIT -eq 1 ]]; then
  sha="$(git rev-parse --short=10 HEAD 2>/dev/null || echo nohead)"
  if [[ -n "$(git status --porcelain --untracked-files=normal 2>/dev/null)" ]]; then
    sha="${sha}-dirty"
  fi
else
  sha="nogit"
fi
# 使用 Python 标准库生成严格补零的 UTC 毫秒时间戳，兼容 macOS BSD date 与 Ubuntu uutils date (%3N 缺零问题)
ts="$(python3 -c 'from datetime import datetime, timezone; now=datetime.now(timezone.utc); print(now.strftime("%Y%m%dT%H%M%S") + f"{now.microsecond // 1000:03d}Z")')"
NAME="${ts}-${sha}"
RELEASE="$RELEASES/$NAME"
log "发布槽：$RELEASE"

# 未落定（无 release.env）前任何失败都清理掉半成品槽
FINALIZED=0
cleanup_unfinished() {
  if [[ $DRY_RUN -eq 0 && $FINALIZED -eq 0 && -d "$RELEASE" && ! -f "$RELEASE/release.env" ]]; then
    rm -rf "$RELEASE"
  fi
}
trap cleanup_unfinished EXIT

# ---------- 2. 快照代码（git 内：仅跟踪 + 未忽略文件；非 git 目录：排除 .git / .venv / 缓存 / 发布元数据） ----------
# venv 内脚本 shebang 写死绝对路径，所以直接在最终目录名下构建；list_releases 只认有 release.env 的槽。
run mkdir -p "$RELEASE"
if [[ $DRY_RUN -eq 1 ]]; then
  printf '[dry-run] snapshot %s -> %s\n' "$SRC_DIR" "$RELEASE"
elif [[ $IN_GIT -eq 1 ]]; then
  git ls-files -z -co --exclude-standard \
    | while IFS= read -r -d '' f; do [[ -e "$f" ]] && printf '%s\0' "$f"; done \
    | tar --null -T - -cf - | tar -xf - -C "$RELEASE"
else
  tar -cf - --exclude=./.git --exclude=./.venv --exclude=__pycache__ --exclude=.pytest_cache \
    --exclude=.ruff_cache --exclude=./release.env --exclude=./.healthy . | tar -xf - -C "$RELEASE"
fi

# ---------- 3. 门禁：在快照上测，测过的字节即发布的字节 ----------
if [[ $SKIP_CHECKS -eq 0 ]]; then
  log "门禁：uv run pytest -v（发布槽快照）"
  if [[ $DRY_RUN -eq 1 ]]; then
    printf '[dry-run] (cd %s && uv run --frozen pytest -v && node --check static/app.js)\n' "$RELEASE"
  else
    (cd "$RELEASE" && uv run --frozen --quiet pytest -v) || die "pytest 未通过，中止发布（线上未受任何影响）"
    log "门禁：node --check static/app.js + static/views/*.js"
    (cd "$RELEASE" && node --check static/app.js && for f in static/views/*.js; do [[ -f "$f" ]] && node --check "$f"; done) || die "node --check 未通过，中止发布（线上未受任何影响）"
    rm -rf "$RELEASE/.pytest_cache"
  fi
else
  log "已跳过门禁（--skip-checks）"
fi

# ---------- 4. 发布槽独立运行环境（去掉开发依赖） ----------
if [[ $NO_SYNC -eq 0 ]]; then
  log "发布槽独立运行环境（uv sync --frozen --no-dev）"
  if [[ $DRY_RUN -eq 1 ]]; then
    printf '[dry-run] (cd %s && uv sync --frozen --no-dev)\n' "$RELEASE"
  else
    (cd "$RELEASE" && uv sync --frozen --no-dev --quiet) || die "uv sync 失败，已清理发布槽"
  fi
elif [[ $DRY_RUN -eq 0 ]]; then
  rm -rf "$RELEASE/.venv"
fi

# ---------- 5. 写 release.env，落定发布槽 ----------
if [[ $DRY_RUN -eq 1 ]]; then
  printf '[dry-run] write %s/release.env (RESEARCH_HUB_BUILD_ID=%s)\n' "$RELEASE" "$NAME"
else
  # 静态目录写发布槽绝对路径（不经 live 软链），旧进程在切换后仍整套服务自己的版本
  cat > "$RELEASE/release.env.tmp" <<EOF
RESEARCH_HUB_BUILD_ID=$NAME
RESEARCH_HUB_RELEASE=$NAME
RESEARCH_HUB_STATIC_DIR=$RELEASE/static
EOF
  mv -f "$RELEASE/release.env.tmp" "$RELEASE/release.env"
fi
FINALIZED=1

# ---------- 6. 原子切换 live ----------
PREVIOUS="$(current_release)"
log "切换 live：${PREVIOUS:-<无>} -> $NAME"
switch_live "$RELEASE"

# ---------- 7. 重启 + 健康检查（失败自动回滚） ----------
if [[ $NO_RESTART -eq 0 ]]; then
  if ! restart_and_verify "$NAME"; then
    if [[ -n "$PREVIOUS" && -f "$RELEASES/$PREVIOUS/release.env" ]]; then
      log "自动回滚到 $PREVIOUS"
      switch_live "$RELEASES/$PREVIOUS"
      restart_and_verify "$PREVIOUS" || log "回滚后健康检查仍失败，请人工排查"
      mark_failed "$NAME"
      die "发布失败，已回滚到 $PREVIOUS（失败槽留档于 $RELEASE.failed）"
    fi
    die "发布失败且无可回滚的上一个版本，请人工排查（journalctl --user -u $SERVICE）"
  fi
  run touch "$RELEASE/.healthy"
else
  log "已跳过重启（--no-restart）"
fi

# ---------- 8. 只保留最近 KEEP 个发布槽 ----------
# 永不删除：live 指向的槽、正在运行的进程所在槽、live 之前的最近健康槽（回滚目标）；失败槽只留最新 1 个。
live_now="$(current_release)"
protected=("$live_now" "$(running_release)" "$(previous_good_release "$live_now")")
is_protected() {
  local x
  for x in "${protected[@]}"; do [[ -n "$x" && "$x" == "$1" ]] && return 0; done
  return 1
}
mapfile -t all_releases < <(list_releases)
excess=$(( ${#all_releases[@]} - KEEP ))
for rel in "${all_releases[@]}"; do
  (( excess > 0 )) || break
  if ! is_protected "$rel"; then
    log "清理旧发布槽：$rel"
    run rm -rf "${RELEASES:?}/$rel"
    excess=$((excess - 1))
  fi
done
if [[ -d "$RELEASES" ]]; then
  mapfile -t failed < <(find "$RELEASES" -mindepth 1 -maxdepth 1 -type d -name '*.failed' -printf '%f\n' | sort)
  for ((i = 0; i + 1 < ${#failed[@]}; i++)); do
    run rm -rf "${RELEASES:?}/${failed[$i]}"
  done
fi

log "发布完成：live -> $NAME"
