#!/usr/bin/env python3
"""为一份每日学习文件生成一整段音频（先跟读、后背诵），并在文件里写入带播放按钮的"今日音频"小节。

用法：make_audio.py <每日文件路径>

- 跟读：今日新句每句先慢速、再正常速度，每遍后面留出跟读的停顿；然后是复习句（正常速度读一遍）；
  Day 29 起再附一段印度口音朗读，用来适应阿联酋职场里常见的口音。复习日没有新句，复习句按新句的方式跟读。
- 背诵：先读中文，留出说英文的时间，再读英文答案。覆盖今日新句和复习句。
- 两部分拼成一个 mp3（audio/<日期>_DayNN.mp3），文件顶部的播放按钮从头播到尾，另给一个 #t= 链接直接跳到背诵。
- 句子来源：今日文件里的 `### N. 英文` 标题，标题后第一行非空行是中文翻译；
  复习句按文件里的 `（Day X 第 Y 句）` 引用，回到 Day X 的文件里找原句，不靠模型抄写。
- 语音用 edge-tts（微软神经网络语音）。单句音频缓存在 ~/.cache/daily_english/tts，
  重试和以后复习同一句时直接复用，不重复请求。
- 用 ffmpeg 拼接成单声道 mp3（VBR，停顿几乎不占体积）。

退出码：0 成功；1 参数或文件内容有问题；2 语音合成失败；3 缺少 ffmpeg / ffprobe 或拼接失败。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import aiohttp
import edge_tts

# 美式发音做跟读示范，按天交替女声 / 男声；复习句用另一个声音，多听几种音色
US_VOICES = ("en-US-AvaNeural", "en-US-AndrewNeural")
# 阿联酋科技公司里印度同事很多，Day 29（第二阶段）起加一段印度口音朗读
INDIAN_VOICES = ("en-IN-NeerjaNeural", "en-IN-PrabhatNeural")
CHINESE_VOICE = "zh-CN-XiaoxiaoNeural"
SLOW_RATE = "-25%"
NORMAL_RATE = "+0%"
ACCENT_START_DAY = 29

# 每次请求之间稍等一下，避免请求太密被服务端限流
REQUEST_INTERVAL_SECONDS = 0.2
RETRY_DELAYS_SECONDS = (0, 3, 8, 15)
REQUEST_TIMEOUT_SECONDS = 90

CACHE_DIR = (
    Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    / "daily_english"
    / "tts"
)
AUDIO_SECTION_HEADING = "## 今日音频"
PLAY_BUTTON_PATH = "assets/play-button.svg"
REMOTE_BRANCH = "main"

DAY_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_Day(\d+)_.+\.md$")
HEADING_RE = re.compile(r"^### (\d+)\. (.+?)\s*$")
REFERENCE_RE = re.compile(r"（Day\s*(\d+)\s*第\s*(\d+)\s*句）")
FULLWIDTH_PAREN_RE = re.compile(r"（[^）]*）")
CJK_RE = re.compile(r"[　-〿一-鿿＀-￯]+")
MARKDOWN_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")

# 书面写法和口语读法不同的词：只影响朗读，不改文件
ENGLISH_SPOKEN_FORMS = (
    (re.compile(r"\bK8s\b"), "Kubernetes"),
    (re.compile(r"\b1:1s\b"), "one-on-ones"),
    (re.compile(r"\b1:1\b"), "one-on-one"),
)
CHINESE_SPOKEN_FORMS = (
    (re.compile(r"1:1"), "一对一"),
    (re.compile(r"\bK8s\b"), "Kubernetes"),
)


class SourceError(Exception):
    """学习文件内容不符合约定（找不到句子、引用对不上等）。"""


class SpeechError(Exception):
    """语音合成重试后仍然失败。"""


class FfmpegError(Exception):
    """ffmpeg / ffprobe 缺失或执行失败。"""


@dataclass(frozen=True)
class Sentence:
    english: str
    chinese: str
    label: str  # 例如 "Day 6 第 3 句"，只用于报错


@dataclass(frozen=True)
class Silence:
    seconds: float


@dataclass(frozen=True)
class Caption:
    """字幕标记：不占时长、不进音频，只告诉 make_video.py 从这里开始屏幕上显示什么，直到下一个标记。"""

    section: str
    english: str = ""
    chinese: str = ""


Segment = Path | Silence | Caption


def strip_markdown(text: str) -> str:
    text = MARKDOWN_LINK_RE.sub(r"\1", text)
    text = text.replace("**", "").replace("`", "")
    return " ".join(text.split())


def clean_english(text: str) -> str:
    """标题里只留英文：去掉加粗、全角括号里的说明和其他中文。"""
    text = FULLWIDTH_PAREN_RE.sub("", strip_markdown(text))
    text = CJK_RE.sub(" ", text)
    return " ".join(text.split())


def spoken(text: str, forms: tuple[tuple[re.Pattern[str], str], ...]) -> str:
    for pattern, replacement in forms:
        text = pattern.sub(replacement, text)
    return text


def day_number_of(path: Path) -> int:
    match = DAY_FILE_RE.match(path.name)
    if not match:
        raise SourceError(f"文件名不是 日期_DayNN_主题.md 格式：{path.name}")
    return int(match.group(2))


def find_day_files(learn_dir: Path) -> dict[int, Path]:
    files: dict[int, Path] = {}
    for path in sorted(learn_dir.glob("20*_Day*.md")):
        match = DAY_FILE_RE.match(path.name)
        if match:
            files[int(match.group(2))] = path
    return files


def parse_sentences(path: Path) -> dict[int, Sentence]:
    """读出文件里的 `### N. 英文` 句子，以及紧跟在后面的中文翻译。"""
    day = day_number_of(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    sentences: dict[int, Sentence] = {}
    for index, line in enumerate(lines):
        match = HEADING_RE.match(line)
        if not match:
            continue
        number = int(match.group(1))
        chinese = next(
            (
                candidate.strip()
                for candidate in lines[index + 1 :]
                if candidate.strip()
            ),
            "",
        )
        # 中文翻译应该是普通文字行，碰到列表、标题或引用块说明版式不对
        if chinese.startswith(("-", "#", ">")):
            raise SourceError(
                f"{path.name} 第 {number} 句标题后面不是中文翻译：{chinese}"
            )
        english = clean_english(match.group(2))
        if not english:
            raise SourceError(f"{path.name} 第 {number} 句没有英文内容")
        sentences[number] = Sentence(
            english, strip_markdown(chinese), f"Day {day} 第 {number} 句"
        )
    return sentences


def collect_review_sentences(path: Path, day_files: dict[int, Path]) -> list[Sentence]:
    """按出现顺序收集 `（Day X 第 Y 句）` 引用的原句，去重，跳过指向当天的引用。"""
    today = day_number_of(path)
    parsed: dict[int, dict[int, Sentence]] = {}
    seen: set[tuple[int, int]] = set()
    result: list[Sentence] = []
    for match in REFERENCE_RE.finditer(path.read_text(encoding="utf-8")):
        key = (int(match.group(1)), int(match.group(2)))
        if key in seen or key[0] == today:
            continue
        seen.add(key)
        source_file = day_files.get(key[0])
        if source_file is None:
            print(
                f"warn: 找不到 Day {key[0]} 的文件，跳过这条复习引用", file=sys.stderr
            )
            continue
        if key[0] not in parsed:
            parsed[key[0]] = parse_sentences(source_file)
        sentence = parsed[key[0]].get(key[1])
        if sentence is None:
            print(
                f"warn: Day {key[0]} 没有第 {key[1]} 句，跳过这条复习引用",
                file=sys.stderr,
            )
            continue
        result.append(sentence)
    return result


def run_ffmpeg(arguments: list[str]) -> str:
    try:
        completed = subprocess.run(
            arguments, capture_output=True, text=True, check=False
        )
    except FileNotFoundError as error:
        raise FfmpegError(f"找不到 {arguments[0]}") from error
    if completed.returncode != 0:
        raise FfmpegError(
            f"{Path(arguments[0]).name} 执行失败：{completed.stderr.strip()[-500:]}"
        )
    return completed.stdout


class AudioTools:
    """包装 ffmpeg / ffprobe：测时长、生成静音、拼接。"""

    def __init__(self, ffmpeg: str, ffprobe: str, cache_dir: Path) -> None:
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.cache_dir = cache_dir
        self._durations: dict[Path, float] = {}

    def duration(self, path: Path) -> float:
        if path not in self._durations:
            output = run_ffmpeg(
                [
                    self.ffprobe,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "csv=p=0",
                    str(path),
                ]
            )
            try:
                self._durations[path] = float(output.strip())
            except ValueError as error:
                raise FfmpegError(f"读不出音频时长：{path}") from error
        return self._durations[path]

    def silence(self, seconds: float) -> Path:
        milliseconds = int(round(seconds * 10)) * 100  # 按 0.1 秒取整，方便复用缓存
        path = self.cache_dir / f"silence_{milliseconds}ms.mp3"
        if not path.exists():
            partial = path.with_name(f"{path.stem}.{os.getpid()}.part.mp3")  # 带进程号：缓存目录可能被多个进程同时写
            run_ffmpeg(
                [
                    self.ffmpeg,
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=24000:cl=mono",
                    "-t",
                    f"{milliseconds / 1000:.1f}",
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "48k",
                    str(partial),
                ]
            )
            partial.replace(path)
        return path

    def concat(self, segments: list[Segment], output: Path, title: str) -> None:
        """把片段拼成一个 mp3，先写临时文件，成功后再替换，失败不会留下半截文件。"""
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as work_dir:
            list_file = Path(work_dir) / "list.txt"
            entries = []
            for segment in segments:
                if isinstance(segment, Caption):
                    continue
                path = (
                    self.silence(segment.seconds)
                    if isinstance(segment, Silence)
                    else segment
                )
                entries.append("file '{}'".format(str(path).replace("'", "'\\''")))
            list_file.write_text("\n".join(entries) + "\n", encoding="utf-8")
            partial = output.with_name(output.name + ".part.mp3")
            try:
                run_ffmpeg(
                    [
                        self.ffmpeg,
                        "-y",
                        "-v",
                        "error",
                        "-f",
                        "concat",
                        "-safe",
                        "0",
                        "-i",
                        str(list_file),
                        "-ac",
                        "1",
                        "-ar",
                        "24000",
                        "-c:a",
                        "libmp3lame",
                        "-q:a",
                        "4",
                        "-metadata",
                        f"title={title}",
                        "-metadata",
                        "artist=研发英语",
                        str(partial),
                    ]
                )
                partial.replace(output)
            finally:
                partial.unlink(missing_ok=True)


class Speaker:
    """调用 edge-tts 合成单句，带缓存和重试。"""

    def __init__(self, tools: AudioTools, cache_dir: Path) -> None:
        self.tools = tools
        self.cache_dir = cache_dir

    async def say(self, text: str, voice: str, rate: str = NORMAL_RATE) -> Path:
        key = hashlib.sha1(f"{voice}|{rate}|{text}".encode("utf-8")).hexdigest()
        path = self.cache_dir / f"{key}.mp3"
        if path.exists() and path.stat().st_size > 0:
            return path

        last_error: Exception | None = None
        for attempt, delay in enumerate(RETRY_DELAYS_SECONDS, start=1):
            await asyncio.sleep(delay or REQUEST_INTERVAL_SECONDS)
            partial = path.with_name(f"{path.stem}.{os.getpid()}.part.mp3")  # 带进程号：缓存目录可能被多个进程同时写
            try:
                communicate = edge_tts.Communicate(text, voice, rate=rate)
                await asyncio.wait_for(
                    communicate.save(str(partial)), timeout=REQUEST_TIMEOUT_SECONDS
                )
                if self.tools.duration(partial) <= 0:
                    raise SpeechError("合成结果时长为 0")
                partial.replace(path)
                return path
            except (
                edge_tts.exceptions.EdgeTTSException,
                aiohttp.ClientError,
                asyncio.TimeoutError,
                OSError,
                FfmpegError,
                SpeechError,
            ) as error:
                last_error = error
                partial.unlink(missing_ok=True)
                print(
                    f"warn: 合成失败（{voice}，第 {attempt} 次）：{type(error).__name__}: {error}",
                    file=sys.stderr,
                )
        raise SpeechError(
            f"语音合成重试 {len(RETRY_DELAYS_SECONDS)} 次仍失败：{voice} {text!r}：{last_error}"
        )


def pause_for_repeat(english_seconds: float) -> Silence:
    """跟读停顿：比原句稍长一点，A2 水平跟读一般要 1.2 倍时长。"""
    return Silence(round(english_seconds * 1.2 + 1.0, 1))


def pause_for_recall(english_seconds: float) -> Silence:
    """背诵停顿：听完中文后想一下再说英文，给原句 1.5 倍时长再加思考时间。"""
    return Silence(round(max(3.0, english_seconds * 1.5 + 1.5), 1))


async def build_shadow_track(
    speaker: Speaker,
    day: int,
    new: list[Sentence],
    review: list[Sentence],
    tools: AudioTools,
) -> list[Segment]:
    main_voice, review_voice = US_VOICES[day % 2], US_VOICES[(day + 1) % 2]
    segments: list[Segment] = [
        Caption("跟读", chinese="每句先慢速，再正常速度，停顿的时候大声跟着说"),
        await speaker.say(
            f"Day {day}，跟读。每句先慢速，再正常速度，停顿的时候大声跟着说。",
            CHINESE_VOICE,
        ),
        Silence(1.0),
    ]

    # 有新句时跟读新句；复习日没有新句，就把复习句当作跟读主体
    focus, extra_review = (new, review) if new else (review, [])
    for index, sentence in enumerate(focus, start=1):
        segments.append(Caption(f"跟读 {index}/{len(focus)}", sentence.english, sentence.chinese))
        text = spoken(sentence.english, ENGLISH_SPOKEN_FORMS)
        slow = await speaker.say(text, main_voice, SLOW_RATE)
        normal = await speaker.say(text, main_voice)
        repeat_pause = pause_for_repeat(tools.duration(normal))
        segments += [slow, repeat_pause, normal, repeat_pause, Silence(0.6)]

    if extra_review:
        segments += [
            Caption("复习", chinese="听完跟着说一遍"),
            await speaker.say("复习。听完跟着说一遍。", CHINESE_VOICE),
            Silence(1.0),
        ]
        for index, sentence in enumerate(extra_review, start=1):
            segments.append(Caption(f"复习 {index}/{len(extra_review)}", sentence.english, sentence.chinese))
            normal = await speaker.say(
                spoken(sentence.english, ENGLISH_SPOKEN_FORMS), review_voice
            )
            segments += [normal, pause_for_repeat(tools.duration(normal)), Silence(0.4)]

    if new and day >= ACCENT_START_DAY:
        accent_voice = INDIAN_VOICES[day % 2]
        segments += [
            Caption("口音听力", chinese="同样的句子，换成印度口音，只听不跟"),
            await speaker.say(
                "口音听力。同样的句子，换成印度口音，只听不跟。", CHINESE_VOICE
            ),
            Silence(1.0),
        ]
        for index, sentence in enumerate(new, start=1):
            segments += [
                Caption(f"口音听力 {index}/{len(new)}", sentence.english, sentence.chinese),
                await speaker.say(
                    spoken(sentence.english, ENGLISH_SPOKEN_FORMS), accent_voice
                ),
                Silence(1.2),
            ]

    segments += [
        Silence(0.5),
        Caption("跟读", chinese="跟读结束，下面是背诵"),
        await speaker.say("跟读结束，下面是背诵。", CHINESE_VOICE),
    ]
    return segments


async def build_recall_track(
    speaker: Speaker, day: int, sentences: list[Sentence], tools: AudioTools
) -> list[Segment]:
    voice = US_VOICES[day % 2]
    segments: list[Segment] = [
        Caption("背诵", chinese="先听中文，在停顿里说出英文，再听答案"),
        await speaker.say("背诵。先听中文，在停顿里说出英文，再听答案。", CHINESE_VOICE),
        Silence(1.0),
    ]
    for index, sentence in enumerate(sentences, start=1):
        label = f"背诵 {index}/{len(sentences)}"
        prompt = await speaker.say(
            spoken(sentence.chinese, CHINESE_SPOKEN_FORMS), CHINESE_VOICE
        )
        answer = await speaker.say(
            spoken(sentence.english, ENGLISH_SPOKEN_FORMS), voice
        )
        # 先只显示中文，读到英文答案时才显示英文，不提前剧透
        segments += [
            Caption(label, english="", chinese=sentence.chinese),
            prompt,
            pause_for_recall(tools.duration(answer)),
            Caption(label, sentence.english, sentence.chinese),
            answer,
            Silence(1.5),
        ]
    segments += [
        Silence(0.5),
        Caption("背诵", chinese="今天的练习结束"),
        await speaker.say("今天的练习结束。", CHINESE_VOICE),
    ]
    return segments


def segments_seconds(segments: list[Segment], tools: AudioTools) -> float:
    """片段总时长，用来算"背诵"在整段音频里从第几秒开始。静音和 AudioTools.silence 一样按 0.1 秒取整。"""
    return sum(
        round(segment.seconds, 1) if isinstance(segment, Silence) else tools.duration(segment)
        for segment in segments
        if not isinstance(segment, Caption)
    )


def repo_raw_root(learn_dir: Path) -> str:
    """仓库文件的 GitHub raw 根地址，微信推送里也能直接点开；拿不到远端时返回空串，用相对路径。"""
    override = os.environ.get("RAW_URL_BASE")
    if override:
        return override.rstrip("/")
    try:
        remote = subprocess.run(
            ["git", "-C", str(learn_dir), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return ""
    match = re.search(r"github\.com[:/]([^/]+)/(.+?)(?:\.git)?$", remote)
    if not match:
        return ""
    return f"https://raw.githubusercontent.com/{match.group(1)}/{match.group(2)}/{REMOTE_BRANCH}"


def repo_url(root: str, relative_path: str) -> str:
    return f"{root}/{relative_path}" if root else relative_path


def minutes_label(seconds: float) -> str:
    return f"约 {max(1, round(seconds / 60))} 分钟"


def render_audio_section(
    root: str, audio_name: str, total_seconds: float, recall_start_seconds: float, with_accent: bool
) -> list[str]:
    """播放按钮（SVG 图片链接到整段 mp3）+ 一句用法 + 跳到背诵的链接（#t= 媒体片段，浏览器不支持时从头播放）。"""
    audio_url = repo_url(root, f"audio/{audio_name}")
    button_url = repo_url(root, PLAY_BUTTON_PATH)
    jump_seconds = max(0, int(recall_start_seconds))
    accent_note = "跟读之后有一段印度口音朗读，只听不跟。" if with_accent else ""
    return [
        AUDIO_SECTION_HEADING,
        "",
        f"[![▶ 播放今日音频（{minutes_label(total_seconds)}）]({button_url})]({audio_url})",
        "",
        f"全程{minutes_label(total_seconds)}：先**跟读**，每句先慢速、再正常速度，停顿时大声跟着说；{accent_note}"
        "再**背诵**，先听中文，在停顿里说出英文，再听答案。"
        f"睡前只想听背诵：[从背诵开始（第 {jump_seconds // 60} 分 {jump_seconds % 60} 秒）]({audio_url}#t={jump_seconds})",
        "",
    ]


