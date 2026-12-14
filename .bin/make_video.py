#!/usr/bin/env python3
"""把每日音频做成带字幕的视频（方便上传 B站等视频平台）。

用法：make_video.py <每日文件路径>...   输出到学习目录下的 video/（已 gitignore，不进仓库）

- 音频直接用 audio/<日期>_DayNN.mp3，不重新合成。
- 字幕时间轴：按 make_audio.py 的同一套片段（单句音频都在缓存里）重建一遍，
  片段里的 Caption 标记就是每条字幕的起点；再按 mp3 实际时长等比校正，消除拼接带来的累计误差。
- 画面：每条字幕用 Pillow 画成一张图（本机 ffmpeg 没有 libass / drawtext），再用 ffmpeg 按时长拼成视频。
- 体积：1280x720、10 帧/秒的静态画面，H.264 CRF 30；音频 AAC 64 kbps 单声道。10 分钟大约 6 MB。

退出码：0 成功；1 文件内容或音频有问题；2 语音合成失败（缓存缺句子又连不上语音服务）；3 ffmpeg 出错。
"""

from __future__ import annotations

import asyncio
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

import make_audio as audio

WIDTH, HEIGHT = 1280, 720
FPS = 10
VIDEO_CRF = "30"
AUDIO_BITRATE = "64k"

CHINESE_FONT = "/System/Library/Fonts/Hiragino Sans GB.ttc"
CHINESE_REGULAR, CHINESE_BOLD = 0, 2  # W3 / W6
ENGLISH_FONT = "/System/Library/Fonts/HelveticaNeue.ttc"
ENGLISH_BOLD = 1

BACKGROUND = (17, 24, 39)
HEADER_TEXT = (255, 255, 255)
MUTED = (148, 163, 184)
ACCENT = (34, 197, 94)
ENGLISH_COLOR = (255, 255, 255)
CHINESE_COLOR = (203, 213, 225)

TITLE_RE = re.compile(r"^# (Day \d+) · [\d-]+ · (.+)$")


@dataclass(frozen=True)
class Cue:
    start: float
    caption: audio.Caption


class Fonts:
    """按字号缓存字体；正文字号由 fit_blocks 按画面能放下的最大值决定。"""

    def __init__(self) -> None:
        self._cache: dict[tuple[str, int, int], ImageFont.FreeTypeFont] = {}
        self.header = self.get(CHINESE_FONT, CHINESE_BOLD, 28)
        self.small = self.get(CHINESE_FONT, CHINESE_REGULAR, 22)
        self.section = self.get(CHINESE_FONT, CHINESE_BOLD, 26)

    def get(self, path: str, index: int, size: int) -> ImageFont.FreeTypeFont:
        key = (path, index, size)
        if key not in self._cache:
            self._cache[key] = ImageFont.truetype(path, size, index=index)
        return self._cache[key]


# 正文区域：标题栏和小节名下面，到画面底部留 40 像素
CONTENT_TOP = 175
CONTENT_BOTTOM = HEIGHT - 40
CONTENT_WIDTH = WIDTH - 120
MAX_ENGLISH_SIZE = 48  # 正常阅读字号；只有一屏放不下时才往小调
MIN_ENGLISH_SIZE = 30
MAX_CHINESE_ONLY_SIZE = 44  # 只有中文的画面（提示语、背诵出题）
CHINESE_RATIO = 0.71  # 中英同屏时中文 34 px
LINE_SPACING = 1.22
BLOCK_GAP_RATIO = 0.7

Block = tuple[list[str], ImageFont.FreeTypeFont, tuple[int, int, int]]


TOKEN_RE = re.compile(r"[A-Za-z0-9'’\-.,!?:;%/@#&+*=()\[\]\"_$]+|\s+|.")
# 不能放在行首的标点：换行时连同前一个字一起挪到下一行
NO_LINE_START = set("，。？！、；：）》」』”’…%,.?!;:)]")


