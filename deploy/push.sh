#!/usr/bin/env bash
# push.sh —— 一键发布「启程 · 学业规划助手」到云端服务器
#
# 用途：把本地仓库的「当前提交」同步到服务器 /opt/qicheng/qicheng-consult，
#       依次做：本地语法检查 → 上传代码文件 → 判断是否重启 → 健康核对 → 记发布记录。
#
# 用法：
#   bash deploy/push.sh            # 正式发布
#   bash deploy/push.sh --dry      # 只做检查、打印清单，不上传、不重启、不写记录
#
# 约定：
#   - 只发布已提交的代码：工作区有未提交改动就中止，保证「发布内容 = 某个 commit」。
#   - 只同步代码文件；运行时文件（config.json、data/accounts、tokens.json、logs、
#     .venv）本就被 .gitignore 排除，永远不会被覆盖。
#   - 服务器目录不是 git 仓库，发布就是拷贝文件；脚本不删除服务器上的多余文件。
#   - 只有改动涉及服务端代码/数据（.py、data/*.json、plugins/）才重启服务；
#     只改前端（app.js / index.html / admin.html）不重启。
set -euo pipefail

# ---- 配置：按机器实际情况改这几行 ----
REPO="$(cd "$(dirname "$0")/.." && pwd)"
HOST="ubuntu@152.136.116.58"
SSH_KEY="$HOME/.ssh/qc_deploy"
DEPLOY_DIR="/opt/qicheng/qicheng-consult"
APP_PORT=8779
STATE_FILE="$REPO/deploy/.last_deployed"
LOG_FILE="$REPO/docs/发布记录.md"
SSH_OPTS=(-o BatchMode=yes -o StrictHostKeyChecking=accept-new -i "$SSH_KEY")

# 发布清单：只发代码；文档/实验/测试脚本/草稿/Windows 端脚本/归档一律不发。
# grep -E 里反斜杠是字面量（不是转义引导），点号直接写 .
# assets/ 是品牌 logo 图片（2026-12-09 换标）：静态白名单里有登记，漏发就是裂图。
release_files() {
  git ls-files \
    | grep -E '^(server\.py|watchdog\.py|qclog\.py|make_example\.py|share_info\.py|config\.example\.json|requirements\.txt)$|^(core|layers|plugins|tools|data|deploy/systemd|assets)/|^(app\.js|index\.html|admin\.html)$|^deploy/(log_retention|hc_probe)\.py$|^qc_answer_audit\.py$|^qc_tunnel_check\.py$|^qc_ops_check\.py$|^qc_grade_check\.py$|^qc_llm_conf\.py$|^qc_empty_retry\.py$' \
    | grep -vE '^data/(accounts|tokens)'
}

# 改动里是否含服务端代码/数据（决定要不要重启）
needs_restart() {
  grep -qE '\.py$|^data/.*\.json$|^plugins/|^config\.example\.json$'
}

DRY=0
if [ "${1:-}" = "--dry" ]; then DRY=1; fi
say() { printf '%s\n' "$*"; }
die() { printf '错误：%s\n' "$*" >&2; exit 1; }

cd "$REPO"

# ---- 1/5 本地状态 ----
say "== 1/5 本地状态检查"
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || die "不是 git 仓库：$REPO"
if ! git diff --quiet || ! git diff --cached --quiet; then
  say "工作区有未提交改动，先提交再发布（发布记录只记 commit 号）："
  git status --short
  die "存在未提交改动"
fi
say "工作区干净，HEAD = $(git rev-parse --short HEAD)"