def upsert_audio_section(md_path: Path, section: list[str]) -> None:
    """写入"今日音频"小节：已有就替换，没有就放在第一个二级标题前面。只动这一节，不碰句子。"""
    lines = md_path.read_text(encoding="utf-8").splitlines()

    if AUDIO_SECTION_HEADING in lines:
        start = lines.index(AUDIO_SECTION_HEADING)
        end = next(
            (i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")),
            len(lines),
        )
        lines[start:end] = section
    else:
        insert_at = next(
            (i for i, line in enumerate(lines) if line.startswith("## ")), None
        )
        if insert_at is None:
            raise SourceError(f"{md_path.name} 里没有二级标题，不知道音频小节该放哪")
        lines[insert_at:insert_at] = section

    partial = md_path.with_name(md_path.name + ".part")
    partial.write_text("\n".join(lines) + "\n", encoding="utf-8")
    partial.replace(md_path)


def audio_name(md_path: Path) -> str:
    match = DAY_FILE_RE.match(md_path.name)
    if not match:
        raise SourceError(f"文件名不是 日期_DayNN_主题.md 格式：{md_path.name}")
    return f"{match.group(1)}_Day{match.group(2)}.mp3"


async def make_audio(md_path: Path) -> list[Path]:
    ffmpeg, ffprobe = (
        shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg",
        shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe",
    )
    if not (Path(ffmpeg).exists() and Path(ffprobe).exists()):
        raise FfmpegError("没有安装 ffmpeg（brew install ffmpeg）")

    learn_dir = md_path.parent
    day = day_number_of(md_path)
    new_sentences = list(parse_sentences(md_path).values())
    review_sentences = collect_review_sentences(md_path, find_day_files(learn_dir))
    if not new_sentences and not review_sentences:
        raise SourceError(f"{md_path.name} 里没有新句，也没有复习引用，没东西可读")

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tools = AudioTools(ffmpeg, ffprobe, CACHE_DIR)
    speaker = Speaker(tools, CACHE_DIR)

    shadow_segments = await build_shadow_track(
        speaker, day, new_sentences, review_sentences, tools
    )
    recall_segments = await build_recall_track(
        speaker, day, new_sentences + review_sentences, tools
    )
    # 跟读和背诵拼成一整段，一个按钮从头播到尾；中间留 1.5 秒
    gap = [Silence(1.5)]
    recall_start = segments_seconds(shadow_segments + gap, tools)

    name = audio_name(md_path)
    output = learn_dir / "audio" / name
    tools.concat(shadow_segments + gap + recall_segments, output, f"Day {day:02d} 跟读 + 背诵")

    section = render_audio_section(
        repo_raw_root(learn_dir),
        name,
        tools.duration(output),
        recall_start,
        with_accent=bool(new_sentences) and day >= ACCENT_START_DAY,
    )
    upsert_audio_section(md_path, section)
    return [output]


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("用法：make_audio.py <每日文件路径>", file=sys.stderr)
        return 1
    md_path = Path(argv[1]).resolve()
    if not md_path.is_file():
        print(f"error: 找不到文件 {md_path}", file=sys.stderr)
        return 1
    try:
        outputs = asyncio.run(make_audio(md_path))
    except SourceError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except SpeechError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except FfmpegError as error:
        print(f"error: {error}", file=sys.stderr)
        return 3
    for path in outputs:
        print(path.relative_to(md_path.parent))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
