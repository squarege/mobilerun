"""Render a shareable audit summary and notes without loading account screenshots."""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from PIL.PngImagePlugin import PngInfo

_COLUMNS = (
    ("broker", "券商", 370),
    ("connectivity", "站点连通性", 208),
    ("ksgt", "登录到 KSGT", 240),
    ("funds", "资金查询", 174),
    ("order", "下单", 120),
    ("cancel", "撤单", 120),
    ("conclusion", "结论", 144),
)
_COLORS = {
    "PASS": "#16803a",
    "通过": "#16803a",
    "是": "#16803a",
    "警告": "#b36b00",
    "失败": "#c62828",
    "未知": "#8a4b08",
    "—": "#777777",
}
_UTC8 = timezone(timedelta(hours=8))


def _completion_text(completed_at: float | None) -> str:
    moment = datetime.fromtimestamp(completed_at or time.time(), tz=_UTC8)
    return f"{moment.year}年{moment.month:02d}月{moment.day:02d}日 {moment:%H:%M:%S}（UTC+8）"


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    """Use a local CJK font; a configured font takes precedence over discovery."""
    configured = os.environ.get("MOBILERUN_REPORT_FONT")
    if configured:
        return ImageFont.truetype(configured, size=size)
    weight = "Medium" if bold else "Light"
    candidates = [
        Path("/System/Library/Fonts/PingFang.ttc"),
        Path(f"/System/Library/Fonts/STHeiti {weight}.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
        # RHEL / CentOS package location (wqy-microhei-fonts).
        Path("/usr/share/fonts/wqy-microhei/wqy-microhei.ttc"),
        Path("/usr/share/fonts/wqy-zenhei/wqy-zenhei.ttc"),
        Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "msyh.ttc",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return ImageFont.truetype(str(candidate), size=size)
    raise OSError(
        "PNG export requires a Chinese font; install Noto Sans CJK or set MOBILERUN_REPORT_FONT"
    )


def _wrap(text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
    """Wrap CJK and Latin text by measured width, retaining every character."""
    lines = []
    for paragraph in text.split("\n"):
        line = ""
        for character in paragraph:
            if line and font.getlength(line + character) > width:
                lines.append(line)
                line = ""
            line += character
        lines.append(line)
    return lines


def generate_audit_image(
    rows: list[dict[str, Any]],
    output: str | Path,
    *,
    summary: dict[str, Any],
    completed_at: float | None = None,
) -> Path:
    """Write the summary table and business notes as a single lossless PNG."""
    width, margin = 1440, 32
    body, header, title, note_font = _font(28), _font(26, True), _font(48, True), _font(24)
    heading = _font(32, True)
    summary_text = (
        f"通过 {summary['passed']} / 警告 {summary['warnings']} / 失败 {summary['failed']} / "
        f"未知 {summary['unknown']}（共 {summary['total']} 家券商）"
    )
    stats = _wrap(summary_text, body, width - 2 * margin)
    table_top = 132 + len(stats) * 40 + 30
    layouts = []
    for row in rows:
        cells = [
            _wrap(str(row.get(key, "—")), body, column_width - 24)
            for key, _, column_width in _COLUMNS
        ]
        layouts.append((row, cells, max(72, max(map(len, cells)) * 40 + 24)))
    table_bottom = table_top + 72 + sum(height for _, _, height in layouts)
    if not rows:
        table_bottom += 72
    notes = [
        f"{row['broker']}：{note}"
        for row in rows
        for note in row.get("notes", [])
        if not note.startswith("运行状态：")
    ]
    note_lines = [
        _wrap(note, note_font, width - 2 * margin - 30) for note in (notes or ["无异常记录"])
    ]
    note_top = table_bottom + 40
    completed_line = _completion_text(completed_at)
    title_line = f"移动端巡检 {completed_line}"
    height = note_top + 58 + sum(len(lines) * 36 + 14 for lines in note_lines) + margin
    picture = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(picture)
    draw.text((margin, 28), title_line, font=title, fill="#222222", anchor="lt")
    draw.line((margin, 106, width - margin, 106), fill="#777777", width=2)
    for index, line in enumerate(stats):
        draw.text((margin, 132 + index * 40), line, font=body, fill="#222222", anchor="lt")
    x = margin
    for _, label, column_width in _COLUMNS:
        draw.text((x + 12, table_top + 22), label, font=header, fill="#222222", anchor="lt")
        x += column_width
    y = table_top + 72
    draw.line((margin, y, width - margin, y), fill="#dddddd", width=2)
    for row, cells, row_height in layouts:
        x = margin
        for (key, _, column_width), lines in zip(_COLUMNS, cells, strict=True):
            color = "#333333" if key == "broker" else _COLORS.get(str(row.get(key)), "#333333")
            for index, line in enumerate(lines):
                draw.text((x + 12, y + 22 + index * 40), line, font=body, fill=color, anchor="lt")
            x += column_width
        y += row_height
        draw.line((margin, y, width - margin, y), fill="#dddddd", width=2)
    if not rows:
        draw.text((margin + 12, y + 22), "没有运行记录", font=body, fill="#777777", anchor="lt")
    draw.text((margin, note_top), "备注", font=heading, fill="#222222", anchor="lt")
    y = note_top + 58
    for lines in note_lines:
        draw.ellipse((margin + 4, y + 10, margin + 11, y + 17), fill="#333333")
        for line in lines:
            draw.text((margin + 28, y), line, font=note_font, fill="#333333", anchor="lt")
            y += 36
        y += 14
    # The description contains only visible content, making the image searchable
    # without embedding device identifiers, local paths or screenshot evidence.
    description = [
        "移动端巡检",
        summary_text,
        completed_line,
        " | ".join(label for _, label, _ in _COLUMNS),
    ]
    description.extend(" | ".join(str(row.get(key, "—")) for key, _, _ in _COLUMNS) for row in rows)
    description.extend(["备注", *(notes or ["无异常记录"])])
    metadata = PngInfo()
    metadata.add_text("Description", "\n".join(description))
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    picture.save(output, format="PNG", pnginfo=metadata, optimize=True)
    return output
