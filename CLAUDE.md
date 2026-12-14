# CLAUDE.md

研发英语每日学习：学习者工作已定，约 2027 年 3 月中旬去阿联酋做服务端开发，英语 A1–A2。按 12 周计划（`00_课程表.md`）每天一个 markdown 学习文件，新句日 10 句，每 7 天一个周复习日，并附一整段 AI 音频（先跟读、后背诵），文件顶部有播放按钮。仓库是**公开的**。

## 技术栈

- 内容：Markdown（中文讲解 + 英文例句）
- 自动化：Bash 脚本 + macOS launchd + `claude -p` 生成 + Server酱 推送微信
- 音频：Python 3 + edge-tts（微软神经网络语音）+ ffmpeg 拼接，见下文「音频依赖」
- 远端：`git@github.com:double-happiness/daily_english.git`，分支 `main`

## 目录

| 路径 | 作用 |
|---|---|
| `00_课程表.md` | 12 周计划：阶段、L1 / L2 难度表、三种日类型、按周主题、音频说明 |
| `YYYY-MM-DD_DayNN_主题.md` | 每日文件。新句日恰好 10 句 `### N. 英文句子`（Day 1–6 是旧版 20 句）；周复习日、复习轮没有 `### N.` 行 |
| `audio/YYYY-MM-DD_DayNN.mp3` | 当天的整段音频（先跟读、后背诵），和每日文件一起提交；每日文件顶部的"今日音频"小节有播放按钮和"从背诵开始"链接（`#t=` 秒数） |
| `assets/play-button.svg` | "今日音频"里的播放按钮图片（用 GitHub raw 地址引用，微信里也能显示） |
| `.bin/generate.sh` | 每日生成 → 校验天数和句数 → 生成音频 → 只提交当天文件和音频 → 推送 → 发微信 |
| `.bin/prompt.md` | 生成用提示词（占位符 `{{DATE}}` `{{DIR}}` `{{DAY}}` `{{DAY_TYPE}}` `{{CYCLE_DAYS}}`，由脚本替换） |
| `.bin/make_audio.py` | 读每日文件里的句子和（Day X 第 Y 句）复习引用，生成整段音频并写入"今日音频"小节 |
| `.bin/make_video.py` | 把每日音频做成带同步字幕的视频（1280x720、约 3–6 MB），输出到 `video/NN-主题.mp4`（例如 `08-说进度.mp4`，不带 Day、不留空格），方便自己上传 B站；字幕时间轴来自 make_audio.py 片段里的 Caption 标记 |
| `video/` | 生成的视频，**不提交**（已 gitignore） |
| `.bin/微信推送配置.md` | Server酱 配置与排查步骤 |
| `错题本.md` | 复习说错的句子，`- Day N 第 M 句：备注`；生成时前 8 条放进"错题重测"。只在本地（已 gitignore），学习者自己维护，生成提示词只读不改 |
| `.logs/` | 运行日志、`<日期>.wechat-sent`（微信已发）、`<日期>.notified`（当天弹过的通知）、`<日期>.last-attempt` / `<日期>.audio-last-attempt`（上次开始生成文件 / 音频的时间）标记（已 gitignore） |

## 常用命令

```bash
# 手动跑一次（当天文件已存在时只补做音频 / 提交 / 推送 / 发微信）
bash .bin/generate.sh

# 测试：指定目录和日期，关闭桌面通知和微信推送
LEARN_DIR=<目录> TARGET_DATE=2026-12-01 NO_NOTIFY=1 bash .bin/generate.sh

# 测超时 / 失败路径：换成假的 claude 脚本
LEARN_DIR=<目录> TARGET_DATE=2026-12-01 NO_NOTIFY=1 CLAUDE_BIN=<假脚本> GENERATE_TIMEOUT_SECONDS=5 bash .bin/generate.sh

# 测音频失败 / 跳过：换成假的 python，或者直接关掉音频
LEARN_DIR=<目录> TARGET_DATE=2026-12-01 NO_NOTIFY=1 AUDIO_PYTHON=<假脚本> MAX_AUDIO_ATTEMPTS=2 AUDIO_RETRY_INTERVAL_SECONDS=0 bash .bin/generate.sh
NO_AUDIO=1 bash .bin/generate.sh

# 测半醒（DarkWake）跳过：假 pmset 输出不含 Graphics 的系统能力
LEARN_DIR=<目录> TARGET_DATE=2026-12-01 NO_NOTIFY=1 PMSET_BIN=<假脚本> bash .bin/generate.sh

# 当天已尝试 6 次、自动重试停止后手动重跑（文件 / 音频）
MAX_ATTEMPTS=99 bash .bin/generate.sh
MAX_AUDIO_ATTEMPTS=99 bash .bin/generate.sh

# 生成带字幕的视频（可以一次传多个文件），输出到 video/
~/.local/share/daily_english/venv/bin/python .bin/make_video.py <每日文件>...

# 单独给某一天生成或重做音频（会更新该文件的"今日音频"小节，之后需要自己提交）
~/.local/share/daily_english/venv/bin/python .bin/make_audio.py <每日文件>

# 看当天日志
tail .logs/$(date +%F).log

# 校验句数
grep -cE '^### [0-9]+\. ' <每日文件>

# 定时任务：每天 07:00、登录时、每 5 分钟（检查，当天已完成即静默退出；生成失败后隔 30 分钟再试，超时后马上重试）触发
# plist 在 ~/Library/LaunchAgents/local.dev-english-daily.plist（不在仓库里）
launchctl list | grep dev-english-daily
```

