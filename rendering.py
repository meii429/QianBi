"""Shared, local Qt rendering for the desktop app, CLI and MCP server."""

import json
import math
import os
import random
import sys
import threading
from collections import OrderedDict
from dataclasses import asdict, dataclass, fields
from functools import lru_cache
from pathlib import Path

from PyQt6.QtCore import (
    QIODevice,
    QPointF,
    QRectF,
    QRegularExpression,
    QSaveFile,
    QSize,
    Qt,
    QTextBoundaryFinder,
)
from PyQt6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontMetricsF,
    QGlyphRun,
    QGuiApplication,
    QImage,
    QImageReader,
    QImageWriter,
    QPainter,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextLayout,
    QTextOption,
)
from PyQt6.QtPdf import QPdfDocument

ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
MAX_PIXELS = 32_000_000
MAX_DIMENSION = 8192
MAX_TEXT_LENGTH = 100_000
_application = None
_fonts = OrderedDict()


def resource_path(relative):
    return ROOT / relative


@dataclass
class RenderConfig:
    text: str = ""
    bg_path: str = str(resource_path("bgs/letter.png"))
    font_path: str = str(resource_path("fonts/hand.ttf"))
    font_size: int = 24
    font_color: str = "#202020"
    font_weight: int = 400
    x: int = 80
    y: int = 80
    font_spacing: float = 0.1
    line_spacing: float = 1.4
    rect_width: int = 560
    rect_height: int = 850
    offset_x: int = 0
    offset_y: int = 0
    size_jitter: int = 0
    jitter_x: int = 0
    jitter_y: int = 0
    stroke_jitter: int = 0
    seed: int = 0
    pdf_page: int = 1


def ensure_application(headless=False):
    """Keep Qt alive; callers must render on the main thread."""
    global _application
    if threading.current_thread() is not threading.main_thread():
        raise ValueError("Qt rendering must run on the main thread")
    if QGuiApplication.instance() is None:
        # Windows' offscreen plugin uses different glyph metrics than the
        # desktop. QGuiApplication alone creates no windows on the native backend.
        if headless and sys.platform != "win32":
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        _application = QGuiApplication([])
    return QGuiApplication.instance()


def _validate(config):
    if not isinstance(config, RenderConfig):
        raise ValueError("Expected a RenderConfig")
    if not isinstance(config.text, str) or len(config.text) > MAX_TEXT_LENGTH:
        raise ValueError(f"Text must contain at most {MAX_TEXT_LENGTH} characters")
    ranges = {
        "font_size": (1, 200),
        "font_weight": (100, 900),
        "x": (0, MAX_DIMENSION),
        "y": (0, MAX_DIMENSION),
        "rect_width": (1, MAX_DIMENSION),
        "rect_height": (1, MAX_DIMENSION),
        "offset_x": (-MAX_DIMENSION, MAX_DIMENSION),
        "offset_y": (-MAX_DIMENSION, MAX_DIMENSION),
        "size_jitter": (0, 30),
        "jitter_x": (0, 50),
        "jitter_y": (0, 50),
        "stroke_jitter": (0, 10),
        "seed": (0, 2_147_483_647),
        "pdf_page": (1, 2_147_483_647),
    }
    for name, (minimum, maximum) in ranges.items():
        value = getattr(config, name)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    for name, minimum, maximum in (
        ("font_spacing", -1, 2),
        ("line_spacing", 0.1, 5),
    ):
        value = getattr(config, name)
        if (
            type(value) not in (int, float)
            or not math.isfinite(value)
            or not minimum <= value <= maximum
        ):
            raise ValueError(f"{name} must be a number from {minimum} to {maximum}")
    if not isinstance(config.font_color, str) or not QColor(config.font_color).isValid():
        raise ValueError("Invalid font color")
    for name in ("bg_path", "font_path"):
        if not isinstance(getattr(config, name), str) or not getattr(config, name):
            raise ValueError(f"{name} must be a nonempty path")


def _file_key(path):
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise ValueError(f"File does not exist: {path}")
    stat = path.stat()
    return str(path), stat.st_mtime_ns, stat.st_size


