"""Desktop editor; rendering and file formats are shared with CLI and MCP."""

import sys
from dataclasses import replace
from pathlib import Path

from PyQt6.QtCore import QPoint, QRectF, QSignalBlocker, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QIcon,
    QImage,
    QKeySequence,
    QPainter,
    QPen,
    QPixmap,
    QShortcut,
    QTextCursor,
)
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QColorDialog,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGraphicsDropShadowEffect,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsTextItem,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from rendering import (
    MAX_DIMENSION,
    MAX_PIXELS,
    MAX_TEXT_LENGTH,
    RenderConfig,
    background_page,
    list_assets,
    load_preset,
    render_image,
    resource_path,
    save_image,
    save_preset,
)
from ui_style import apply_theme

IMAGE_FILTER = "背景图片或 PDF (*.png *.jpg *.jpeg *.webp *.bmp *.pdf)"
SAVE_FILTER = "PNG (*.png);;JPEG (*.jpg);;WebP (*.webp)"
SAMPLE_TEXT = "把一颗星，藏进字里行间。\n\n愿每一句未曾说出口的话，\n都能在纸上，找到温柔的回响。"


def choose_save_path(parent, title, suggested, filters):
    path, selected = QFileDialog.getSaveFileName(parent, title, suggested, filters)
    if path and not Path(path).suffix:
        suffix = {"JPEG (*.jpg)": ".jpg", "WebP (*.webp)": ".webp", "JSON (*.json)": ".json"}
        path += suffix.get(selected, ".png")
        # The native dialog only confirmed the name before we added its extension.
        if (
            Path(path).exists()
            and QMessageBox.question(
                parent,
                "覆盖文件",
                f"{path} 已存在，是否覆盖？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return ""
    return path


class ImageCreator(QDialog):
    created = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("创建纯色背景")
        self.color = QColor("white")
        layout = QFormLayout(self)
        self.width_input = QSpinBox()
        self.height_input = QSpinBox()
        for control, value in ((self.width_input, 724), (self.height_input, 1024)):
            control.setRange(1, MAX_DIMENSION)
            control.setValue(value)
            control.setSuffix(" px")
        self.alpha = QSpinBox()
        self.alpha.setRange(0, 255)
        self.alpha.setValue(255)
        self.color_button = QPushButton("选择颜色：#ffffff")
        self.color_button.clicked.connect(self.choose_color)
        layout.addRow("宽度", self.width_input)
        layout.addRow("高度", self.height_input)
        layout.addRow("不透明度", self.alpha)
        layout.addRow(self.color_button)
        create = QPushButton("保存并使用")
        create.clicked.connect(self.create_image)
        layout.addRow(create)

    def choose_color(self):
        color = QColorDialog.getColor(self.color, self)
        if color.isValid():
            self.color = color
            self.color_button.setText(f"选择颜色：{color.name()}")

    def create_image(self):
        width, height = self.width_input.value(), self.height_input.value()
        if width * height > MAX_PIXELS:
            QMessageBox.warning(self, "图片过大", f"像素总数不能超过 {MAX_PIXELS:,}。")
            return
        path = choose_save_path(self, "保存背景", "background.png", "PNG (*.png)")
        if not path:
            return
        self.color.setAlpha(self.alpha.value())
        image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(self.color)
        try:
            saved = save_image(image, path, overwrite=True)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "保存失败", str(exc))
            return
        self.created.emit(str(saved))
        self.accept()


class GraphicsView(QGraphicsView):
    zoom_changed = pyqtSignal(float)
    selection_ready = pyqtSignal(list)
    move_text = pyqtSignal(int, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.page = self.scene().addPixmap(QPixmap())
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(22)
        shadow.setOffset(0, 3)
        shadow.setColor(QColor(46, 35, 68, 35))
        self.page.setGraphicsEffect(shadow)
        self.setBackgroundBrush(QColor("#eeedf3"))
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setRenderHints(
            QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform
        )
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.origin = None
        self.drawing_rect = None
        self.hits = []
        self.selected = []
        self.selection_start = None
        self.drag_offset = None
        self.marquee = QRectF()
        self.move_mode = False
        self.space_down = False
        self.auto_fit = True
        self.region = self.scene().addRect(QRectF())
        pen = QPen(QColor("#9679d0"), 1, Qt.PenStyle.DashLine)
        pen.setCosmetic(True)
        self.region.setPen(pen)
        self.region.setZValue(2)
        self.region.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.region.hide()

    def set_image(self, image, hits):
        self.clear_selection()
        self.hits = hits
        self.page.setPixmap(QPixmap.fromImage(image))
        self.setSceneRect(QRectF(image.rect()))

    def invalidate_hits(self):
        self.hits = []
        self.clear_selection()

    def clear_selection(self):
        self.selection_start = self.drag_offset = None
        self.selected = []
        self.marquee = QRectF()
        self.viewport().update()

    def set_move_mode(self, enabled):
        self.move_mode = enabled
        self.update_cursor()

    def update_cursor(self):
        hand = self.move_mode or self.space_down
        self.viewport().setCursor(
            Qt.CursorShape.OpenHandCursor if hand else Qt.CursorShape.CrossCursor
        )

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.clear_selection()
        elif event.key() == Qt.Key.Key_Space:
            self.space_down = True
            self.update_cursor()
        else:
            super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self.space_down = False
            self.update_cursor()
        else:
            super().keyReleaseEvent(event)

    def focusOutEvent(self, event):
        self.space_down = False
        if self.selection_start is not None or self.drag_offset is not None:
            self.clear_selection()
        self.update_cursor()
        super().focusOutEvent(event)

    def select_to(self, point):
        zoom = self.transform().m11()
        delta = point - self.selection_start
        tolerance = 3 / zoom
        if delta.x() ** 2 + delta.y() ** 2 < tolerance**2:
            self.marquee = QRectF()

            def distance(hit):
                box = hit.bounds
                dx = max(box.left() - point.x(), point.x() - box.right(), 0)
                dy = max(box.top() - point.y(), point.y() - box.bottom(), 0)
                center = box.center() - point
                return dx**2 + dy**2, center.x() ** 2 + center.y() ** 2

            nearest = min(self.hits, key=distance, default=None)
            self.selected = [nearest] if nearest and distance(nearest)[0] <= tolerance**2 else []
        else:
            self.marquee = QRectF(self.selection_start, point).normalized()
            pad = 0.5 / zoom
            area = self.marquee.adjusted(-pad, -pad, pad, pad)
            self.selected = [hit for hit in self.hits if area.intersects(hit.bounds)]
        self.viewport().update()

    def drawForeground(self, painter, rect):
        super().drawForeground(painter, rect)
        if self.marquee.isNull() and not self.selected:
            return
        pen = QPen(QColor("#7653bf"), 1)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.setBrush(QColor(118, 83, 191, 24))
        if not self.marquee.isNull():
            painter.drawRect(self.marquee)
        painter.setBrush(QColor(118, 83, 191, 66))
        pad = 1.5 / self.transform().m11()
        for hit in self.selected:
            painter.drawRect(hit.bounds.adjusted(-pad, -pad, pad, pad))

    def fit_page(self):
        if not self.page.pixmap().isNull():
            self.auto_fit = True
            self.fitInView(self.page, Qt.AspectRatioMode.KeepAspectRatio)
            self.scale(0.94, 0.94)
            self.zoom_changed.emit(self.transform().m11())

    def set_zoom(self, value):
        self.auto_fit = False
        value = max(0.05, min(value, 16))
        self.scale(value / self.transform().m11(), value / self.transform().m11())
        self.zoom_changed.emit(self.transform().m11())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.auto_fit:
            self.fit_page()

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.pixelDelta().y() or event.angleDelta().y()
            if delta:
                self.set_zoom(self.transform().m11() * 1.2 ** (max(-240, min(delta, 240)) / 120))
            event.accept()
        else:
            super().wheelEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and not self.space_down:
            point = self.mapToScene(event.pos())
            move = self.move_mode or event.modifiers() & Qt.KeyboardModifier.AltModifier
            if move and self.region.rect().contains(point) and self.sceneRect().contains(point):
                self.drag_offset = point - self.region.rect().topLeft()
                event.accept()
                return
            if not move and self.hits and self.sceneRect().contains(point):
                self.selection_start = point
                self.select_to(point)
                event.accept()
                return
        if event.button() == Qt.MouseButton.RightButton:
            self.origin = self.mapToScene(event.pos())
            self.drawing_rect = self.scene().addRect(QRectF(self.origin, self.origin))
            self.drawing_rect.setZValue(1)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.selection_start is not None:
            self.select_to(self.mapToScene(event.pos()))
        elif self.drag_offset is not None:
            self.marquee = self.region.rect()
            self.marquee.moveTopLeft(self.mapToScene(event.pos()) - self.drag_offset)
            self.viewport().update()
        elif self.origin is not None and self.drawing_rect is not None:
            self.drawing_rect.setRect(
                QRectF(self.origin, self.mapToScene(event.pos())).normalized()
            )
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self.drag_offset is not None:
                position = self.mapToScene(event.pos()) - self.drag_offset
                self.clear_selection()
                self.move_text.emit(round(position.x()), round(position.y()))
                return
            if self.selection_start is not None:
                self.select_to(self.mapToScene(event.pos()))
                self.selection_start = None
                self.marquee = QRectF()
                if self.selected:
                    self.selection_ready.emit(self.selected)
                self.clear_selection()
                return
        if event.button() == Qt.MouseButton.RightButton and self.drawing_rect is not None:
            rect = QRectF(self.origin, self.mapToScene(event.pos())).normalized()
            self.drawing_rect.setRect(rect)
            label = QGraphicsTextItem(
                f"({rect.x():.0f}, {rect.y():.0f}) · {rect.width():.0f} × {rect.height():.0f}",
                self.drawing_rect,
            )
            label.setDefaultTextColor(QColor("#c0392b"))
            label.setPos(rect.topLeft())
            self.origin = self.drawing_rect = None
            event.accept()
        else:
            super().mouseReleaseEvent(event)
            self.update_cursor()

    def mouseDoubleClickEvent(self, event):
        item = self.itemAt(event.pos())
        if isinstance(item, QGraphicsTextItem):
            item = item.parentItem()
        if isinstance(item, QGraphicsRectItem) and item is not self.region:
            self.scene().removeItem(item)
            if item is self.drawing_rect:
                self.origin = self.drawing_rect = None
        else:
            super().mouseDoubleClickEvent(event)


class DecimalSpinBox(QDoubleSpinBox):
    def textFromValue(self, value):
        text = super().textFromValue(value)
        separator = self.locale().decimalPoint()
        return (
            text.rstrip(self.locale().zeroDigit()).rstrip(separator) if separator in text else text
        )


class HandFontWindow(QMainWindow):
    VARIATION = {"size_jitter": 6, "jitter_x": 1, "jitter_y": 2, "stroke_jitter": 3}

    def __init__(self):
        super().__init__()
        apply_theme(QApplication.instance())
        self.setWindowTitle("千笔 · 手写图片生成器")
        self.setWindowIcon(QIcon(str(resource_path("logo.png"))))
        self.setMinimumSize(840, 560)
        screen = self.screen().availableGeometry()
        self.resize(min(1280, screen.width() - 48), min(880, screen.height() - 80))
        self.config = RenderConfig(text=SAMPLE_TEXT)
        self.night_mode = False
        self._loading = True
        self.image = None
        self.render_timer = QTimer(self)
        self.render_timer.setSingleShot(True)
        self.render_timer.setInterval(120)
        self.render_timer.timeout.connect(self.update_preview)
        self.view = GraphicsView(self)
        self.view.selection_ready.connect(self.edit_selection)
        self.view.move_text.connect(self.move_text)
        self.controls = {}
        self.sliders = {}
        self.assets = list_assets()

        body = QWidget()
        body.setObjectName("workspace")
        root = QVBoxLayout(body)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        header = QFrame()
        header.setObjectName("header")
        bar = QHBoxLayout(header)
        bar.setContentsMargins(24, 16, 24, 16)
        mark = QLabel()
        mark.setPixmap(self.windowIcon().pixmap(QSize(44, 44), self.devicePixelRatioF()))
        bar.addWidget(mark)
        brand = QVBoxLayout()
        brand.setSpacing(0)
        brand.addWidget(self.label("千笔", "brand"))
        brand.addWidget(self.label("一字千面，笔笔不同。", "eyebrow"))
        bar.addLayout(brand)
        bar.addStretch()
        self.theme_button = self.button("夜间模式", None)
        self.theme_button.setCheckable(True)
        self.theme_button.setAccessibleName("切换夜间模式")
        self.theme_button.toggled.connect(self.set_night_mode)
        bar.addWidget(self.theme_button)
        bar.addWidget(self.button("关于千笔", self.show_about))
        self.open_button = self.button("打开预设", self.open_preset)
        self.save_button = self.button("保存预设", self.write_preset)
        self.export_button = self.button("导出图片", self.export_image)
        self.export_button.setObjectName("primary")
        for button in (self.open_button, self.save_button, self.export_button):
            bar.addWidget(button)
        root.addWidget(header)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(14)
        inspector = QFrame()
        inspector.setObjectName("inspector")
        inspector.setMinimumWidth(320)
        inspector.setMaximumWidth(440)
        inspector_layout = QVBoxLayout(inspector)
        inspector_layout.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        inspector_layout.addWidget(self.tabs)
        self.splitter.addWidget(inspector)

        content = self.tab_page("内容")
        introduction = self.label("把想说的话，写成一页有温度的纸笺。", "hint")
        introduction.setWordWrap(True)
        content.addWidget(introduction)
        heading = QHBoxLayout()
        heading.addWidget(self.label("写下你的文字", "sectionTitle"))
        heading.addStretch()
        self.character_count = self.label("0 字", "count")
        heading.addWidget(self.character_count)
        content.addLayout(heading)
        self.text_edit = QTextEdit()
        self.text_edit.setAcceptRichText(False)
        self.text_edit.setPlaceholderText("写一封信，留一段诗，或记下今晚的星光…")
        self.text_edit.setMinimumHeight(180)
        self.text_edit.setMaximumHeight(280)
        self.text_edit.setAccessibleName("要生成的文字")
        self.text_edit.textChanged.connect(self.schedule_preview)
        self.text_edit.textChanged.connect(self.update_character_count)
        content.addWidget(self.text_edit)
        content.addSpacing(12)
        content.addWidget(self.label("笔迹与墨色", "sectionTitle"))
        content.addWidget(self.label("选择一种喜欢的手写风格", "hint"))
        font_row = QHBoxLayout()
        self.font_combo = QComboBox()
        self.font_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.font_combo.setMinimumContentsLength(10)
        self.font_combo.setAccessibleName("手写字体")
        for path in self.assets["fonts"]:
            self.font_combo.addItem(Path(path).stem, path)
        self.font_combo.currentIndexChanged.connect(self.schedule_preview)
        font_row.addWidget(self.font_combo, 1)
        font_row.addWidget(self.button("导入…", self.choose_font))
        content.addLayout(font_row)
        type_form = QFormLayout()
        type_form.setSpacing(12)
        self.add_control(type_form, "font_size", "字号 · pt", 1, 200, 1)
        self.add_control(type_form, "font_weight", "字重", 100, 900, 100)
        content.addLayout(type_form)
        ink = QHBoxLayout()
        self.color_swatch = QLabel()
        self.color_swatch.setFixedSize(24, 24)
        ink.addWidget(self.color_swatch)
        self.color_button = self.button("", self.choose_color)
        self.color_button.setAccessibleName("选择文字颜色")
        ink.addWidget(self.color_button, 1)
        content.addLayout(ink)
        content.addStretch()
        content.addWidget(self.label("一页纸笺，收藏日常的微光。", "hint"))

        layout_page = self.tab_page("排版")
        layout_page.addWidget(self.label("文字区域", "sectionTitle"))
        layout_page.addWidget(self.label("以纸张左上角为起点，单位为像素", "hint"))
        region_form = QFormLayout()
        region_form.setSpacing(14)
        for key, label, minimum in (
            ("x", "左边距", 0),
            ("y", "上边距", 0),
            ("rect_width", "区域宽度", 1),
            ("rect_height", "区域高度", 1),
        ):
            self.add_control(region_form, key, label, minimum, MAX_DIMENSION, 1)
        layout_page.addLayout(region_form)
        layout_page.addSpacing(20)
        layout_page.addWidget(self.label("书写节奏", "sectionTitle"))
        spacing_form = QFormLayout()
        spacing_form.setSpacing(14)
        self.add_control(spacing_form, "font_spacing", "附加字距 · em", -1.0, 2.0, 0.05)
        self.add_control(spacing_form, "line_spacing", "行距 · 倍数", 0.1, 5.0, 0.05)
        layout_page.addLayout(spacing_form)
        layout_page.addSpacing(18)
        layout_page.addWidget(self.label("框内文字偏移", "sectionTitle"))
        offset_form = QFormLayout()
        offset_form.setSpacing(10)
        self.add_control(
            offset_form,
            "offset_x",
            "水平 · px",
            -MAX_DIMENSION,
            MAX_DIMENSION,
            1,
            with_slider=False,
        )
        self.add_control(
            offset_form,
            "offset_y",
            "垂直 · px",
            -MAX_DIMENSION,
            MAX_DIMENSION,
            1,
            with_slider=False,
        )
        layout_page.addLayout(offset_form)
        layout_page.addSpacing(12)
        note = self.label(
            "打开画布上的「文字边界」，可查看排版范围。超出区域的文字会裁切。", "hint"
        )
        note.setWordWrap(True)
        layout_page.addWidget(note)
        layout_page.addStretch()

        paper_page = self.tab_page("纸张")
        paper_page.addWidget(self.label("为文字选一张纸", "sectionTitle"))
        self.paper_combo = QComboBox()
        self.paper_combo.setAccessibleName("背景纸张")
        self.paper_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.paper_combo.setMinimumContentsLength(10)
        for path in self.assets["backgrounds"]:
            self.paper_combo.addItem(Path(path).stem, path)
        self.paper_combo.currentIndexChanged.connect(self.choose_builtin_background)
        paper_page.addWidget(self.paper_combo)
        paper_page.addWidget(self.button("导入背景图片或 PDF…", self.choose_background))
        self.pdf_navigation = QWidget()
        pdf_controls = QHBoxLayout(self.pdf_navigation)
        pdf_controls.setContentsMargins(0, 0, 0, 0)
        self.pdf_previous = self.button("上一页", self.previous_pdf_page)
        self.pdf_page_spin = QSpinBox()
        self.pdf_page_spin.setRange(1, 1)
        self.pdf_page_spin.setKeyboardTracking(False)
        self.pdf_page_spin.setAccessibleName("PDF 背景页码")
        self.pdf_page_spin.valueChanged.connect(self.schedule_preview)
        self.pdf_page_count = self.label("/ 1 页", "hint")
        self.pdf_next = self.button("下一页", self.next_pdf_page)
        pdf_controls.addWidget(self.pdf_previous)
        pdf_controls.addWidget(self.pdf_page_spin)
        pdf_controls.addWidget(self.pdf_page_count)
        pdf_controls.addWidget(self.pdf_next)
        paper_page.addWidget(self.pdf_navigation)
        self.pdf_navigation.hide()
        self.controls["pdf_page"] = self.pdf_page_spin
        self.paper_thumbnail = self.label("", "paperThumbnail")
        self.paper_thumbnail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.paper_thumbnail.setMinimumHeight(200)
        paper_page.addWidget(self.paper_thumbnail)
        self.background_label = self.label("", "paperName")
        self.background_label.setWordWrap(True)
        paper_page.addWidget(self.background_label)
        paper_page.addWidget(self.button("创建纯色纸张", self.create_background))
        paper_page.addStretch()
        self.paper_note = self.label("导出尺寸与背景原图保持一致。", "hint")
        self.paper_note.setWordWrap(True)
        paper_page.addWidget(self.paper_note)
        self.paper_cache_key = None

        handwriting = self.tab_page("笔迹")
        handwriting.addWidget(self.label("逐字变化", "sectionTitle"))
        variation_actions = QHBoxLayout()
        variation_actions.addWidget(self.button("自然笔迹", self.use_natural_variation))
        self.reroll_button = self.button("换一组", self.change_variation_seed)
        variation_actions.addWidget(self.reroll_button)
        variation_actions.addWidget(self.button("重置", self.reset_variation))
        handwriting.addLayout(variation_actions)
        variation_form = QFormLayout()
        variation_form.setSpacing(10)
        self.add_control(variation_form, "size_jitter", "随机字号 · %", 0, 30, 1)
        self.add_control(variation_form, "jitter_x", "横向随机 · px", 0, 50, 1)
        self.add_control(variation_form, "jitter_y", "纵向随机 · px", 0, 50, 1)
        self.add_control(variation_form, "stroke_jitter", "笔画偏移 · %", 0, 10, 1)
        handwriting.addLayout(variation_form)
        stroke_note = self.label("笔画偏移能让同一个字的写法略有不同。", "hint")
        stroke_note.setWordWrap(True)
        handwriting.addWidget(stroke_note)
        seed_form = QFormLayout()
        self.add_control(seed_form, "seed", "随机种子", 0, 2_147_483_647, 1, with_slider=False)
        handwriting.addLayout(seed_form)
        seed_note = self.label("保存预设可保留这组笔迹。", "hint")
        seed_note.setWordWrap(True)
        handwriting.addWidget(seed_note)
        handwriting.addStretch()
        for key in self.VARIATION:
            self.controls[key].valueChanged.connect(self.update_reroll_button)
        self.update_reroll_button()

        preview = QFrame()
        preview.setObjectName("preview")
        preview.setMinimumWidth(420)
        canvas = QVBoxLayout(preview)
        canvas.setContentsMargins(14, 14, 14, 12)
        canvas.setSpacing(12)
        preview_title = QHBoxLayout()
        preview_title.addWidget(self.label("画布预览", "sectionTitle"))
        modes = QButtonGroup(self)
        self.select_button = self.button("选字", None, "单击选字，拖动框选")
        self.move_button = self.button("移动", None, "拖动文字区域，或按住 Alt 拖动")
        for button in (self.select_button, self.move_button):
            button.setCheckable(True)
            modes.addButton(button)
            preview_title.addWidget(button)
        self.move_button.toggled.connect(self.view.set_move_mode)
        self.select_button.setChecked(True)
        self.view.update_cursor()
        preview_title.addStretch()
        self.canvas_size = self.label("", "badge")
        preview_title.addWidget(self.canvas_size)
        canvas.addLayout(preview_title)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(6)
        self.boundary_button = self.button("文字边界", None)
        self.boundary_button.setCheckable(True)
        self.boundary_button.toggled.connect(self.view.region.setVisible)
        toolbar.addWidget(self.boundary_button)
        toolbar.addStretch()
        toolbar.addWidget(
            self.button(
                "−", lambda: self.view.set_zoom(self.view.transform().m11() / 1.2), "缩小画布"
            )
        )
        self.zoom_label = self.label("100%")
        self.zoom_label.setMinimumWidth(44)
        self.zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.view.zoom_changed.connect(lambda zoom: self.zoom_label.setText(f"{zoom:.0%}"))
        toolbar.addWidget(self.zoom_label)
        toolbar.addWidget(
            self.button(
                "+", lambda: self.view.set_zoom(self.view.transform().m11() * 1.2), "放大画布"
            )
        )
        toolbar.addWidget(self.button("1:1", lambda: self.view.set_zoom(1), "100% 画布缩放"))
        toolbar.addWidget(self.button("适应", self.view.fit_page, "让整张纸适应窗口"))
        canvas.addLayout(toolbar)
        canvas.addWidget(self.view, 1)
        modifier = "⌘" if sys.platform == "darwin" else "Ctrl"
        guide = self.label(
            f"单击选字，拖动框选  ·  空格 + 拖动平移  ·  {modifier} + 滚轮缩放  ·  右键拖动测量",
            "hint",
        )
        guide.setWordWrap(True)
        canvas.addWidget(guide)
        self.splitter.addWidget(preview)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([350, 830])
        workspace = QVBoxLayout()
        workspace.setContentsMargins(20, 18, 20, 8)
        workspace.addWidget(self.splitter)
        root.addLayout(workspace, 1)
        self.setCentralWidget(body)
        self.shortcuts = []
        for key, callback, button in (
            (QKeySequence.StandardKey.Open, self.open_preset, self.open_button),
            (QKeySequence.StandardKey.SaveAs, self.write_preset, self.save_button),
            (QKeySequence.StandardKey.Save, self.export_image, self.export_button),
            (QKeySequence.StandardKey.Close, self.close, None),
        ):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(callback)
            self.shortcuts.append(shortcut)
            if button is not None:
                button.setToolTip(
                    f"{button.text()} · {shortcut.key().toString(QKeySequence.SequenceFormat.NativeText)}"
                )
        self.apply_config(self.config)
        self.update_preview()
        QTimer.singleShot(0, self.view.fit_page)

    def show_about(self):
        QMessageBox.about(
            self,
            "关于千笔",
            "<h2>千笔</h2>"
            "<p>手写图片生成器 · 一字千面，笔笔不同。</p>"
            "<p>把想说的话，写成一页有温度的纸笺。<br>"
            "千笔将文字化作手写模样，陪你写一封信、留一段诗，"
            "也收藏日常里微小而明亮的心事。</p>"
            "<p>挑选笔迹与纸张，调整墨色与留白，实时预览并导出图片；"
            "把喜欢的排版存为预设，留给下一次书写。</p>"
            "<p>文字与图片均在本地处理，离线也能安心书写。</p>",
        )

    @staticmethod
    def label(text, name=""):
        label = QLabel(text)
        label.setObjectName(name)
        return label

    @staticmethod
    def button(text, callback, description=""):
        button = QPushButton(text)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        if callback is not None:
            button.clicked.connect(callback)
        button.setAccessibleName(description or text)
        if description:
            button.setToolTip(description)
        return button

    def tab_page(self, title):
        page = QWidget()
        page.setObjectName("tabPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(18, 20, 18, 20)
        layout.setSpacing(10)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(page)
        self.tabs.addTab(scroll, title)
        return layout

    def add_control(self, form, key, label, low, high, step, with_slider=True):
        decimal = isinstance(step, float)
        spin = DecimalSpinBox() if decimal else QSpinBox()
        if decimal:
            spin.setDecimals(6)
        spin.setRange(low, high)
        spin.setSingleStep(step)
        spin.setAccessibleName(label)
        spin.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        spin.setMinimumWidth(88)
        spin.valueChanged.connect(self.schedule_preview)
        self.controls[key] = spin
        if with_slider and not decimal:
            row = QHBoxLayout()
            slider = QSlider(Qt.Orientation.Horizontal)
            slider.setRange(low, high)
            slider.setSingleStep(step)
            slider.setAccessibleName(label)
            self.sliders[key] = slider
            slider.valueChanged.connect(spin.setValue)

            def sync_slider(value):
                slider.setMaximum(max(slider.maximum(), value))
                slider.setValue(value)

            spin.valueChanged.connect(sync_slider)
            row.addWidget(slider, 1)
            row.addWidget(spin)
            form.addRow(label, row)
        else:
            form.addRow(label, spin)

    def set_night_mode(self, enabled):
        self.night_mode = enabled
        apply_theme(QApplication.instance(), enabled)
        self.theme_button.setText("日间模式" if enabled else "夜间模式")
        self.theme_button.setAccessibleName("切换日间模式" if enabled else "切换夜间模式")
        self.view.setBackgroundBrush(QColor("#191821" if enabled else "#eeedf3"))

    def update_reroll_button(self):
        self.reroll_button.setEnabled(any(self.controls[key].value() for key in self.VARIATION))

    def use_natural_variation(self):
        for key, value in self.VARIATION.items():
            self.controls[key].setValue(value)

    def change_variation_seed(self):
        seed = self.controls["seed"]
        seed.setValue((seed.value() + 1) % (seed.maximum() + 1))

    def reset_variation(self):
        for key in (*self.VARIATION, "seed"):
            self.controls[key].setValue(0)

    def update_character_count(self):
        self.character_count.setText(f"{len(self.text_edit.toPlainText()):,} 字")

    def choose_builtin_background(self):
        if not self._loading and self.paper_combo.currentData():
            self.use_config(
                replace(
                    self.current_config(),
                    bg_path=self.paper_combo.currentData(),
                    pdf_page=1,
                )
            )

    def previous_pdf_page(self):
        self.pdf_page_spin.stepDown()

    def next_pdf_page(self):
        self.pdf_page_spin.stepUp()

    def update_paper(self, config):
        paper, pages = background_page(config)
        key = (paper.cacheKey(), config.pdf_page, self.devicePixelRatioF())
        if key == self.paper_cache_key:
            return
        self.paper_cache_key = key
        with QSignalBlocker(self.pdf_page_spin):
            self.pdf_page_spin.setMaximum(pages)
            self.pdf_page_spin.setValue(config.pdf_page)
        self.pdf_navigation.setVisible(pages > 1)
        self.pdf_page_count.setText(f"/ {pages} 页")
        self.pdf_previous.setEnabled(config.pdf_page > 1)
        self.pdf_next.setEnabled(config.pdf_page < pages)
        self.paper_note.setText(
            "PDF 按 144 DPI 载入，导出当前页。超大页面会等比缩小。"
            if Path(config.bg_path).suffix.lower() == ".pdf"
            else "导出尺寸与背景原图保持一致。"
        )
        ratio = self.devicePixelRatioF()
        thumbnail = paper.scaled(
            QSize(round(220 * ratio), round(200 * ratio)),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        thumbnail.setDevicePixelRatio(ratio)
        self.paper_thumbnail.setPixmap(QPixmap.fromImage(thumbnail))

    def update_ink(self):
        self.color_button.setText(self.config.font_color)
        self.color_swatch.setStyleSheet(
            f"background: {QColor(self.config.font_color).name()}; border: 1px solid #d0cbd8; border-radius: 12px;"
        )

    def apply_config(self, config):
        if Path(config.bg_path).suffix.lower() != ".pdf" and config.pdf_page != 1:
            config = replace(config, pdf_page=1)
        self._loading = True
        self.config = config
        self.background_label.setText(f"背景：{Path(config.bg_path).name}")
        self.background_label.setToolTip(config.bg_path)
        index = self.font_combo.findData(config.font_path)
        if index < 0:
            self.font_combo.addItem(Path(config.font_path).name, config.font_path)
            index = self.font_combo.count() - 1
        self.font_combo.setCurrentIndex(index)
        self.update_ink()
        index = self.paper_combo.findData(config.bg_path)
        if index < 0:
            self.paper_combo.addItem(Path(config.bg_path).stem, config.bg_path)
            index = self.paper_combo.count() - 1
        self.paper_combo.setCurrentIndex(index)
        self.pdf_page_spin.setMaximum(max(self.pdf_page_spin.maximum(), config.pdf_page))
        self.text_edit.setPlainText(config.text)
        for key, control in self.controls.items():
            control.setValue(getattr(config, key))
        self._loading = False
        self.schedule_preview()

    def current_config(self):
        return replace(
            self.config,
            text=self.text_edit.toPlainText(),
            font_path=self.font_combo.currentData() or self.config.font_path,
            **{key: control.value() for key, control in self.controls.items()},
        )

    def move_text(self, x, y):
        self.controls["x"].setValue(x)
        self.controls["y"].setValue(y)
        self.update_preview()

    def edit_selection(self, hits):
        # Both the preview and QTextCursor use UTF-16 offsets. Preserve unselected
        # text between rows even when the source has no explicit line break.
        document = self.text_edit.document()
        cursor = QTextCursor(document)
        ranges = []
        previous_line = None
        for hit in hits:
            if previous_line == hit.line:
                start, end = ranges[-1]
                cursor.setPosition(end)
                cursor.setPosition(hit.start, QTextCursor.MoveMode.KeepAnchor)
                if not cursor.selectedText().strip(" \t　"):
                    ranges[-1] = (start, hit.end)
                    continue
            previous_line = hit.line
            ranges.append((hit.start, hit.end))

        values = []
        for start, end in ranges:
            cursor.setPosition(start)
            cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            values.append(cursor.selectedText())
        replacements = self.ask_replacements(values, len(hits))
        if replacements is None or replacements == values:
            return
        cursor.beginEditBlock()
        for (start, end), replacement in reversed(list(zip(ranges, replacements))):
            cursor.setPosition(start)
            cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            if replacement != cursor.selectedText():
                cursor.insertText(replacement)
        cursor.endEditBlock()
        cursor.clearSelection()
        self.text_edit.setTextCursor(cursor)
        self.text_edit.setFocus()
        self.update_preview()

    def ask_replacements(self, values, count):
        dialog = QDialog(self)
        dialog.setWindowTitle(f"编辑所选文字 · 已选 {count} 字")
        layout = QVBoxLayout(dialog)
        if len(values) > 1:
            layout.addWidget(self.label("每个输入框对应一段选中文字", "hint"))
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        body = QWidget()
        form = QVBoxLayout(body)
        form.setContentsMargins(0, 0, 0, 0)
        fields = []
        remaining = len(self.text_edit.toPlainText()) - sum(map(len, values))
        for value in values:
            field = QTextEdit()
            field.setAcceptRichText(False)
            field.setTabChangesFocus(True)
            field.setAccessibleName(f"所选文字 {len(fields) + 1}")
            field.setPlaceholderText("输入替换内容，留空即删除")
            field.setPlainText(value)
            field.setMinimumHeight(64)
            form.addWidget(field)
            fields.append(field)
        scroll.setWidget(body)
        layout.addWidget(scroll)
        error = self.label("正文最多 10 万字", "hint")
        error.hide()
        layout.addWidget(error)
        actions = QHBoxLayout()
        delete_all = 2
        delete = self.button("删除所选", lambda: dialog.done(delete_all))
        actions.addWidget(delete)
        actions.addStretch()
        actions.addWidget(self.button("取消", dialog.reject))
        apply = self.button("应用", dialog.accept)
        apply.setObjectName("primary")
        apply.setDefault(True)
        actions.addWidget(apply)
        layout.addLayout(actions)
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            shortcut = QShortcut(QKeySequence(Qt.KeyboardModifier.ControlModifier | key), dialog)
            shortcut.activated.connect(apply.click)

        def validate():
            length = remaining + sum(len(field.toPlainText()) for field in fields)
            apply.setEnabled(length <= MAX_TEXT_LENGTH)
            error.setVisible(length > MAX_TEXT_LENGTH)

        for field in fields:
            field.textChanged.connect(validate)
        fields[0].selectAll()
        fields[0].setFocus()
        dialog.resize(332, min(180 + 80 * (len(fields) - 1), self.height() - 160))
        dialog.move(self.mapToGlobal(QPoint(20, (self.height() - dialog.height()) // 2)))
        try:
            result = dialog.exec()
            if result == delete_all:
                return [""] * len(fields)
            if result == QDialog.DialogCode.Accepted:
                return [field.toPlainText() for field in fields]
            return None
        finally:
            dialog.deleteLater()

    def schedule_preview(self, *_):
        if not self._loading:
            self.view.invalidate_hits()
            self.render_timer.start()

    def update_preview(self):
        self.render_timer.stop()
        hits = []
        try:
            config = self.current_config()
            image = render_image(config, hits=hits)
            self.update_paper(config)
        except (OSError, ValueError) as exc:
            self.view.invalidate_hits()
            self.statusBar().showMessage(f"预览失败：{exc}")
            return False
        self.show_preview(config, image, hits)
        return True

    def show_preview(self, config, image, hits):
        resize = self.image is not None and self.image.size() != image.size()
        self.config, self.image = config, image
        self.view.set_image(image, hits)
        if resize and self.view.auto_fit:
            self.view.fit_page()
        self.view.region.setRect(config.x, config.y, config.rect_width, config.rect_height)
        self.canvas_size.setText(f"{image.width()} × {image.height()} px")
        for key, extent in (
            ("x", image.width()),
            ("y", image.height()),
            ("rect_width", image.width()),
            ("rect_height", image.height()),
        ):
            self.sliders[key].setMaximum(max(extent, self.controls[key].value()))
        self.statusBar().showMessage("就绪 · 预览已更新")

    def use_config(self, config):
        hits = []
        try:
            image = render_image(config, hits=hits)
            self.update_paper(config)
        except (OSError, ValueError) as exc:
            with QSignalBlocker(self.paper_combo):
                self.paper_combo.setCurrentIndex(self.paper_combo.findData(self.config.bg_path))
            QMessageBox.warning(self, "无法加载", str(exc))
            return
        self.apply_config(config)
        self.render_timer.stop()
        current = self.current_config()
        if current == config:
            self.show_preview(config, image, hits)
        else:
            self.update_preview()
        self.view.fit_page()

    def choose_background(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择背景", "", IMAGE_FILTER)
        if path:
            self.use_config(replace(self.current_config(), bg_path=path, pdf_page=1))

    def create_background(self):
        dialog = ImageCreator(self)
        dialog.created.connect(
            lambda path: self.use_config(replace(self.current_config(), bg_path=path, pdf_page=1))
        )
        dialog.exec()

    def choose_font(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择字体", "", "字体 (*.ttf *.otf *.ttc)")
        if path:
            self.use_config(replace(self.current_config(), font_path=path))

    def choose_color(self):
        color = QColorDialog.getColor(QColor(self.config.font_color), self)
        if color.isValid():
            self.config = replace(self.current_config(), font_color=color.name())
            self.update_ink()
            self.schedule_preview()

    def open_preset(self):
        path, _ = QFileDialog.getOpenFileName(self, "打开预设", "", "JSON (*.json)")
        if path:
            try:
                self.use_config(load_preset(path))
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, "无法打开预设", str(exc))

    def write_preset(self):
        if not self.update_preview():
            return
        path = choose_save_path(self, "保存预设", "千笔.json", "JSON (*.json)")
        if path:
            try:
                save_preset(self.config, path)
                self.statusBar().showMessage(f"预设已保存：{path}")
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, "无法保存预设", str(exc))

    def export_image(self):
        if not self.update_preview():
            QMessageBox.warning(self, "无法导出", self.statusBar().currentMessage())
            return
        path = choose_save_path(self, "导出图片", "千笔.png", SAVE_FILTER)
        if path:
            try:
                save_image(self.image, path, overwrite=True)
                self.statusBar().showMessage(f"图片已保存：{path}")
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, "导出失败", str(exc))


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setApplicationName("千笔")
    app.setApplicationDisplayName("千笔")
    viewer = HandFontWindow()
    viewer.show()
    sys.exit(app.exec())