# ---- 2/5 语法检查 ----
PY=""
[ -x "$REPO/.venv/Scripts/python.exe" ] && PY="$REPO/.venv/Scripts/python.exe"
if [ -z "$PY" ]; then command -v python3 >/dev/null 2>&1 && PY=python3; fi
if [ -z "$PY" ]; then command -v python >/dev/null 2>&1 && PY=python; fi
[ -n "$PY" ] || die "找不到 Python，无法做语法检查"
mapfile -t PYS < <(git ls-files '*.py')
say "== 2/5 语法检查（$PY，${#PYS[@]} 个 .py 文件）"
if [ ${#PYS[@]} -gt 0 ]; then "$PY" -m py_compile "${PYS[@]}" || die "Python 语法检查未通过"; fi
if command -v node >/dev/null 2>&1; then
  node --check app.js || die "app.js 语法检查未通过"
  say "app.js 语法 OK"
else
  say "警告：未找到 node，跳过 app.js 语法检查"
fi

# ---- 3/5 上传 ----
mapfile -t FILES < <(release_files)
N=${#FILES[@]}
[ "$N" -gt 0 ] || die "发布清单为空，检查 release_files 规则"
say "== 3/5 上传 $N 个文件 → $DEPLOY_DIR"
if [ "$DRY" = 1 ]; then
  say "（dry-run：${FILES[*]}）"
else
  # 用显式文件名打包，不走 "tar -T 文件列表"：Windows 自带的 tar.exe 收 --null/-T 会报
  # 「Couldn't visit directory」并且什么都不传（2026-11-30 实测）。
  if [ "${DEV_NULL:-0}" = 1 ]; then
    tar -c "${FILES[@]}" > /dev/null
  else
    tar -c "${FILES[@]}" | ssh "${SSH_OPTS[@]}" "$HOST" "cd '$DEPLOY_DIR' && tar -x"
  fi
  say "上传完成"
fi

# ---- 4/5 是否重启 ----
LAST=""
CHANGED=()
RESTART=0
REASON=""
if [ -f "$STATE_FILE" ]; then LAST="$(cat "$STATE_FILE")"; fi
if [ -z "$LAST" ]; then
  # 首次发布（或状态文件丢失）没有基线可比：把整棵树算作改动，台账里就不是「— 个文件」
  mapfile -t CHANGED < <(release_files)
  RESTART=1; REASON="首次发布"
elif ! git merge-base --is-ancestor "$LAST" HEAD 2>/dev/null; then
  RESTART=1; REASON="状态文件指向的提交不在当前历史中（分支重写等）"
else
  mapfile -t CHANGED < <(git diff --name-only "$LAST..HEAD")
  # 直接展开 "${CHANGED[@]}"：bash 4.4+ 空数组展开为空串，但 set -u 在旧 bash 上会报未绑定，
  # 用 ${CHANGED[@]+"${CHANGED[@]}"} 这种写法两者都安全。
  if { [ ${#CHANGED[@]} -gt 0 ] && printf '%s\n' "${CHANGED[@]}"; } | needs_restart; then
    RESTART=1; REASON="改动含服务端代码/数据"
  else
    REASON="只改了前端，无需重启"
  fi
fi
say "== 4/5 重启判断：$([ $RESTART = 1 ] && echo 需要重启 || echo 不需要重启)（$REASON）"
if [ "$RESTART" = 1 ] && [ "$DRY" = 0 ]; then
  ssh "${SSH_OPTS[@]}" "$HOST" "sudo systemctl restart qicheng-app && sleep 4 && systemctl is-active qicheng-app" \
    || die "重启后服务未处于 active，请查看 sudo journalctl -u qicheng-app -n 30"
fi

# ---- 5/5 健康核对 ----
say "== 5/5 健康核对"
if [ "$DRY" = 1 ]; then say "（dry-run，跳过核对）"; exit 0; fi
OK=1
ssh "${SSH_OPTS[@]}" "$HOST" "curl -s -m 8 http://127.0.0.1:$APP_PORT/api/health" | grep -q '"ok": true' \
  || { say "健康检查未通过：/api/health 未返回 ok"; OK=0; }
ssh "${SSH_OPTS[@]}" "$HOST" "curl -s -m 8 -o /dev/null -w '%{http_code}' http://127.0.0.1:$APP_PORT/app.js" | grep -q 200 \
  || { say "健康检查未通过：/app.js 不是 200"; OK=0; }
if [ "$OK" = 1 ]; then
  SHA="$(git rev-parse --short HEAD)"
  SUBJ="$(git log -1 --format=%s)"
  NOW="$(date '+%Y-%m-%d %H:%M')"
  CNT=${#CHANGED[@]}
  printf '%s' "$SHA" > "$STATE_FILE"
  # 台账第二列写「重启（原因）」还是「不重启」，让事后回看能立刻分辨要不要动服务器
  if [ "$RESTART" = 1 ]; then REL="重启（$REASON）"; else REL="不重启"; fi
  # 去重：同一个 commit 重复发布（复查、补发）不再追加第二行，避免台账出现重影
  if [ -f "$LOG_FILE" ] && grep -qE "^\| [^|]+ \| ${SHA} \|" "$LOG_FILE"; then
    say "发布完成：$SHA（$SUBJ）；该提交已在发布记录中，本次跳过写入。"
  else
    printf '| %s | %s | %s | %s 个文件 | %s | ✅ 健康检查通过 |\n' \
      "$NOW" "$SHA" "$SUBJ" "$CNT" "$REL" >> "$LOG_FILE"
    say "发布完成：$SHA（$SUBJ）；发布记录已追加一行。"
  fi
else
  say "健康检查未通过，未写发布记录、未更新状态文件——请先排查。"
  exit 1
fi