def _pdf_error(error, path):
    detail = {
        QPdfDocument.Error.FileNotFound: "文件不存在",
        QPdfDocument.Error.InvalidFileFormat: "文件损坏或不是有效的 PDF",
        QPdfDocument.Error.IncorrectPassword: "PDF 已加密，需要密码",
        QPdfDocument.Error.UnsupportedSecurityScheme: "PDF 使用了不支持的加密方式",
    }.get(error, "无法读取 PDF")
    raise ValueError(f"{detail}：{path}")


def _load_pdf(path):
    document = QPdfDocument(None)
    error = document.load(path)
    if error != QPdfDocument.Error.None_ or document.status() != QPdfDocument.Status.Ready:
        _pdf_error(error if error != QPdfDocument.Error.None_ else document.error(), path)
    if document.pageCount() < 1:
        _pdf_error(QPdfDocument.Error.InvalidFileFormat, path)
    return document


def _pdf_background(path, number):
    document = _load_pdf(path)
    try:
        count = document.pageCount()
        if not 1 <= number <= count:
            raise ValueError(f"PDF 页码超出范围：第 {number} 页，共 {count} 页")
        size = document.pagePointSize(number - 1)
        w, h = size.width(), size.height()
        if not (0 < w < math.inf and 0 < h < math.inf):
            raise ValueError("PDF 页面尺寸无效")
        # Two pixels per point = 144 dpi. Keep the aspect ratio at either limit.
        scale = min(2.0, MAX_DIMENSION / max(w, h), math.sqrt(MAX_PIXELS / w / h))
        width, height = max(1, int(w * scale + 0.5)), max(1, int(h * scale + 0.5))
        if width * height > MAX_PIXELS:
            width, height = int(w * scale), int(h * scale)
        page = document.render(number - 1, QSize(width, height))
        if page.isNull():
            _pdf_error(document.error(), path)
        paper = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
        paper.fill(QColor("white"))
        painter = QPainter(paper)
        try:
            painter.drawImage(0, 0, page)
        finally:
            painter.end()
        return paper, count
    finally:
        document.close()


@lru_cache(maxsize=2)
def _background(path, modified, size, pdf_page):
    if Path(path).suffix.lower() == ".pdf":
        return _pdf_background(path, pdf_page)
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    dimensions = reader.size()
    width, height = dimensions.width(), dimensions.height()
    if width <= 0 or height <= 0:
        raise ValueError(f"Cannot read background image: {path}")
    if width > MAX_DIMENSION or height > MAX_DIMENSION or width * height > MAX_PIXELS:
        raise ValueError(f"Background exceeds {MAX_DIMENSION}px or {MAX_PIXELS} pixels")
    image = reader.read()
    if image.isNull():
        raise ValueError(f"Cannot read background image: {reader.errorString()}")
    return image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied), 1


def background_page(config):
    """Return the unmarked paper and page count. QImage detaches on first write."""
    ensure_application()
    image, count = _background(*_file_key(config.bg_path), config.pdf_page)
    return QImage(image), count


def _font_family(path):
    key = _file_key(path)
    if key not in _fonts:
        font_id = QFontDatabase.addApplicationFont(key[0])
        families = QFontDatabase.applicationFontFamilies(font_id)
        if not families:
            raise ValueError(f"Cannot load font: {path}")
        _fonts[key] = font_id, families[0]
        if len(_fonts) > 16:
            _, (old_id, _) = _fonts.popitem(last=False)
            QFontDatabase.removeApplicationFont(old_id)
    _fonts.move_to_end(key)
    return _fonts[key][1]