## 音频依赖

装在仓库外，换电脑时要重新装；没装时脚本跳过音频、只推送文字：

```bash
brew install ffmpeg
python3 -m venv ~/.local/share/daily_english/venv
~/.local/share/daily_english/venv/bin/pip install edge-tts
# 只有做视频（make_video.py）才需要
~/.local/share/daily_english/venv/bin/pip install pillow
```

- 声音：美式 en-US-AvaNeural / en-US-AndrewNeural 按天交替做跟读示范；Day 29 起加印度口音 en-IN-NeerjaNeural / en-IN-PrabhatNeural；中文提示用 zh-CN-XiaoxiaoNeural。在 `make_audio.py` 顶部常量里改。
- edge-tts 走的是微软 Edge"大声朗读"的在线服务，免费、不要 key，但不是官方 API，偶尔会断连或限流：脚本每句重试 4 次，整体失败时 generate.sh 每 10 分钟重试、最多 6 次，之后当天只推文字。
- 单句音频缓存在 `~/.cache/daily_english/tts`，复习旧句子时直接复用；可以随时删。
- 视频字幕用 Pillow 画成图片再拼接：Homebrew 的 ffmpeg 没有 libass / drawtext，不能直接烧字幕。字体用系统自带的 Hiragino Sans GB（中文）和 Helvetica Neue（英文），英文 48 px、中文 34 px，一屏放不下时自动缩小
- 朗读时会把 K8s 读成 Kubernetes、1:1 读成 one-on-one，见 `make_audio.py` 的 `ENGLISH_SPOKEN_FORMS`。

## 编码与内容约定

- 每日文件版式以最新一份同类型文件为模板，三种日类型（新句日 / 周复习日 / 复习轮）的结构见 `00_课程表.md`
- 天数和日类型由 generate.sh 算好传进提示词；提交前校验 DayNN 等于每日文件总数、`### N.` 句数符合日类型（新句日 10，复习日 0）
- 复习、练习和今日自测只能用普通编号列表，不能用 `### N.` 格式，否则句数校验会多算
- 复习项必须带全角 `（Day X 第 Y 句）` 标注：音频脚本靠它回原文件取句子
- "今日音频"小节由 make_audio.py 插入，提示词和手写内容都不要自己写音频链接
- 严格遵守当天等级的句长和语法上限（见课程表）；句子从易到难排列，不和已学句子重复
- 音标拿不准写 "—"，不要编
- 脚本改动保持 `set -euo pipefail`、显式错误处理、不 force push
- 脚本里变量后紧跟中文全角标点时写 `${var}`：macOS 自带 bash 3.2 会把全角字符当成变量名的一部分，`set -u` 下直接报错退出
- bash 3.2 下空数组在 `set -u` 里展开会报错：用 `${arr[@]+"${arr[@]}"}`
- commit 用 Conventional Commits：`docs(dayNN)` / `feat(生成)` / `feat(音频)` / `docs(课程)` 等

## 禁改 / 注意

- **Server酱 SendKey 只放 `~/.config/daily_english/serverchan_key`（600 权限），绝不进仓库**
- 已发布的每日文件不要改句子本身（复习部分和音频都按 Day/句号引用它们）；"今日音频"小节可以由脚本更新
- `generate.sh` 推送时会带上本地所有领先远端的提交——本地手动提交会随下一次生成或补推一起推上去（当天已完成后的重试直接退出，不推送）
- launchd 直接执行工作区里的 `.bin/generate.sh`：改脚本时在别的 worktree 里改好、测完再合回 main，不要在主工作区里边改边等它触发
- `.logs/` 不提交