def wrap(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    """按宽度折行：英文单词（连同标点）不拆开，中文按字断开，标点不放在行首。"""
    if not text:
        return []
    tokens = TOKEN_RE.findall(text)
    lines: list[list[str]] = [[]]
    for token in tokens:
        current = lines[-1]
        candidate = "".join(current + [token])
        if not current or draw.textlength(candidate.rstrip(), font=font) <= max_width:
            if current or not token.isspace():
                current.append(token)
            continue
        if token.isspace():
            lines.append([])
            continue
        carried: list[str] = []
        if token[0] in NO_LINE_START and len(current) > 1:
            carried = [current.pop()]
        lines.append(carried + [token])
    return ["".join(line).strip() for line in lines if "".join(line).strip()]


def balanced_wrap(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    """先按最大宽度折行，再在行数不变的前提下收窄宽度，避免最后一行只剩一两个字。"""
    lines = wrap(draw, text, font, max_width)
    if len(lines) < 2:
        return lines
    best = lines
    width = max_width
    while width > max_width // 2:
        width -= 20
        candidate = wrap(draw, text, font, width)
        if len(candidate) != len(lines):
            break
        best = candidate
    return best


def line_height(font: ImageFont.FreeTypeFont) -> int:
    return int(font.size * LINE_SPACING)


def blocks_height(blocks: list[Block]) -> int:
    height = sum(line_height(font) * len(lines) for lines, font, _ in blocks)
    gaps = [int(blocks[i][1].size * BLOCK_GAP_RATIO) for i in range(1, len(blocks))]
    return height + sum(gaps)


def fit_blocks(draw: ImageDraw.ImageDraw, caption: audio.Caption, fonts: Fonts) -> list[Block]:
    """用正常字号排版；一屏放不下时才逐步缩小字号，保证全部内容显示完整。"""
    available = CONTENT_BOTTOM - CONTENT_TOP
    for size in range(MAX_ENGLISH_SIZE, MIN_ENGLISH_SIZE - 1, -2):
        blocks: list[Block] = []
        if caption.english:
            english_font = fonts.get(ENGLISH_FONT, ENGLISH_BOLD, size)
            blocks.append((balanced_wrap(draw, caption.english, english_font, CONTENT_WIDTH), english_font, ENGLISH_COLOR))
            if caption.chinese:
                chinese_font = fonts.get(CHINESE_FONT, CHINESE_REGULAR, int(size * CHINESE_RATIO))
                blocks.append((balanced_wrap(draw, caption.chinese, chinese_font, CONTENT_WIDTH), chinese_font, CHINESE_COLOR))
        elif caption.chinese:
            # 只有中文：提示语、背诵出题阶段。中文就是主角，用和英文一样大的粗体
            chinese_font = fonts.get(CHINESE_FONT, CHINESE_BOLD, min(size, MAX_CHINESE_ONLY_SIZE))
            blocks.append((balanced_wrap(draw, caption.chinese, chinese_font, CONTENT_WIDTH), chinese_font, ENGLISH_COLOR))
            if caption.section.startswith("背诵 "):
                hint_font = fonts.get(CHINESE_FONT, CHINESE_REGULAR, 24)
                blocks.append((["在停顿里说出英文……"], hint_font, MUTED))
        if blocks_height(blocks) <= available:
            return blocks
    raise audio.SourceError(f"字幕太长，最小字号也放不下：{caption}")


def render_frame(path: Path, header: str, caption: audio.Caption, fonts: Fonts) -> None:
    image = Image.new("RGB", (WIDTH, HEIGHT), BACKGROUND)
    draw = ImageDraw.Draw(image)

    draw.text((60, 34), header, font=fonts.header, fill=HEADER_TEXT)
    brand = "研发英语 · 跟读 + 背诵"
    draw.text((WIDTH - 60 - draw.textlength(brand, font=fonts.small), 40), brand, font=fonts.small, fill=MUTED)
    draw.line((60, 92, WIDTH - 60, 92), fill=(51, 65, 85), width=2)
    draw.text((60, 112), caption.section, font=fonts.section, fill=ACCENT)

    blocks = fit_blocks(draw, caption, fonts)
    y = CONTENT_TOP + (CONTENT_BOTTOM - CONTENT_TOP - blocks_height(blocks)) // 2
    for index, (lines, font, color) in enumerate(blocks):
        if index:
            y += int(font.size * BLOCK_GAP_RATIO)
        for line in lines:
            x = (WIDTH - draw.textlength(line, font=font)) / 2
            # 文字按行高居中：Pillow 的 y 是字形顶部，往下挪一点让行内视觉居中
            draw.text((x, y + (line_height(font) - font.size) // 2), line, font=font, fill=color)
            y += line_height(font)

    image.save(path, optimize=True)


def build_cues(
    segments: list[audio.Segment], tools: audio.AudioTools, actual_seconds: float
) -> list[Cue]:
    """按片段时长累加出每个字幕标记的起点，再按实际时长等比校正。"""
    cues: list[Cue] = []
    elapsed = 0.0
    for segment in segments:
        if isinstance(segment, audio.Caption):
            cues.append(Cue(elapsed, segment))
        elif isinstance(segment, audio.Silence):
            elapsed += round(segment.seconds, 1)
        else:
            elapsed += tools.duration(segment)
    if not cues or elapsed <= 0:
        raise audio.SourceError("没有字幕标记，无法生成视频")
    scale = actual_seconds / elapsed
    return [Cue(cue.start * scale, cue.caption) for cue in cues]


def header_of(md_path: Path) -> str:
    first_line = md_path.read_text(encoding="utf-8").splitlines()[0]
    match = TITLE_RE.match(first_line)
    if not match:
        raise audio.SourceError(f"{md_path.name} 的标题行格式不对：{first_line}")
    topic = match.group(2).split("：")[0]
    return f"{match.group(1)} · {topic}"


def video_name(md_path: Path) -> str:
    """文件名就是 B站多 P 投稿时每一 P 的默认标题：两位序号 + 短横线 + 主题，不带 Day、不留空格，例如 "08-说进度.mp4"。"""
    match = re.match(r"^[\d-]+_Day(\d+)_(.+)\.md$", md_path.name)
    if not match:
        raise audio.SourceError(f"文件名不是 日期_DayNN_主题.md 格式：{md_path.name}")
    return f"{match.group(1)}-{match.group(2)}.mp4"


async def make_video(md_path: Path, output_dir: Path, fonts: Fonts) -> Path:
    learn_dir = md_path.parent
    mp3 = learn_dir / "audio" / audio.audio_name(md_path)
    if not mp3.is_file():
        raise audio.SourceError(f"找不到音频 {mp3}，先运行 make_audio.py")

    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    ffprobe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    audio.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tools = audio.AudioTools(ffmpeg, ffprobe, audio.CACHE_DIR)
    speaker = audio.Speaker(tools, audio.CACHE_DIR)

    day = audio.day_number_of(md_path)
    new_sentences = list(audio.parse_sentences(md_path).values())
    review_sentences = audio.collect_review_sentences(
        md_path, audio.find_day_files(learn_dir)
    )
    shadow = await audio.build_shadow_track(
        speaker, day, new_sentences, review_sentences, tools
    )
    recall = await audio.build_recall_track(
        speaker, day, new_sentences + review_sentences, tools
    )
    total_seconds = tools.duration(mp3)
    cues = build_cues(shadow + [audio.Silence(1.5)] + recall, tools, total_seconds)

    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / video_name(md_path)
    header = header_of(md_path)
    with tempfile.TemporaryDirectory() as work_dir:
        work = Path(work_dir)
        frame_of: dict[audio.Caption, Path] = {}
        entries: list[str] = []
        for index, cue in enumerate(cues):
            if cue.caption not in frame_of:
                frame_of[cue.caption] = work / f"frame_{len(frame_of):04d}.png"
                render_frame(frame_of[cue.caption], header, cue.caption, fonts)
            end = cues[index + 1].start if index + 1 < len(cues) else total_seconds
            entries += [
                f"file '{frame_of[cue.caption]}'",
                f"duration {max(0.1, end - cue.start):.3f}",
            ]
        entries.append(
            f"file '{frame_of[cues[-1].caption]}'"
        )  # concat 要求最后一张再写一次，时长才算数
        (work / "frames.txt").write_text("\n".join(entries) + "\n", encoding="utf-8")

        partial = output.with_name(output.name + ".part.mp4")
        try:
            audio.run_ffmpeg(
                [
                    ffmpeg,
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(work / "frames.txt"),
                    "-i",
                    str(mp3),
                    "-map",
                    "0:v",
                    "-map",
                    "1:a",
                    "-vf",
                    f"fps={FPS},format=yuv420p",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-tune",
                    "stillimage",
                    "-crf",
                    VIDEO_CRF,
                    "-g",
                    str(FPS * 10),
                    "-c:a",
                    "aac",
                    "-b:a",
                    AUDIO_BITRATE,
                    "-ac",
                    "1",
                    "-movflags",
                    "+faststart",
                    "-shortest",
                    "-metadata",
                    f"title={header}",
                    str(partial),
                ]
            )
            partial.replace(output)
        finally:
            partial.unlink(missing_ok=True)
    return output


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("用法：make_video.py <每日文件路径>...", file=sys.stderr)
        return 1
    fonts = Fonts()
    status = 0
    for argument in argv[1:]:
        md_path = Path(argument).resolve()
        try:
            output = asyncio.run(make_video(md_path, md_path.parent / "video", fonts))
            print(output.relative_to(md_path.parent))
        except audio.SourceError as error:
            print(f"error: {md_path.name}: {error}", file=sys.stderr)
            status = max(status, 1)
        except audio.SpeechError as error:
            print(f"error: {md_path.name}: {error}", file=sys.stderr)
            status = max(status, 2)
        except audio.FfmpegError as error:
            print(f"error: {md_path.name}: {error}", file=sys.stderr)
            status = max(status, 3)
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv))
