#!/bin/bash
# 本地开发栈启停脚本（PostgreSQL + Python 后端 + Vite 前端）
# 用法：./scripts/dev-stack.sh {start|stop|status|logs}
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PGBIN="${AI_PREPT_PGBIN:-$HOME/.local/share/ai-prept-pg/pg16/bin}"
PGDATA="$ROOT/.pgdata"
PGLOG="$ROOT/.pgdata-logs/server.log"
PGPORT=5433
API_PORT=8790
WEB_PORT=5174
RUN="$ROOT/.dev-run"

mkdir -p "$RUN" "$ROOT/.pgdata-logs"

pg_running() { "$PGBIN/pg_isready" -h 127.0.0.1 -p "$PGPORT" -q 2>/dev/null; }
port_up() { lsof -nP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1; }

start() {
  if ! pg_running; then
    echo "▸ 启动 PostgreSQL ($PGPORT)…"
    "$PGBIN/pg_ctl" -D "$PGDATA" \
      -o "-p $PGPORT -c listen_addresses=127.0.0.1" -l "$PGLOG" start >/dev/null || {
      echo "  ✗ PostgreSQL 启动失败，见 $PGLOG"; return 1; }
    for _ in $(seq 1 20); do pg_running && break; sleep 0.5; done
  fi
  pg_running && echo "  ✓ PostgreSQL  127.0.0.1:$PGPORT" || { echo "  ✗ PostgreSQL 未就绪"; return 1; }

  if ! port_up "$API_PORT"; then
    echo "▸ 启动后端 ($API_PORT)…"
    ( cd "$ROOT/backend" && nohup ./.venv/bin/ai-prept-backend serve >"$RUN/api.log" 2>&1 & echo $! >"$RUN/api.pid" )
    for _ in $(seq 1 40); do port_up "$API_PORT" && break; sleep 0.5; done
  fi
  port_up "$API_PORT" && echo "  ✓ 后端        http://127.0.0.1:$API_PORT" || { echo "  ✗ 后端未就绪，见 $RUN/api.log"; return 1; }

  if ! port_up "$WEB_PORT"; then
    echo "▸ 启动前端 ($WEB_PORT)…"
    ( cd "$ROOT" && nohup npm run dev >"$RUN/web.log" 2>&1 & echo $! >"$RUN/web.pid" )
    for _ in $(seq 1 60); do port_up "$WEB_PORT" && break; sleep 0.5; done
  fi
  port_up "$WEB_PORT" && echo "  ✓ 前端        http://127.0.0.1:$WEB_PORT" || { echo "  ✗ 前端未就绪，见 $RUN/web.log"; return 1; }

  echo
  echo "首页   http://127.0.0.1:$WEB_PORT/"
  echo "后台   http://127.0.0.1:$WEB_PORT/admin   (token 见 .env.local 的 ADMIN_TOKEN)"
}

stop() {
  for svc in web api; do
    pidf="$RUN/$svc.pid"
    [ -f "$pidf" ] || continue
    pid=$(cat "$pidf")
    if kill -0 "$pid" 2>/dev/null; then
      # npm 会派生子进程，整组结束
      pkill -P "$pid" 2>/dev/null
      kill "$pid" 2>/dev/null
      echo "  ✓ 停止 $svc (pid $pid)"
    fi
    rm -f "$pidf"
  done
  # 兜底：按端口清理本项目遗留进程
  for p in "$API_PORT" "$WEB_PORT"; do
    pids=$(lsof -nP -iTCP:"$p" -sTCP:LISTEN -t 2>/dev/null)
    [ -n "$pids" ] && kill $pids 2>/dev/null && echo "  ✓ 释放端口 $p"
  done
  if pg_running; then
    "$PGBIN/pg_ctl" -D "$PGDATA" stop -m fast >/dev/null && echo "  ✓ 停止 PostgreSQL"
  fi
}

status() {
  pg_running && echo "PostgreSQL  : 运行中 (127.0.0.1:$PGPORT)" || echo "PostgreSQL  : 已停止"
  port_up "$API_PORT" && echo "后端        : 运行中 (http://127.0.0.1:$API_PORT)" || echo "后端        : 已停止"
  port_up "$WEB_PORT" && echo "前端        : 运行中 (http://127.0.0.1:$WEB_PORT)" || echo "前端        : 已停止"
}

case "${1:-start}" in
  start)  start ;;
  stop)   stop ;;
  restart) stop; start ;;
  status) status ;;
  logs)   tail -n 40 "$RUN/api.log" "$RUN/web.log" "$PGLOG" 2>/dev/null ;;
  *) echo "用法: $0 {start|stop|restart|status|logs}"; exit 1 ;;
esac
