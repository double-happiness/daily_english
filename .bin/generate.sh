#!/bin/bash
# 每日生成研发英语学习文件，提交并推送到远端。
# 由 launchd 在每天 07:00、用户登录时触发，并且每 5 分钟触发一次检查（电脑真正醒来后几分钟内就能补做）：
#   - 当天已全部完成（文件已推到远端，微信已发或不需要发）：直接退出，不联网、不写日志
#   - 当天文件还没生成：调用 claude -p 生成 → 校验 → 提交 → 推送；每天最多尝试 MAX_ATTEMPTS（默认 6）次，
#     失败后至少隔 RETRY_INTERVAL_SECONDS（默认 30 分钟）再试；超时（多半是生成途中睡着了）不受这个限制，醒着时马上重试
#   - 当天文件已存在：只补做没完成的提交和推送（比如上次推送时断网），所以重复触发没有影响
#   - 电脑处于"半醒"（DarkWake，合盖睡眠期间系统短暂醒来做后台维护）：什么都不做，等真正开机再说
# 同一条桌面通知每天只弹一次，重试时遇到同样的问题不会反复打扰。
# 只提交当天新生成的文件，不碰工作区里其他未提交的改动；不 force push。
# 推送成功后把当天文件发到微信（Server酱），每天只发一次；sendkey 放在 ~/.config/daily_english/serverchan_key，没配就跳过。
# 生成文件后用 make_audio.py 生成跟读、背诵两段音频（audio/ 下），和当天文件一起提交，微信里能点开链接直接听：
#   - 音频失败不挡文字：文件照常提交推送，音频隔 AUDIO_RETRY_INTERVAL_SECONDS（默认 10 分钟）重试，最多 MAX_AUDIO_ATTEMPTS（默认 6）次，
#     成功后单独提交补上；微信等音频补上（或重试用完）再发，这样每天只收一条、带音频链接
#   - 没装音频依赖（AUDIO_PYTHON 不存在）时跳过音频，只发文字
# claude -p 超过 GENERATE_TIMEOUT_SECONDS（默认 20 分钟）没结束就终止：生成途中系统睡眠会让 API 连接挂死，进程永远等不到响应。
# 测试时可以用环境变量覆盖：LEARN_DIR=<目录> TARGET_DATE=<YYYY-MM-DD> NO_NOTIFY=1（同时关闭微信推送）
#   CLAUDE_BIN=<假的 claude 脚本> GENERATE_TIMEOUT_SECONDS=<秒> MAX_ATTEMPTS=<次数>
#   PMSET_BIN=<假的 pmset 脚本>（模拟半醒 / 完全唤醒） RETRY_INTERVAL_SECONDS=<秒>
#   NO_AUDIO=1（不生成音频） AUDIO_PYTHON=<python> AUDIO_TIMEOUT_SECONDS=<秒> MAX_AUDIO_ATTEMPTS=<次数> AUDIO_RETRY_INTERVAL_SECONDS=<秒>
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LEARN_DIR="${LEARN_DIR:-$HOME/研发英语}"
TARGET_DATE="${TARGET_DATE:-$(date +%F)}"
PROMPT_FILE="${PROMPT_FILE:-$SCRIPT_DIR/prompt.md}"
AUDIO_SCRIPT="$SCRIPT_DIR/make_audio.py"
# 音频依赖（edge-tts）装在仓库外的 venv 里，见 CLAUDE.md「音频依赖」
AUDIO_PYTHON="${AUDIO_PYTHON:-$HOME/.local/share/daily_english/venv/bin/python}"
AUDIO_TIMEOUT_SECONDS="${AUDIO_TIMEOUT_SECONDS:-900}"
MAX_AUDIO_ATTEMPTS="${MAX_AUDIO_ATTEMPTS:-6}"
AUDIO_RETRY_INTERVAL_SECONDS="${AUDIO_RETRY_INTERVAL_SECONDS:-600}"
CLAUDE_BIN="${CLAUDE_BIN:-$HOME/.local/bin/claude}"
GENERATE_TIMEOUT_SECONDS="${GENERATE_TIMEOUT_SECONDS:-1200}"
MAX_ATTEMPTS="${MAX_ATTEMPTS:-6}"
PMSET_BIN="${PMSET_BIN:-/usr/bin/pmset}"
RETRY_INTERVAL_SECONDS="${RETRY_INTERVAL_SECONDS:-1800}"
BRANCH="main"
REMOTE="origin"
LOG_DIR="$LEARN_DIR/.logs"
LOG_FILE="$LOG_DIR/$TARGET_DATE.log"
LOCK_DIR="$LOG_DIR/.lock"
SENDKEY_FILE="${SENDKEY_FILE:-$HOME/.config/daily_english/serverchan_key}"
WECHAT_MARK="$LOG_DIR/$TARGET_DATE.wechat-sent"
NOTIFIED_FILE="$LOG_DIR/$TARGET_DATE.notified"
LAST_ATTEMPT_FILE="$LOG_DIR/$TARGET_DATE.last-attempt" # 上次开始生成的时间（epoch 秒）
AUDIO_LAST_ATTEMPT_FILE="$LOG_DIR/$TARGET_DATE.audio-last-attempt" # 上次开始生成音频的时间（epoch 秒）
AUDIO_SECTION_HEADING="## 今日音频"