@lru_cache(maxsize=128)
def _minimum_latin_spacing(family, point_size, weight, size_jitter, jitter_x, stroke_jitter):
    """Keep this script font's ASCII ink bounds from colliding at tight spacing."""
    font = QFont(family)
    font.setPointSize(point_size)
    font.setWeight(QFont.Weight(weight))
    font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0)
    metrics = QFontMetricsF(font)
    characters = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    scale_min = 1 - size_jitter / 100
    scale_max = 1 + size_jitter / 100
    right_overhangs = []
    left_bearings = []
    for character in characters:
        bounds = metrics.tightBoundingRect(character)
        center = metrics.boundingRect(character).center().x()
        advance = metrics.horizontalAdvance(character)
        for scale in (scale_min, scale_max):
            right_overhangs.append(center + (bounds.right() - center) * scale - advance)
            left_bearings.append(center + (bounds.left() - center) * scale)
    em = point_size * 96 / 72
    stroke_margin = 2 * em * stroke_jitter / 100
    return max(0, max(right_overhangs) - min(left_bearings) + 2 * jitter_x + stroke_margin + 0.5)


def _space_wujia_runs(document, font, config):
    # Qt applies letter spacing after a character. Include the character before
    # each run so that dates and mixed Chinese/Latin text have a gap on both sides.
    runs = QRegularExpression(r"[^\r\n]?[A-Za-z0-9]+").globalMatch(document.toPlainText())
    if not runs.hasNext():
        return
    minimum = _minimum_latin_spacing(
        font.family(),
        config.font_size,
        config.font_weight,
        config.size_jitter,
        config.jitter_x,
        config.stroke_jitter,
    )
    if font.letterSpacing() >= minimum:
        return
    spacing = QTextCharFormat()
    spacing.setFontLetterSpacingType(QFont.SpacingType.AbsoluteSpacing)
    spacing.setFontLetterSpacing(minimum)
    cursor = QTextCursor(document)
    cursor.beginEditBlock()
    while runs.hasNext():
        match = runs.next()
        cursor.setPosition(match.capturedStart())
        cursor.setPosition(match.capturedEnd(), QTextCursor.MoveMode.KeepAnchor)
        cursor.mergeCharFormat(spacing)
    cursor.endEditBlock()


def _document(config):
    font = QFont(_font_family(config.font_path))
    font.setPointSize(config.font_size)
    font.setWeight(QFont.Weight(config.font_weight))
    font.setLetterSpacing(
        QFont.SpacingType.AbsoluteSpacing, config.font_spacing * config.font_size * 96 / 72
    )
    document = QTextDocument()
    document.setDocumentMargin(0)
    document.setDefaultFont(font)
    option = document.defaultTextOption()
    option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    document.setDefaultTextOption(option)
    document.setPlainText(config.text)
    cursor = QTextCursor(document)
    cursor.select(QTextCursor.SelectionType.Document)
    block = QTextBlockFormat()
    block.setLineHeight(
        config.line_spacing * 100, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value
    )
    cursor.mergeBlockFormat(block)
    character = cursor.charFormat()
    character.setForeground(QColor(config.font_color))
    cursor.mergeCharFormat(character)
    if font.family().casefold() in {"wujiarui", "钟齐吴嘉睿手写字"}:
        _space_wujia_runs(document, font, config)
    document.setTextWidth(config.rect_width)
    return document


def _vary_outline(path, em, strength, rng):
    """Move nearby Bézier points together, keeping shared contour endpoints closed."""
    amplitude = em * strength / 100
    grid = [
        (rng.uniform(-amplitude, amplitude), rng.uniform(-amplitude, amplitude)) for _ in range(16)
    ]
    bounds = path.controlPointRect()
    # A minimum span keeps narrow strokes and punctuation from folding over.
    span = max(em, bounds.width(), bounds.height())
    cx, cy = bounds.center().x(), bounds.center().y()
    step = 3 / span
    path.setFillRule(Qt.FillRule.WindingFill)
    for index in range(path.elementCount()):
        point = path.elementAt(index)
        x = (point.x - cx) * step + 1.5
        y = (point.y - cy) * step + 1.5
        col, row = min(int(x), 2), min(int(y), 2)
        u, v = x - col, y - row
        cell = row * 4 + col
        a, b = grid[cell], grid[cell + 1]
        c, d = grid[cell + 4], grid[cell + 5]
        dx = (1 - v) * ((1 - u) * a[0] + u * b[0]) + v * ((1 - u) * c[0] + u * d[0])
        dy = (1 - v) * ((1 - u) * a[1] + u * b[1]) + v * ((1 - u) * c[1] + u * d[1])
        path.setElementPositionAt(index, point.x + dx, point.y + dy)


