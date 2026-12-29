"""A small, platform-neutral widget theme; retain the OS font and native dialogs."""

from string import Template

from PyQt6.QtGui import QColor, QFontDatabase, QPalette

from rendering import resource_path

# Each pair contains the day and night colors for one UI role.
COLORS = {
    "text": ("#292834", "#e7e5ef"),
    "window": ("#f4f3f7", "#191821"),
    "surface": ("#ffffff", "#252430"),
    "frame": ("#e4e2eb", "#393644"),
    "hint": ("#767181", "#aaa5b8"),
    "eyebrow": ("#827b91", "#a8a2b5"),
    "thumbnail": ("#f1f0f5", "#302e3a"),
    "thumbnail_border": ("#e5e2ec", "#403d4a"),
    "badge": ("#eeeafa", "#39334f"),
    "badge_text": ("#6753ba", "#d9caff"),
    "button_border": ("#ddd9e6", "#45414f"),
    "hover": ("#f2effb", "#383447"),
    "pressed": ("#e9e2fb", "#423b56"),
    "checked": ("#eee8fc", "#39334f"),
    "accent": ("#6045b8", "#d9caff"),
    "disabled": ("#f4f2f7", "#201f28"),
    "disabled_text": ("#aaa4b5", "#777282"),
    "disabled_border": ("#e8e4ed", "#383542"),
    "field": ("#faf9fc", "#211f2a"),
    "field_border": ("#dedbe6", "#45414f"),
    "selection": ("#ded3f7", "#524474"),
    "selected_item": ("#4e368f", "#d4c8fa"),
    "tab": ("#787080", "#aaa5b8"),
    "tab_indicator": ("#7960c7", "#bfa6ff"),
    "tab_hover": ("#f8f6fc", "#302d3a"),
    "track": ("#e7e2f0", "#3d3948"),
    "splitter": ("#e2dcef", "#383542"),
    "status": ("#797280", "#aaa5b8"),
    "tooltip_border": ("#d8d1e6", "#4b4658"),
    "alternate": ("#f7f5fa", "#211f2a"),
}

STYLE = Template("""
QWidget { color: $text; }
QMainWindow, QDialog, QWidget#workspace { background: $window; }
QFrame#header, QFrame#inspector, QFrame#preview { background: $surface; border: 1px solid $frame; border-radius: 12px; }
QFrame#header { border: 0; border-bottom: 1px solid $frame; border-radius: 0; }
QLabel#brand { font-size: 22px; font-weight: 700; }
QLabel#subtitle, QLabel#hint, QLabel#count { color: $hint; }
QLabel#sectionTitle { font-size: 14px; font-weight: 600; }
QLabel#eyebrow { font-size: 11px; color: $eyebrow; }
QLabel#paperName { font-weight: 600; }
QLabel#paperThumbnail { background: $thumbnail; border: 1px solid $thumbnail_border; border-radius: 8px; padding: 12px; }
QLabel#badge { background: $badge; color: $badge_text; border-radius: 7px; padding: 6px 9px; font-size: 11px; }
QPushButton, QToolButton { background: $surface; border: 1px solid $button_border; border-radius: 7px; padding: 7px 11px; min-height: 18px; }
QPushButton:hover, QToolButton:hover { background: $hover; border-color: #b7abdc; }
QPushButton:pressed, QToolButton:pressed { background: $pressed; }
QPushButton:checked, QToolButton:checked { background: $checked; color: $accent; border-color: #b7a4e3; }
QPushButton:focus, QToolButton:focus { border: 2px solid #8b71ce; padding: 6px 10px; }
QPushButton#primary { background: #6550bd; color: #ffffff; border-color: #6550bd; font-weight: 600; padding-left: 22px; padding-right: 22px; }
QPushButton#primary:hover { background: #5640aa; }
QPushButton#primary:pressed { background: #493492; }
QPushButton:disabled, QToolButton:disabled { background: $disabled; color: $disabled_text; border-color: $disabled_border; }
QTextEdit, QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox { background: $field; border: 1px solid $field_border; border-radius: 7px; padding: 7px 9px; min-height: 18px; selection-background-color: $selection; selection-color: $text; }
QTextEdit { padding: 10px; }
QTextEdit:focus, QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus { border-color: #8b71ce; background: $surface; }
QSpinBox, QDoubleSpinBox { padding-right: 20px; }
QComboBox { padding-right: 26px; }
QComboBox::drop-down { border: 0; width: 26px; }
QComboBox::down-arrow, QSpinBox::down-arrow, QDoubleSpinBox::down-arrow { image: url("$down"); width: 12px; height: 12px; }
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow { image: url("$up"); width: 12px; height: 12px; }
QSpinBox::up-button, QDoubleSpinBox::up-button { border: 0; width: 19px; background: transparent; }
QSpinBox::down-button, QDoubleSpinBox::down-button { border: 0; width: 19px; background: transparent; }
QComboBox QAbstractItemView { background: $surface; color: $text; selection-background-color: $checked; selection-color: $selected_item; border: 1px solid $field_border; }
QTabWidget::pane { border: 0; background: $surface; }
QTabBar::tab { color: $tab; background: transparent; border-bottom: 2px solid transparent; padding: 12px 19px; }
QTabBar::tab:selected { color: $accent; border-bottom: 2px solid $tab_indicator; font-weight: 600; }
QTabBar::tab:hover { background: $tab_hover; }
QScrollArea { border: 0; background: transparent; }
QWidget#tabPage { background: $surface; }
QSlider::groove:horizontal { height: 4px; background: $track; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #9c86d3; border-radius: 2px; }
QSlider::handle:horizontal { background: $surface; border: 2px solid #8b71ce; width: 12px; height: 12px; margin: -6px 0; border-radius: 8px; }
QSlider::handle:horizontal:hover { background: $checked; }
QSplitter::handle { background: transparent; }
QSplitter::handle:hover { background: $splitter; }
QStatusBar { background: $window; color: $status; font-size: 11px; }
QStatusBar::item { border: 0; }
QToolTip { background: $surface; color: $text; border: 1px solid $tooltip_border; padding: 5px; }
""")


def apply_theme(app, night=False):
    if not app.property("handwritingTheme"):
        app.setStyle("Fusion")
        font = QFontDatabase.systemFont(QFontDatabase.SystemFont.GeneralFont)
        font.setPixelSize(13)
        app.setFont(font)

    colors = {name: dark if night else light for name, (light, dark) in COLORS.items()}
    palette = QPalette()
    roles = {
        QPalette.ColorRole.Window: "window",
        QPalette.ColorRole.WindowText: "text",
        QPalette.ColorRole.Base: "surface",
        QPalette.ColorRole.AlternateBase: "alternate",
        QPalette.ColorRole.Text: "text",
        QPalette.ColorRole.Button: "surface",
        QPalette.ColorRole.ButtonText: "text",
        QPalette.ColorRole.Highlight: "selection",
        QPalette.ColorRole.HighlightedText: "text",
        QPalette.ColorRole.ToolTipBase: "surface",
        QPalette.ColorRole.ToolTipText: "text",
    }
    for role, name in roles.items():
        palette.setColor(role, QColor(colors[name]))
    palette.setColor(
        QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor(colors["disabled_text"])
    )
    app.setPalette(palette)
    app.setStyleSheet(
        STYLE.substitute(
            colors,
            down=resource_path("icons/chevron-down.svg").as_posix(),
            up=resource_path("icons/chevron-up.svg").as_posix(),
        )
    )
    app.setProperty("handwritingTheme", "night" if night else "light")