mkdir -p "$LOG_DIR"

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*" >>"$LOG_FILE"; }
# 同一条通知每天只弹一次：弹过的内容记在 NOTIFIED_FILE 里
notify() {
  [[ "${NO_NOTIFY:-0}" == "1" ]] && return 0
  if [[ -f "$NOTIFIED_FILE" ]] && grep -qxF -- "$1" "$NOTIFIED_FILE"; then
    return 0
  fi
  printf '%s\n' "$1" >>"$NOTIFIED_FILE"
  osascript -e "display notification \"$1\" with title \"研发英语\"" >/dev/null 2>&1 || true
}
fail() { log "error: $1"; notify "$1，日志见 .logs/$TARGET_DATE.log"; exit 1; }

todays_file() { compgen -G "$LEARN_DIR/${TARGET_DATE}_Day*.md" | head -n 1 || true; }

sentence_count() { grep -cE '^### [0-9]+\. ' "$1" || true; }

daily_file_count() { { compgen -G "$LEARN_DIR/20*_Day*.md" || true; } | wc -l | tr -d ' '; }

# 12 周计划（见 00_课程表.md）：Day 1–84，每 7 天的最后一天是周复习日，Day 85 起是复习轮
PLAN_DAYS=84
WEEK_LENGTH=7

# 第 N 天的类型：新句日 / 周复习日 / 复习轮。提示词里直接用这个结果，不让模型自己算
day_type_of() {
  local day="$1"
  if ((day > PLAN_DAYS)); then
    echo "复习轮"
  elif ((day % WEEK_LENGTH == 0)); then
    echo "周复习日"
  else
    echo "新句日"
  fi
}

# 当天应有的 `### N.` 句数：新句日 10 句（Day 1–6 是旧版 20 句），复习日没有新句
expected_sentences() {
  local day="$1"
  if [[ "$(day_type_of "$day")" != "新句日" ]]; then
    echo 0
  elif ((day <= 6)); then
    echo 20
  else
    echo 10
  fi
}

# 复习轮当天复习哪两天：Day 1–84 里的新句日共 72 天，按顺序每天取两天，取完再从头来
cycle_days_of() {
  local day="$1" per_week content_days round first second
  per_week=$((WEEK_LENGTH - 1))
  content_days=$((PLAN_DAYS - PLAN_DAYS / WEEK_LENGTH))
  round=$((day - PLAN_DAYS - 1))
  first=$(((2 * round) % content_days))
  second=$(((2 * round + 1) % content_days))
  # 第 i 个新句日（从 0 数）是 Day i + i/6 + 1，跳过每周的复习日
  echo "Day $((first + first / per_week + 1)) 和 Day $((second + second / per_week + 1))"
}