@dataclass
class TextHit:
    """Source cursor positions in UTF-16 and visible bounds in paper pixels."""

    start: int
    end: int
    line: int
    bounds: QRectF


def _draw_run(painter, run, origin, block_start, config, visible, boxes):
    font = run.rawFont()
    single = QGlyphRun()
    single.setRawFont(font)
    single.setPositions([QPointF()])
    ink = painter.pen().brush() if painter is not None else None
    for glyph, position, index in zip(run.glyphIndexes(), run.positions(), run.stringIndexes()):
        anchor = origin + position
        if not visible.contains(anchor):
            continue
        bounds = font.boundingRect(glyph)
        if painter is None:
            boxes[index] = boxes.get(index, QRectF()).united(bounds.translated(anchor))
            continue
        # Qt reports UTF-16 cluster offsets. Repeated letters get distinct seeds,
        # combining marks share their base's variation, and wrapping stays stable.
        rng = random.Random((config.seed << 32) | (block_start + index))
        scale = 1 + rng.uniform(-1, 1) * config.size_jitter / 100
        dx = rng.uniform(-1, 1) * config.jitter_x
        dy = rng.uniform(-1, 1) * config.jitter_y
        center = bounds.center()
        painter.save()
        position = anchor + QPointF(dx, dy) + center * (1 - scale)
        painter.translate(position)
        painter.scale(scale, scale)
        outline = font.pathForGlyph(glyph) if config.stroke_jitter else None
        if outline is not None and not outline.isEmpty():
            _vary_outline(outline, font.pixelSize(), config.stroke_jitter, rng)
            painter.fillPath(outline, ink)
            if boxes is not None:
                bounds = outline.boundingRect()
        else:
            # Also covers fonts with bitmap-only glyphs.
            single.setGlyphIndexes([glyph])
            painter.drawGlyphRun(QPointF(), single)
        painter.restore()
        if boxes is not None:
            rect = QRectF(position + bounds.topLeft() * scale, bounds.size() * scale)
            boxes[index] = boxes.get(index, QRectF()).united(rect)


def _layout_runs(painter, document, config, clip, hits):
    """Use the same glyph positions for drawing and preview hit testing."""
    if painter is not None:
        painter.setPen(QColor(config.font_color))
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    retrieve = QTextLayout.GlyphRunRetrievalFlag.RetrieveAll
    margin = 2 * config.font_size * 96 / 72 + max(config.jitter_x, config.jitter_y)
    visible = clip.adjusted(-margin, -margin, margin, margin)
    block = document.begin()
    while block.isValid():
        bounds = document.documentLayout().blockBoundingRect(block)
        if bounds.top() > visible.bottom():
            break
        if bounds.bottom() >= visible.top():
            layout = block.layout()
            origin = layout.position()
            if hits is not None:
                finder = QTextBoundaryFinder(
                    QTextBoundaryFinder.BoundaryType.Grapheme, block.text()
                )
                offset = QPointF(config.x + config.offset_x, config.y + config.offset_y)
            for i in range(layout.lineCount()):
                line = layout.lineAt(i)
                baseline = origin.y() + line.y() + line.ascent()
                if baseline > visible.bottom():
                    return
                if baseline < visible.top():
                    continue
                boxes = {} if hits is not None else None
                for run in line.glyphRuns(line.textStart(), line.textLength(), retrieve):
                    _draw_run(painter, run, origin, block.position(), config, visible, boxes)
                if boxes:
                    line_start = block.position() + line.textStart()
                    for index, box in sorted(boxes.items()):
                        rect = box.intersected(clip)
                        if rect.isEmpty():
                            continue
                        finder.setPosition(index)
                        if not finder.isAtBoundary():
                            finder.toPreviousBoundary()
                        start = block.position() + finder.position()
                        end = block.position() + finder.toNextBoundary()
                        if end <= start:
                            continue
                        if hits and hits[-1].start == start:
                            hits[-1].bounds = hits[-1].bounds.united(rect.translated(offset))
                        else:
                            hits.append(TextHit(start, end, line_start, rect.translated(offset)))
        block = block.next()