# 带超时运行命令，超时返回 124。看门狗每 5 秒对一次墙上时间（date），不依赖 sleep 计时：
# 系统睡眠期间 sleep 的计时可能暂停，按墙上时间算，唤醒后几秒内就能发现已经超时。
# 超时先发 TERM，10 秒后还没退出再发 KILL。
run_with_timeout() {
  local timeout_seconds="$1" deadline command_pid watchdog_pid status=0
  shift
  deadline=$(($(date +%s) + timeout_seconds))

  "$@" &
  command_pid=$!

  (
    while (($(date +%s) < deadline)); do sleep 5; done
    kill -TERM "$command_pid" 2>/dev/null || exit 0
    sleep 10
    kill -KILL "$command_pid" 2>/dev/null || true
  ) &
  watchdog_pid=$!

  wait "$command_pid" || status=$?
  kill "$watchdog_pid" 2>/dev/null || true
  wait "$watchdog_pid" 2>/dev/null || true

  if (($(date +%s) >= deadline)); then
    return 124
  fi
  return "$status"
}

# 当天的两段音频（相对 LEARN_DIR），命名规则和 make_audio.py 一致：audio/<日期>_DayNN_shadow.mp3、_recall.mp3
audio_files_of() {
  local prefix
  prefix="$(sed -E 's/^([0-9-]+_Day[0-9]+)_.*$/\1/' <<<"$(basename "$1")")"
  printf 'audio/%s_shadow.mp3\naudio/%s_recall.mp3\n' "$prefix" "$prefix"
}

# 本地音频已就绪：两段音频都在，当天文件里也写好了"今日音频"小节
audio_ready() {
  local path
  grep -qxF "$AUDIO_SECTION_HEADING" "$1" || return 1
  for path in $(audio_files_of "$1"); do
    [[ -s "$path" ]] || return 1
  done
}

# 两段音频都已在远端分支里（按上次 fetch / push 记下的远端引用判断，不联网）
audio_in_remote() {
  local path
  for path in $(audio_files_of "$1"); do
    git cat-file -e "$REMOTE/$BRANCH:$path" 2>/dev/null || return 1
  done
}

audio_attempts() {
  if [[ -f "$LOG_FILE" ]]; then
    grep -c '] start audio for ' "$LOG_FILE" || true
  else
    echo 0
  fi
}

# 今天的音频已经了结：关了音频、没装依赖、已推到远端，或重试次数用完。
# 了结之后才发微信、才算当天完成。不写日志，每 5 分钟的检查靠它快速判断
audio_settled() {
  [[ "${NO_AUDIO:-0}" == "1" ]] && return 0
  [[ -x "$AUDIO_PYTHON" ]] || return 0
  audio_in_remote "$1" && return 0
  (($(audio_attempts) >= MAX_AUDIO_ATTEMPTS))
}

# 生成当天音频并写入"今日音频"小节。
# 返回 0：音频已就绪，或今天不再做音频（关闭 / 没装依赖 / 重试用完）；返回 1：这次没做成，稍后重试
ensure_audio() {
  local file="$1" name attempts last_attempt status=0
  name="$(basename "$file")"

  [[ "${NO_AUDIO:-0}" == "1" ]] && return 0
  audio_ready "$file" && return 0
  if [[ ! -x "$AUDIO_PYTHON" ]]; then
    log "warn: audio python not found ($AUDIO_PYTHON), skip audio"
    notify "没装音频依赖，今天只推送文字；安装方法见仓库 CLAUDE.md「音频依赖」"
    return 0
  fi

  attempts="$(audio_attempts)"
  if ((attempts >= MAX_AUDIO_ATTEMPTS)); then
    return 0
  fi
  # 失败后隔 AUDIO_RETRY_INTERVAL_SECONDS 再试，避免语音服务限流时每 5 分钟就请求一次
  if [[ -f "$AUDIO_LAST_ATTEMPT_FILE" ]]; then
    last_attempt="$(<"$AUDIO_LAST_ATTEMPT_FILE")"
    if [[ "$last_attempt" =~ ^[0-9]+$ ]] && (($(date +%s) - last_attempt < AUDIO_RETRY_INTERVAL_SECONDS)); then
      return 1
    fi
  fi

  log "start audio for $name"
  date +%s >"$AUDIO_LAST_ATTEMPT_FILE"
  run_with_timeout "$AUDIO_TIMEOUT_SECONDS" "$AUDIO_PYTHON" "$AUDIO_SCRIPT" "$LEARN_DIR/$name" \
    >>"$LOG_FILE" 2>&1 || status=$?
  if [[ "$status" == "0" ]] && audio_ready "$file"; then
    log "audio generated: $(audio_files_of "$file" | tr '\n' ' ')"
    return 0
  fi

  if [[ "$status" == "124" ]]; then
    # 超时多半是途中系统睡眠：删掉上次尝试时间，醒着时下一次检查马上重试
    rm -f "$AUDIO_LAST_ATTEMPT_FILE"
  fi
  attempts=$((attempts + 1))
  if ((attempts >= MAX_AUDIO_ATTEMPTS)); then
    # 不再自动重试了：清掉上次尝试时间，手动调大 MAX_AUDIO_ATTEMPTS 重跑时不用再等间隔
    rm -f "$AUDIO_LAST_ATTEMPT_FILE"
    log "error: 音频生成失败（退出码 ${status}），已尝试 ${attempts} 次，今天不再自动重试"
    notify "音频生成失败 ${attempts} 次，今天只推送文字；手动重试：MAX_AUDIO_ATTEMPTS=99 bash .bin/generate.sh"
  else
    log "error: 音频生成失败（退出码 ${status}），稍后自动重试"
    notify "音频生成失败，文字照常推送，音频稍后自动重试"
  fi
  return 1
}