def render_image(config, *, hits=None):
    """Render literal text clipped to its rectangle, retaining the background size."""
    _validate(config)
    image, _ = background_page(config)
    image.setDotsPerMeterX(3780)
    image.setDotsPerMeterY(3780)
    document = _document(config)
    document.documentLayout().setPaintDevice(image)
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.translate(config.x, config.y)
        clip = QRectF(0, 0, config.rect_width, config.rect_height)
        painter.setClipRect(clip)
        painter.translate(config.offset_x, config.offset_y)
        clip.translate(-config.offset_x, -config.offset_y)
        varied = config.size_jitter or config.jitter_x or config.jitter_y or config.stroke_jitter
        if not varied:
            document.drawContents(painter, clip)
        if hits is not None:
            hits.clear()
        if varied or hits is not None:
            page = QRectF(image.rect()).translated(
                -config.x - config.offset_x, -config.y - config.offset_y
            )
            visible = clip.intersected(page)
            if not visible.isEmpty():
                _layout_runs(painter if varied else None, document, config, visible, hits)
    finally:
        painter.end()
    return image


def save_image(image, path, overwrite=False):
    """Save through QSaveFile so a failed encode never replaces the old image."""
    path = Path(path).expanduser().resolve()
    extension = path.suffix.lower().lstrip(".")
    image_format = "jpeg" if extension == "jpg" else extension
    supported = {bytes(item).decode().lower() for item in QImageWriter.supportedImageFormats()}
    if image_format not in {"png", "jpeg", "webp"} or image_format not in supported:
        raise ValueError("Use an available PNG, JPG/JPEG or WebP image format")
    if image.isNull():
        raise ValueError("Cannot save an empty image")
    if path.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    output = QSaveFile(str(path))
    if not output.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(output.errorString())
    if not image.save(output, image_format.upper()):
        output.cancelWriting()
        raise OSError(f"Cannot encode image: {path}")
    if not output.commit():
        raise OSError(output.errorString())
    return path


def load_preset(path):
    path = Path(path).expanduser().resolve()
    if path.stat().st_size > 2_000_000:
        raise ValueError("Preset is too large")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Preset must be a JSON object")
    unknown = set(data) - {field.name for field in fields(RenderConfig)}
    if unknown:
        raise ValueError(f"Unknown preset fields: {', '.join(sorted(unknown))}")
    for name in ("bg_path", "font_path"):
        if name in data:
            if not isinstance(data[name], str) or not data[name]:
                raise ValueError(f"{name} must be a nonempty path")
            asset = Path(data[name]).expanduser()
            data[name] = str((asset if asset.is_absolute() else path.parent / asset).resolve())
    config = RenderConfig(**data)
    _validate(config)
    return config


def save_preset(config, path):
    _validate(config)
    path = Path(path).expanduser().resolve()
    data = asdict(config)
    for name in ("bg_path", "font_path"):
        asset = Path(data[name]).expanduser().resolve()
        try:
            data[name] = os.path.relpath(asset, path.parent)
        except ValueError:  # Different Windows drives cannot have a relative path.
            data[name] = str(asset)
    content = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    output = QSaveFile(str(path))
    if not output.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(output.errorString())
    if output.write(content) != len(content):
        output.cancelWriting()
        raise OSError(f"Cannot write preset: {path}")
    if not output.commit():
        raise OSError(output.errorString())
    return path


def list_assets():
    return {
        "fonts": [
            str(path)
            for path in sorted(resource_path("fonts").iterdir())
            if path.suffix.lower() in {".ttf", ".otf"} and path.is_file()
        ],
        "backgrounds": [
            str(path)
            for path in sorted(resource_path("bgs").iterdir())
            if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"} and path.is_file()
        ],
    }