# 当天文件如果还没进版本库，校验通过后单独提交（只 add 这个文件和当天的音频）；
# 文件已经提交过、音频是后来补上的，就把音频和更新了"今日音频"小节的文件再单独提交一次
commit_todays_file() {
  local file="$1" name day topic level count expected day_type total summary check_line path audio_line=""
  local audio_paths=()
  name="$(basename "$file")"
  # 文件名形如 2026-11-24_Day02_站会入门.md
  day="$(sed -E 's/^[0-9-]+_Day([0-9]+)_.*$/\1/' <<<"$name")"
  topic="$(sed -E 's/^[0-9-]+_Day[0-9]+_(.*)\.md$/\1/' <<<"$name")"
  if audio_ready "$file"; then
    for path in $(audio_files_of "$file"); do
      audio_paths+=("$path")
    done
  fi

  if git ls-files --error-unmatch -- "$name" >/dev/null 2>&1; then
    if ((${#audio_paths[@]} > 0)) && [[ -n "$(git status --porcelain -- "$name" "${audio_paths[@]}")" ]]; then
      git add -- "$name" "${audio_paths[@]}"
      git commit -q -F - <<EOF
docs(day$day): 补 Day $day 跟读和背诵音频

- 音频：${audio_paths[*]}
- $name 顶部加"今日音频"小节，句子本身未改
- 由 .bin/generate.sh 在音频重试成功后自动提交

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
EOF
      log "committed: $(git log -1 --format='%h %s')"
    fi
    return 0
  fi

  # 天数要接得上：当天文件是目录里最新的一份，DayNN 应该等于每日文件总数（复习引用和课程进度都靠它）
  total="$(daily_file_count)"
  if ((10#$day != total)); then
    fail "$name 的天数是 Day ${day}，按已有文件应该是 Day ${total}，未提交，请检查后手动处理"
  fi

  count="$(sentence_count "$file")"
  expected="$(expected_sentences $((10#$day)))"
  day_type="$(day_type_of $((10#$day)))"
  if [[ "$count" != "$expected" ]]; then
    fail "$name 是${day_type}，应有 $expected 句，实际 $count 句，未提交，请检查后手动提交"
  fi

  level="$(grep -m1 -oE 'L[0-9]+ [^*（]+' "$file" || echo '未标注')"
  if ((${#audio_paths[@]} > 0)); then
    audio_line="- 音频：${audio_paths[*]}"
  else
    audio_line="- 音频：这次没生成，稍后自动重试并单独提交"
  fi
  if ((expected > 0)); then
    summary="$topic $expected 句"
    check_line="已校验恰好 $expected 句"
  else
    summary="$topic"
    check_line="${day_type}，已校验没有新句"
  fi

  git add -- "$name" ${audio_paths[@]+"${audio_paths[@]}"}
  git commit -q -F - <<EOF
docs(day$day): 新增 Day $day $summary

- $(head -n 1 "$file" | sed -E 's/^# //')
- 难度：$level
$audio_line
- 由 .bin/generate.sh 每日自动生成，$check_line

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
EOF
  log "committed: $(git log -1 --format='%h %s')"
}

# 本地有远端没有的提交就推送；远端有新提交时先 rebase 再推，有冲突就停下，不 force push
push_if_ahead() {
  if ! git fetch -q "$REMOTE" "$BRANCH" >>"$LOG_FILE" 2>&1; then
    log "warn: fetch failed, will retry next run"
    return 1
  fi

  local ahead
  ahead="$(git rev-list --count "$REMOTE/$BRANCH..HEAD")"
  if [[ "$ahead" == "0" ]]; then
    return 0
  fi

  if ! git merge-base --is-ancestor "$REMOTE/$BRANCH" HEAD; then
    log "remote has new commits, rebasing onto $REMOTE/$BRANCH"
    if ! git rebase -q --autostash "$REMOTE/$BRANCH" >>"$LOG_FILE" 2>&1; then
      git rebase --abort >>"$LOG_FILE" 2>&1 || true
      fail "已生成并提交，但和远端有冲突，未推送，需要手动处理"
    fi
  fi

  if ! git push -q "$REMOTE" "$BRANCH" >>"$LOG_FILE" 2>&1; then
    log "warn: push failed, will retry next run"
    return 1
  fi
  log "pushed $ahead commit(s) to $REMOTE/$BRANCH"
}

# 读 Server酱 sendkey：环境变量优先，其次 SENDKEY_FILE；都没配时输出空串
read_sendkey() {
  local key="${SERVERCHAN_KEY:-}"
  if [[ -z "$key" && -f "$SENDKEY_FILE" ]]; then
    key="$(tr -d '[:space:]' <"$SENDKEY_FILE")"
  fi
  printf '%s' "$key"
}

# 把当天文件发到微信（Server酱）。发成功后写标记文件，重复触发不会重复发；
# 发送失败只记日志、不写标记，下次触发时重试，不影响提交推送的结果
send_wechat() {
  local file="$1" name day topic key resp
  [[ "${NO_NOTIFY:-0}" == "1" ]] && return 0
  [[ -f "$WECHAT_MARK" ]] && return 0

  key="$(read_sendkey)"
  if [[ -z "$key" ]]; then
    log "warn: no Server酱 sendkey, skip wechat push"
    return 0
  fi

  name="$(basename "$file")"
  day="$(sed -E 's/^[0-9-]+_Day([0-9]+)_.*$/\1/' <<<"$name")"
  topic="$(sed -E 's/^[0-9-]+_Day[0-9]+_(.*)\.md$/\1/' <<<"$name")"

  if ! resp="$(curl -sS -m 20 "https://sctapi.ftqq.com/$key.send" \
    --data-urlencode "title=研发英语 Day$day $topic" \
    --data-urlencode "desp@$file" 2>&1)"; then
    log "warn: wechat push failed, will retry next run: $resp"
    return 1
  fi
  if ! grep -qE '"code":[[:space:]]*0[,}]' <<<"$resp"; then
    log "warn: wechat push rejected, will retry next run: $resp"
    return 1
  fi
  touch "$WECHAT_MARK"
  log "wechat pushed: $name"
}

# 提交并推送；当前不在 main 分支或不是 git 仓库时跳过，避免推错分支。
# 返回 0：已推送；1：推送失败；2：跳过（没提交也没推送，调用方不能报「已推送」）
sync_to_remote() {
  local file="$1" name current_branch
  name="$(basename "$file")"

  if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    log "warn: $LEARN_DIR is not a git repo, skip commit and push"
    return 2
  fi
  current_branch="$(git symbolic-ref --short HEAD 2>/dev/null || echo detached)"
  if [[ "$current_branch" != "$BRANCH" ]]; then
    log "warn: current branch is $current_branch, not $BRANCH, skip commit and push"
    notify "$name 已生成，但当前分支是 ${current_branch}，未提交推送"
    return 2
  fi

  ensure_audio "$file" || true
  commit_todays_file "$file"
  if push_if_ahead; then
    # 等音频了结（已推送或今天不再做）再发微信：每天只发一条，并且带上音频链接
    if audio_settled "$file"; then
      send_wechat "$file" || true
    fi
    return 0
  fi
  notify "$name 已生成并提交，推送失败（可能是网络问题），稍后自动重试"
  return 1
}

# 当天已全部完成：文件已在远端分支里（按上次 fetch / push 记下的远端引用判断，不联网），
# 音频已了结，微信也已发过或不需要发。每 5 分钟的检查靠它直接退出。
already_done() {
  local name
  name="$(basename "$1")"
  git rev-parse --is-inside-work-tree >/dev/null 2>&1 || return 1
  git cat-file -e "$REMOTE/$BRANCH:$name" 2>/dev/null || return 1
  audio_settled "$1" || return 1
  [[ "${NO_NOTIFY:-0}" == "1" || -f "$WECHAT_MARK" || -z "$(read_sendkey)" ]]
}

# 电脑是否完全唤醒。合盖睡眠期间系统会每隔十几分钟"半醒"（DarkWake）几秒做后台维护，
# launchd 会趁这时补触发错过的任务；这时启动生成，几秒后系统又睡回去，claude -p 必然卡到超时。
# 半醒时 pmset 报告的系统能力里没有 Graphics，完全唤醒时有（屏幕熄灭但系统醒着也算完全唤醒）。
# pmset 调用失败或输出看不懂时按"完全唤醒"处理，不挡住生成。
system_fully_awake() {
  local state
  if ! state="$("$PMSET_BIN" -g systemstate 2>&1)"; then
    log "warn: pmset -g systemstate failed, assume fully awake: $state"
    return 0
  fi
  if ! grep -q 'Current System Capabilities are:' <<<"$state"; then
    log "warn: unexpected pmset output, assume fully awake: $state"
    return 0
  fi
  grep -qE 'Current System Capabilities are:.*Graphics' <<<"$state"
}

# 防并发：登录触发、定时触发和每 5 分钟的检查可能撞在一起。
# 锁目录里记下持锁进程号，只有那个进程已经不在了（上次异常退出留下的锁）才清掉；
# 不能只看锁的年龄，否则持锁进程还在跑时锁会被清掉，两次生成同时进行。
# 旧版本留下的锁没有进程号，超过 30 分钟视为过期。
lock_is_stale() {
  local pid
  if [[ -f "$LOCK_DIR/pid" ]]; then
    pid="$(<"$LOCK_DIR/pid")"
    # 核对命令行，防止进程号被别的进程复用
    ! ps -p "$pid" -o command= 2>/dev/null | grep -q 'generate\.sh'
  else
    [[ -n "$(find "$LOCK_DIR" -maxdepth 0 -mmin +30)" ]]
  fi
}
if [[ -d "$LOCK_DIR" ]] && lock_is_stale; then
  log "removing stale lock"
  rm -f "$LOCK_DIR/pid"
  rmdir "$LOCK_DIR" 2>/dev/null || true
fi
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  exit 0
fi
trap 'rm -f "$LOCK_DIR/pid"; rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT
echo "$$" >"$LOCK_DIR/pid"

cd "$LEARN_DIR"

# 当天已全部完成就直接退出（不联网、不写日志）
existing="$(todays_file)"
if [[ -n "$existing" ]]; then
  already_done "$existing" && exit 0
fi

# 半醒时不生成也不推送，不算一次尝试：等电脑完全唤醒后的下一次触发再做
if ! system_fully_awake; then
  log "skip: system is in dark wake, wait until fully awake"
  exit 0
fi

# 当天文件已存在：只补做提交、推送和发微信
if [[ -n "$existing" ]]; then
  sync_to_remote "$existing" || true
  exit 0
fi

[[ -x "$CLAUDE_BIN" ]] || fail "生成失败：找不到 $CLAUDE_BIN"
[[ -f "$PROMPT_FILE" ]] || fail "生成失败：找不到 $PROMPT_FILE"

prompt="$(<"$PROMPT_FILE")"
prompt="${prompt//\{\{DATE\}\}/$TARGET_DATE}"
prompt="${prompt//\{\{DIR\}\}/$LEARN_DIR}"
# 今天是第几天、哪种日子由脚本算好传给模型（规则见 00_课程表.md），不让模型自己数
next_day=$(($(daily_file_count) + 1))
day_type="$(day_type_of "$next_day")"
cycle_days="无"
if [[ "$day_type" == "复习轮" ]]; then
  cycle_days="$(cycle_days_of "$next_day")"
fi
prompt="${prompt//\{\{DAY_TYPE\}\}/$day_type}"
prompt="${prompt//\{\{DAY\}\}/$next_day}"
prompt="${prompt//\{\{CYCLE_DAYS\}\}/$cycle_days}"

# 每天最多尝试 MAX_ATTEMPTS 次，避免一直失败时反复调用 claude
attempts=0
if [[ -f "$LOG_FILE" ]]; then
  attempts="$(grep -c '] start generating for ' "$LOG_FILE" || true)"
fi
if ((attempts >= MAX_ATTEMPTS)); then
  notify "今天已尝试生成 ${attempts} 次仍未成功，停止自动重试；查看日志后手动运行 MAX_ATTEMPTS=99 bash .bin/generate.sh"
  exit 0
fi

# 两次生成之间至少隔 RETRY_INTERVAL_SECONDS：每 5 分钟检查一次，但失败后不要每 5 分钟就调一次 claude。
# 上次超时时会删掉这个记录（见下面），电脑真正醒来后的下一次检查就重试，不用再等。
if [[ -f "$LAST_ATTEMPT_FILE" ]]; then
  last_attempt="$(<"$LAST_ATTEMPT_FILE")"
  if [[ "$last_attempt" =~ ^[0-9]+$ ]] && (($(date +%s) - last_attempt < RETRY_INTERVAL_SECONDS)); then
    exit 0
  fi
fi

log "start generating for $TARGET_DATE in $LEARN_DIR (Day $next_day, $day_type)"
date +%s >"$LAST_ATTEMPT_FILE"

# 只放行读、搜、新建文件；不加载 MCP 服务，禁用 shell / 编辑 / 联网
claude_status=0
run_with_timeout "$GENERATE_TIMEOUT_SECONDS" "$CLAUDE_BIN" -p "$prompt" \
  --strict-mcp-config \
  --permission-mode acceptEdits \
  --allowedTools "Read" "Glob" "Grep" "Write" \
  --disallowedTools "Bash" "Edit" "NotebookEdit" "WebFetch" "WebSearch" "Agent" \
  --no-session-persistence \
  >>"$LOG_FILE" 2>&1 || claude_status=$?
if [[ "$claude_status" == "124" ]]; then
  # 超时多半是生成途中系统睡着了，不是 claude 本身出错：删掉上次尝试的时间，电脑醒着时下一次检查马上重试
  rm -f "$LAST_ATTEMPT_FILE"
  # 变量后紧跟中文全角标点时必须加花括号：macOS 自带的 bash 3.2 会把全角字符当成变量名的一部分
  fail "生成超时：claude 超过 $(((GENERATE_TIMEOUT_SECONDS + 59) / 60)) 分钟未结束（多半是生成途中系统睡眠），已终止，电脑醒着时几分钟内自动重试"
elif [[ "$claude_status" != "0" ]]; then
  fail "生成失败：claude 异常退出（退出码 ${claude_status}）"
fi

generated="$(todays_file)"
[[ -n "$generated" ]] || fail "生成失败：没有产出文件"
log "generated: $(basename "$generated") ($(sentence_count "$generated") sentences)"

if sync_to_remote "$generated"; then
  notify "今日学习文件已生成并推送：$(basename "$generated")"
fi
