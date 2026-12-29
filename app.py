import sys
from pathlib import Path
ROOT = Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'deps'))
import json
import os
import re
import shutil
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from itertools import islice, takewhile
from xml.etree import ElementTree
from PySide6 import QtCore, QtGui, QtWidgets
import numpy as np
import pyqtgraph as pg
from symbols import Symbols
from svd import SvdDatabase
from reader import MEMORY_DEFAULT_LENGTH, MEMORY_MAX_LENGTH, MEMORY_TIMEOUT, KeilDownloadWatch, MemoryUnavailable, Reader, validate_jlink_dll
from data_service import DataService
from settings_store import PIN_ROLE, SCALE_ROLE, SettingsMixin, apply_scale, load_config_ini, parse_scale, save_config_ini

DEFAULT_ELF = ''
DEFAULT_DLL = r'C:\Program Files\SEGGER\JLink_V978\JLink_x64.dll'
DEFAULT_SVD = ROOT / 'svd' / 'GD32F30x_XD.svd'
ROLE = QtCore.Qt.ItemDataRole.UserRole
MAX_ELF_HISTORY = 5
COLORS = ['#2563eb', '#e87919', '#16a085', '#a855f7', '#e14b6a', '#7b8b23', '#0f9fca', '#8a5c40']
LIVE_WINDOW = 10
RECENT_POINTS = 10_002


def normalize_history_key(path):
    text = str(path).strip()
    return os.path.normcase(os.path.normpath(text)) if text else ''


def curve_points(x, y, limit):
    x, y = np.asarray(x, dtype=float), np.asarray(y)
    if len(x) <= limit:
        return x, y
    # 依采样顺序保留每组的首点、峰谷和末点。
    buckets = max(1, (limit - 4) // 4)
    width = (len(x) + buckets - 1) // buckets
    count = len(x) // width
    grouped = y[:count * width].reshape(count, width)
    starts = np.arange(count) * width
    indices = [0, len(x) - 1]
    tail = y[count * width:]
    if len(tail):
        indices.extend((count * width + tail.argmin(), count * width + tail.argmax()))
    keep = np.unique(np.r_[indices, starts, starts + width - 1,
                           starts + grouped.argmin(axis=1), starts + grouped.argmax(axis=1)])
    return x[keep], y[keep]


def find_keil_executable():
    if sys.platform != 'win32':
        return None
    import winreg

    executable = shutil.which('UV4.exe')
    if executable:
        return Path(executable)
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            try:
                with winreg.OpenKey(hive, r'SOFTWARE\Keil\Products\MDK', 0, winreg.KEY_READ | view) as key:
                    install = Path(os.path.expandvars(winreg.QueryValueEx(key, 'Path')[0]))
            except (OSError, TypeError):
                continue
            for root in (install, install.parent):
                executable = root / 'UV4' / 'UV4.exe'
                if executable.is_file():
                    return executable
    return None


KEIL_PROJECT_DIR = re.compile(r'(?:\d+[._ -]+)?(?:keil\d*|mdk(?:[-_ ]?arm)?\d*|uv[45]|usre|user|projects?|ide)', re.I)
KEIL_BUILD_COUNTS = re.compile(r'(\d+)\s+errors?(?:\(s\))?\s*,\s*(\d+)\s+warnings?(?:\(s\))?', re.I)


def find_keil_project(elf_path):
    firmware = Path(elf_path.strip().strip('"'))
    if firmware.suffix.lower() not in ('.axf', '.elf') or not firmware.is_absolute():
        return None, '', '请填写完整的 AXF / ELF 路径。'
    firmware = firmware.resolve()
    projects = []
    for directory in firmware.parents[:5]:
        if directory == directory.parent:
            break
        nearby = list(directory.glob('*'))
        for child in tuple(nearby):
            if KEIL_PROJECT_DIR.fullmatch(child.name) and child.is_dir():
                nearby.extend(child.glob('*'))
                nearby.extend(child.glob('*/*'))
        projects = [file for file in nearby if file.suffix.lower() in ('.uvprojx', '.uvproj') and file.is_file()]
        if projects:
            break
        if (directory / '.git').exists():
            break
    if not projects:
        return None, '', '未找到附近的 Keil 工程（.uvprojx / .uvproj）。'

    matches = []
    targets = []
    for project in projects:
        try:
            entries = ElementTree.parse(project).findall('./Targets/Target')
        except (ElementTree.ParseError, OSError, ValueError):
            entries = []
        for entry in entries:
            target = (entry.findtext('TargetName') or '').strip()
            if not target:
                continue
            targets.append((project, target))
            options = entry.find('./TargetOption/TargetCommonOption')
            if options is None:
                continue
            name = (options.findtext('OutputName') or '').strip()
            output = (options.findtext('OutputDirectory') or '').strip()
            if name and (options.findtext('CreateExecutable') or '').strip() != '0':
                image = project.parent / output / name
                if image.suffix.lower() not in ('.axf', '.elf'):
                    image = image.with_name(image.name + firmware.suffix)
                if image.resolve() == firmware:
                    matches.append((project, target))
    if len(matches) == 1:
        project, target = matches[0]
        return project, target, ''
    if len(projects) == 1 and len(targets) <= 1:
        return projects[0], targets[0][1] if targets else '', ''
    return None, '', '发现多个 Keil 工程或目标，无法唯一匹配当前 AXF / ELF。'


class NameDelegate(QtWidgets.QStyledItemDelegate):
    pin_width = 23

    def name_option(self, option):
        shifted = QtWidgets.QStyleOptionViewItem(option)
        shifted.rect.adjust(self.pin_width, 0, 0, 0)
        return shifted

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        if index.column() == 0:
            size.setWidth(size.width() + self.pin_width)
        return size

    def paint(self, painter, option, index):
        if index.column() != 0:
            super().paint(painter, option, index)
            return

        shifted = self.name_option(option)
        super().paint(painter, shifted, index)
        scale = index.data(SCALE_ROLE)
        if scale:
            opt = QtWidgets.QStyleOptionViewItem(shifted)
            self.initStyleOption(opt, index)
            text = str(index.data(QtCore.Qt.ItemDataRole.DisplayRole) or '')
            drawn_rect = option.widget.style().subElementRect(
                QtWidgets.QStyle.SubElement.SE_ItemViewItemText, opt, option.widget)
            star_x = min(drawn_rect.left() + opt.fontMetrics.horizontalAdvance(text) + 1,
                         shifted.rect.right() - 10)
            star_y = drawn_rect.top() + 1
            painter.save()
            star_font = QtGui.QFont(opt.font)
            star_font.setBold(True)
            star_font.setPointSize(max(9, star_font.pointSize() + 1))
            painter.setFont(star_font)
            painter.setPen(QtGui.QColor('#2563eb'))
            painter.drawText(QtCore.QRect(int(star_x), int(star_y), 12, 16),
                             QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignTop, '*')
            painter.restore()
        gutter = QtCore.QRect(option.rect)
        gutter.setWidth(self.pin_width)
        background = QtWidgets.QStyleOptionViewItem(option)
        background.rect = gutter
        option.widget.style().drawPrimitive(QtWidgets.QStyle.PrimitiveElement.PE_PanelItemViewItem,
                                            background, painter, option.widget)
        if index.parent().isValid():
            return

        pinned = bool(index.data(PIN_ROLE))
        path = QtGui.QPainterPath()
        path.moveTo(-3, -5)
        path.lineTo(3, -5)
        path.lineTo(2, -1)
        path.lineTo(4, 2)
        path.lineTo(-4, 2)
        path.lineTo(-2, -1)
        path.closeSubpath()
        painter.save()
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.translate(gutter.center())
        painter.rotate(0 if pinned else 35)
        color = QtGui.QColor('#205cc9' if pinned else '#697a91')
        pen = QtGui.QPen(color)
        pen.setWidthF(1.2)
        pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(QtGui.QBrush(color) if pinned else QtGui.QBrush(QtCore.Qt.BrushStyle.NoBrush))
        painter.drawPath(path)
        painter.drawLine(QtCore.QPointF(0, 2), QtCore.QPointF(0, 6))
        painter.restore()

    def editorEvent(self, event, model, option, index):
        if index.column() != 0:
            return super().editorEvent(event, model, option, index)
        mouse_events = (QtCore.QEvent.Type.MouseButtonPress, QtCore.QEvent.Type.MouseButtonRelease,
                        QtCore.QEvent.Type.MouseButtonDblClick)
        if (not index.parent().isValid() and event.type() in mouse_events
                and event.button() == QtCore.Qt.MouseButton.LeftButton
                and option.rect.left() <= event.position().x() < option.rect.left() + self.pin_width):
            if event.type() == QtCore.QEvent.Type.MouseButtonRelease:
                tree = self.parent()
                row = tree.itemFromIndex(index)
                QtCore.QTimer.singleShot(0, tree, lambda: tree.window().toggle_watch_pin(row))
            return True
        return super().editorEvent(event, model, self.name_option(option), index)

    def updateEditorGeometry(self, editor, option, index):
        super().updateEditorGeometry(editor, self.name_option(option), index)

    def createEditor(self, parent, option, index):
        if index.data(ROLE + 1) == 'page':
            return None
        if index.column() == 3:
            return QtWidgets.QLineEdit(parent)
        if index.column() != 0 or index.parent().isValid():
            return None
        editor = QtWidgets.QLineEdit(parent)
        window = self.parent().window()
        if window.symbols:
            completer = QtWidgets.QCompleter(sorted(window.symbols.variables), editor)
            completer.setCaseSensitivity(QtCore.Qt.CaseSensitivity.CaseInsensitive)
            completer.setFilterMode(QtCore.Qt.MatchFlag.MatchContains)
            editor.setCompleter(completer)
        return editor


class HistoryDropdownButton(QtWidgets.QToolButton):
    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        color = QtGui.QColor('#25364c' if self.isEnabled() else '#a3adba')
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(color)
        cx = self.width() / 2
        cy = self.height() / 2 + 0.5
        triangle = QtGui.QPolygonF([
            QtCore.QPointF(cx - 4.0, cy - 2.0),
            QtCore.QPointF(cx + 4.0, cy - 2.0),
            QtCore.QPointF(cx, cy + 2.5),
        ])
        painter.drawPolygon(triangle)


class HistoryLineEdit(QtWidgets.QLineEdit):
    history_requested = QtCore.Signal()

    def __init__(self, text='', parent=None):
        super().__init__(text, parent)
        self.history_button = HistoryDropdownButton(self)
        self.history_button.setObjectName('elfHistoryButton')
        self.history_button.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.history_button.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.history_button.setToolTip('选择最近 5 条固件符号路径')
        self.history_button.clicked.connect(self.history_requested.emit)
        self.setTextMargins(0, 0, 26, 0)

    def set_history_enabled(self, enabled):
        self.history_button.setEnabled(enabled)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        size = max(18, self.height() - 6)
        width = 22
        self.history_button.setGeometry(self.width() - width - 3, (self.height() - size) // 2, width, size)


class DisplayArea(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        self.panes = ()

    def set_panes(self, panes):
        for pane in self.panes:
            pane.hide()
        self.panes = panes
        self.arrange_panes()
        for pane in panes:
            pane.show()

    def arrange_panes(self):
        if len(self.panes) == 1:
            self.panes[0].setGeometry(self.rect())
        elif len(self.panes) == 2:
            gap = 8
            available = max(0, self.height() - gap)
            upper = available // 2
            self.panes[0].setGeometry(0, 0, self.width(), upper)
            self.panes[1].setGeometry(0, upper + gap, self.width(), available - upper)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.arrange_panes()


class CurvePane(QtWidgets.QWidget):
    activated = QtCore.Signal()

    def __init__(self, monitor, curves, *, secondary=False):
        super().__init__(monitor.display_area)
        self.monitor = monitor
        self.curves = curves
        self.loading = False
        self.history_future = None
        self.history_dirty = False
        self.live_drawn = None
        self.mini_drawn = None
        self.mini_updated_at = 0
        self.show_upper_only = False
        chart_layout = QtWidgets.QVBoxLayout(self)
        chart_layout.setContentsMargins(0, 0, 0, 0)
        self.plot = pg.PlotWidget()
        self.plot.setMinimumHeight(120)
        self.plot.showGrid(x=True, y=True, alpha=.12)
        self.plot.setLabel('left', '数值')
        self.plot.setLabel('bottom', '采样时间', units='s')
        self.plot.addLegend(offset=(12, 12))
        self.plot.setMouseEnabled(x=True, y=True)
        self.plot.setMenuEnabled(False)
        self.plot.getAxis('left').setWidth(38)
        self.plot.getAxis('left').enableAutoSIPrefix(False)
        self.plot.getAxis('bottom').setHeight(34)
        chart_layout.addWidget(self.plot, 1)
        self.hover_pos = None
        self.hover_marker = pg.ScatterPlotItem(size=8, pen=pg.mkPen('#ffffff', width=1.5))
        self.hover_value = pg.TextItem(color='#ffffff', fill=pg.mkBrush('#1e293b'))
        for overlay in (self.hover_marker, self.hover_value):
            overlay.setZValue(50)
            self.plot.addItem(overlay, ignoreBounds=True)
            overlay.hide()
        self.plot.viewport().installEventFilter(self)
        timeline_header = QtWidgets.QHBoxLayout()
        timeline_header.addWidget(QtWidgets.QLabel('时间轴 · 拖动选区回看'))
        timeline_header.addStretch()
        self.curve_target = QtWidgets.QRadioButton('下方添加曲线' if secondary else '上方添加曲线')
        self.curve_target.setAutoExclusive(False)
        self.curve_target.setToolTip('将接下来勾选的 Watch 变量添加到此窗格')
        self.curve_target.clicked.connect(lambda: self.activated.emit())
        self.curve_target.hide()
        timeline_header.addWidget(self.curve_target)
        self.follow = QtWidgets.QCheckBox('跟随最新')
        self.follow.setChecked(True)
        self.follow.toggled.connect(self.follow_changed)
        timeline_header.addWidget(self.follow)
        chart_layout.addLayout(timeline_header)
        self.timeline = pg.PlotWidget()
        self.timeline.setFixedHeight(46)
        self.timeline.viewport().installEventFilter(self)
        self.timeline.hideAxis('left')
        self.timeline.setLabel('bottom', '时间', units='s')
        self.timeline.getAxis('bottom').setHeight(28)
        self.timeline.setMouseEnabled(x=False, y=False)
        self.timeline.setMenuEnabled(False)
        self.region = pg.LinearRegionItem([0, 10], brush=pg.mkBrush(37, 99, 235, 25), pen=pg.mkPen('#93b4fa'))
        self.timeline.addItem(self.region)
        self.region.sigRegionChanged.connect(self.region_changed)
        self.region.sigRegionChangeFinished.connect(lambda: self.follow.setChecked(False) if not self.loading and not self.monitor.loading else None)
        self.plot.getViewBox().sigRangeChangedManually.connect(self.plot_range_changed)
        chart_layout.addWidget(self.timeline)
        self.chart_hint = QtWidgets.QLabel('勾选 Watch 变量绘图 · 滚轮缩放 / 拖动平移 · 取消勾选移除曲线')
        self.chart_hint.setWordWrap(True)
        self.chart_hint.setStyleSheet('color:#7b8799;font-size:11px')
        if not secondary:
            chart_layout.addWidget(self.chart_hint)

    def visible_curves(self):
        if self.show_upper_only:
            return {key: curve for key, curve in self.curves.items() if curve['pane'] == 0}
        return self.curves

    def sync_series(self, sources):
        choices_changed = list(self.curves) != list(sources)
        for key in self.curves.keys() - sources.keys():
            curve = self.curves.pop(key)
            self.plot.removeItem(curve['plot'])
            self.timeline.removeItem(curve['mini'])
        for key, source in sources.items():
            color = source['plot'].opts['pen'].color()
            if key not in self.curves:
                name = source['name']
                self.curves[key] = dict(x=source['x'], y=source['y'], name=name,
                                        plot=self.plot.plot([], [], pen=pg.mkPen(color, width=2)),
                                        mini=self.timeline.plot([], [], pen=pg.mkPen(color, width=1)))
            else:
                curve = self.curves[key]
                if curve['plot'].opts['pen'].color() != color:
                    curve['plot'].setPen(pg.mkPen(color, width=2))
                    curve['mini'].setPen(pg.mkPen(color, width=1))
        if choices_changed:
            # 复用主窗格的样本与顺序，绘图对象和回看范围各自独立。
            self.curves = {key: self.curves[key] for key in sources}
            self.update_curve_visibility()

    def update_curve_visibility(self):
        visible = self.visible_curves()
        legend = self.plot.plotItem.legend
        legend.clear()
        for key, curve in self.curves.items():
            show = key in visible
            curve['plot'].setVisible(show)
            curve['mini'].setVisible(show)
            if show:
                legend.addItem(curve['plot'], curve['name'])
        self.history_dirty = True
        self.live_drawn = None
        self.mini_drawn = None
        self.hover_pos = None
        self.hide_curve_hover()

    def clear_view(self):
        if self.history_future is not None:
            self.history_future.cancel()
            self.history_future = None
        self.hide_curve_hover()
        self.history_dirty = True
        self.live_drawn = None
        self.mini_drawn = None
        for curve in self.curves.values():
            curve['plot'].setData([], [])
            curve['mini'].setData([], [])
        self.loading = True
        self.region.setRegion([0, 10])
        self.plot.setXRange(0, 10, padding=0)
        self.timeline.setXRange(0, 10, padding=0)
        self.loading = False

    def reset_view(self):
        self.follow.setChecked(True)
        self.live_drawn = None
        self.mini_drawn = None
        self.draw()
        self.plot.enableAutoRange(axis='y', enable=True)
        self.plot.getViewBox().updateAutoRange()

    def follow_changed(self, follow):
        self.history_dirty = not follow
        self.live_drawn = None

    def plot_range_changed(self, axes):
        self.follow.setChecked(False)
        if axes[0]:
            self.region.setRegion(self.plot.viewRange()[0])
        self.update_curve_hover()

    def draw(self):
        visible = self.visible_curves()
        if self.history_future is not None and self.history_future.done():
            try:
                result = self.history_future.result()
                if not self.follow.isChecked() and not self.history_dirty:
                    for curve in visible.values():
                        points = result.get(curve['name'], [])
                        x, y = zip(*points) if points else ([], [])
                        curve['plot'].setData(x, y)
                    self.update_curve_hover()
            except Exception as exc:
                self.monitor.status.setText('历史查询失败：' + str(exc))
            self.history_future = None

        samples = {key: curve['x'][-1] for key, curve in visible.items() if curve['x']}
        latest = max(samples.values(), default=0)
        end = max(LIVE_WINDOW, latest)
        history_start = self.monitor.service.history_start or 0
        timeline_end = max(end, self.monitor.service.history_end)
        mini_stamp = (samples, history_start, timeline_end)
        now = time.monotonic()
        if self.mini_drawn != mini_stamp and (self.mini_drawn is None or now - self.mini_updated_at >= .5):
            for curve in visible.values():
                curve['mini'].setData(*curve_points(curve['x'], curve['y'], 480))
            self.timeline.setXRange(history_start, timeline_end, padding=.01)
            self.mini_drawn = mini_stamp
            self.mini_updated_at = now

        if not self.follow.isChecked():
            if self.history_dirty and self.history_future is None:
                names = [curve['name'] for curve in visible.values()]
                self.history_future = self.monitor.history_pool.submit(
                    self.monitor.service.chart, names, *self.region.getRegion())
                self.history_dirty = False
            return

        if self.live_drawn == samples:
            return
        self.live_drawn = samples
        start = max(0, latest - LIVE_WINDOW)
        limit = min(1600, max(320, self.plot.viewport().width()))
        for curve in visible.values():
            x = list(takewhile(lambda timestamp: timestamp >= start, reversed(curve['x'])))
            y = list(islice(reversed(curve['y']), len(x)))
            curve['plot'].setData(*curve_points(x[::-1], y[::-1], limit))
        self.loading = True
        self.region.setRegion([start, end])
        self.plot.setXRange(start, end, padding=0)
        self.loading = False
        self.update_curve_hover()

    def eventFilter(self, watched, event):
        if (event.type() == QtCore.QEvent.Type.MouseButtonPress
                and event.button() == QtCore.Qt.MouseButton.LeftButton):
            self.activated.emit()
        if watched is self.plot.viewport():
            if event.type() == QtCore.QEvent.Type.MouseMove:
                self.hover_pos = self.plot.mapToScene(event.position().toPoint())
                self.update_curve_hover()
            elif event.type() == QtCore.QEvent.Type.Leave:
                self.hover_pos = None
                self.hide_curve_hover()
        return super().eventFilter(watched, event)

    def hide_curve_hover(self):
        self.hover_marker.hide()
        self.hover_value.hide()

    def update_curve_hover(self):
        view = self.plot.getViewBox()
        bounds = view.sceneBoundingRect()
        if self.hover_pos is None or not bounds.contains(self.hover_pos):
            self.hide_curve_hover()
            return

        mouse = view.mapSceneToView(self.hover_pos)
        scale_x, scale_y = view.viewPixelSize()
        if not scale_x > 0 or not scale_y > 0:
            self.hide_curve_hover()
            return

        radius = 10
        best_distance = radius ** 2
        hit = None
        for curve in self.visible_curves().values():
            plot = curve['plot']
            x, y = plot.getData()
            if x is None or not len(x):
                continue
            # 只检查鼠标附近的线段，用屏幕距离判断是否靠近。
            first = max(0, x.searchsorted(mouse.x() - radius * scale_x) - 1)
            last = min(len(x), x.searchsorted(mouse.x() + radius * scale_x, side='right') + 1)
            segment_end = max(1, last - 1)
            for index in range(first, segment_end):
                end = min(index + 1, len(x) - 1)
                ax = (float(x[index]) - mouse.x()) / scale_x
                ay = (float(y[index]) - mouse.y()) / scale_y
                bx = (float(x[end]) - mouse.x()) / scale_x
                by = (float(y[end]) - mouse.y()) / scale_y
                dx, dy = bx - ax, by - ay
                length_squared = dx * dx + dy * dy
                fraction = max(0, min(1, -(ax * dx + ay * dy) / length_squared)) if length_squared else 0
                distance = (ax + fraction * dx) ** 2 + (ay + fraction * dy) ** 2
                if distance <= best_distance:
                    sample = index if fraction <= .5 else end
                    hit = (x[sample], y[sample], plot.curve.opts['pen'].color())
                    best_distance = distance

        if hit is None:
            self.hide_curve_hover()
            return

        x_value, y_value, color = hit
        self.hover_marker.setData([x_value], [y_value], brush=color)
        self.hover_marker.show()
        value = y_value.item()
        label = str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
        self.hover_value.setText(label)
        size = self.hover_value.boundingRect()
        left = self.hover_pos.x() + size.width() + 12 > bounds.right()
        below = self.hover_pos.y() - size.height() - 12 < bounds.top()
        self.hover_value.setAnchor((int(left), int(not below)))
        offset = QtCore.QPointF(-12 if left else 12, 12 if below else -12)
        position = view.mapSceneToView(self.hover_pos + offset)
        self.hover_value.setPos(position)
        self.hover_value.show()

    def region_changed(self):
        if not self.loading and not self.monitor.loading:
            self.history_dirty = True
            self.plot.setXRange(*self.region.getRegion(), padding=0)

class MemoryColumnEdit(QtWidgets.QPlainTextEdit):
    activated = QtCore.Signal(object)

    def __init__(self, accessible_name, divider=False, parent=None):
        super().__init__(parent)
        self.setAccessibleName(accessible_name)
        self.setReadOnly(True)
        self.setLineWrapMode(QtWidgets.QPlainTextEdit.LineWrapMode.NoWrap)
        self.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        font = QtGui.QFont('Consolas')
        font.setPixelSize(12)
        self.setFont(font)
        self.document().setDocumentMargin(6)
        border = 'border-right:1px solid #e2e8f0;' if divider else ''
        self.setStyleSheet(f'border:0;{border}background:#f8fafc;font-family:Consolas;font-size:12px')

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        return QtCore.QSize(hint.width(), 0)

    def mousePressEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.activated.emit(self)
        super().mousePressEvent(event)


class MemoryPane(QtWidgets.QWidget):
    def __init__(self, monitor):
        super().__init__(monitor.display_area)
        self.reader = monitor.reader
        self.memory_pending = None
        self.memory_page = None
        self.memory_connected = False
        self.memory_revision = 0
        self.memory_offset = 0
        self.memory_count = None
        self.memory_due = 0
        self._syncing_scroll = False
        self._updating_memory_text = False
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        controls = QtWidgets.QHBoxLayout()
        self.memory_target = QtWidgets.QLineEdit()
        self.memory_target.setPlaceholderText('0x20003650 或数组名')
        self.memory_target.setAccessibleName('地址或变量名')
        self.memory_target.setMaxLength(256)
        self.memory_target.textChanged.connect(self.invalidate_memory_view)
        controls.addWidget(self.memory_target, 1)
        controls.addWidget(QtWidgets.QLabel('字节数'))
        self.memory_length = QtWidgets.QSpinBox()
        self.memory_length.setRange(0, MEMORY_MAX_LENGTH)
        self.memory_length.setSpecialValueText('自动')
        self.memory_length.setToolTip(f'自动读取最多 {MEMORY_DEFAULT_LENGTH} 字节')
        self.memory_length.valueChanged.connect(self.invalidate_memory_view)
        controls.addWidget(self.memory_length)
        layout.addLayout(controls)

        self.memory_container = QtWidgets.QFrame()
        self.memory_container.setObjectName('memoryContainer')
        self.memory_container.setStyleSheet('QFrame#memoryContainer{background:#f8fafc;border:1px solid #dce3ee}')
        container_layout = QtWidgets.QHBoxLayout(self.memory_container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.setSpacing(0)

        self.memory_scroll = QtWidgets.QScrollArea()
        self.memory_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.memory_scroll.setWidgetResizable(True)
        self.memory_scroll.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.memory_scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.memory_scroll.setStyleSheet('QScrollArea{background:transparent;border:0}')
        columns_host = QtWidgets.QWidget()
        columns_host.setStyleSheet('background:transparent')
        columns_layout = QtWidgets.QHBoxLayout(columns_host)
        columns_layout.setContentsMargins(0, 0, 0, 0)
        columns_layout.setSpacing(0)

        self.memory_address_text = MemoryColumnEdit('内存地址', divider=True)
        self.memory_hex_text = MemoryColumnEdit('十六进制内存内容', divider=True)
        self.memory_ascii_text = MemoryColumnEdit('ASCII 内存内容', divider=False)
        self.memory_columns = (self.memory_address_text, self.memory_hex_text, self.memory_ascii_text)

        fm = self.memory_address_text.fontMetrics()
        margin = self.memory_address_text.document().documentMargin()
        address_width = int(fm.horizontalAdvance('0xFFFFFFFF') + margin * 2 + 12)
        hex_width = int(fm.horizontalAdvance(' '.join(['00'] * 16)) + margin * 2 + 12)
        ascii_width = int(fm.horizontalAdvance('W' * 16) + margin * 2 + 12)
        self.memory_address_text.setFixedWidth(address_width)
        self.memory_hex_text.setFixedWidth(hex_width)
        self.memory_ascii_text.setMinimumWidth(ascii_width)

        columns_layout.addWidget(self.memory_address_text)
        columns_layout.addWidget(self.memory_hex_text)
        columns_layout.addWidget(self.memory_ascii_text, 1)
        self.memory_scroll.setWidget(columns_host)

        self.memory_vbar = QtWidgets.QScrollBar(QtCore.Qt.Orientation.Vertical)
        self.memory_vbar.setVisible(False)
        container_layout.addWidget(self.memory_scroll, 1)
        container_layout.addWidget(self.memory_vbar)
        layout.addWidget(self.memory_container, 1)

        self.memory_vbar.valueChanged.connect(self.sync_memory_scroll)
        self.memory_hex_text.verticalScrollBar().rangeChanged.connect(self.sync_memory_scrollbar_range)
        for column in self.memory_columns:
            column.verticalScrollBar().valueChanged.connect(self.sync_memory_scroll)
            column.activated.connect(self.clear_other_selections)
            column.selectionChanged.connect(lambda col=column: self.on_column_selection_changed(col))

        footer = QtWidgets.QHBoxLayout()
        self.memory_status = QtWidgets.QLabel('启动并连接 J-Link 后可读取内存。')
        self.memory_status.setWordWrap(True)
        footer.addWidget(self.memory_status, 1)
        self.memory_prev = monitor.button('上一页', lambda: self.move_memory_page(-1))
        self.memory_next = monitor.button('下一页', lambda: self.move_memory_page(1))
        footer.addWidget(self.memory_prev)
        footer.addWidget(self.memory_next)
        layout.addLayout(footer)
        self.update_memory_controls()

    def clear_other_selections(self, active):
        if not any(col is not active and col.textCursor().hasSelection() for col in self.memory_columns):
            return
        scroll_y = self.memory_vbar.value()
        self._syncing_scroll = True
        try:
            for column in self.memory_columns:
                if column is active:
                    continue
                cursor = column.textCursor()
                if cursor.hasSelection():
                    cursor.clearSelection()
                    column.setTextCursor(cursor)
            for column in self.memory_columns:
                column.verticalScrollBar().setValue(scroll_y)
            self.memory_vbar.setValue(scroll_y)
        finally:
            self._syncing_scroll = False

    def on_column_selection_changed(self, active):
        if self._updating_memory_text:
            return
        if active.textCursor().hasSelection():
            self.clear_other_selections(active)

    def sync_memory_scrollbar_range(self, *_):
        bar = self.memory_hex_text.verticalScrollBar()
        minimum, maximum = bar.minimum(), bar.maximum()
        self.memory_vbar.setRange(minimum, maximum)
        self.memory_vbar.setPageStep(bar.pageStep())
        self.memory_vbar.setSingleStep(bar.singleStep())
        self.memory_vbar.setVisible(maximum > minimum)

    def sync_memory_scroll(self, value):
        if self._syncing_scroll:
            return
        self._syncing_scroll = True
        try:
            if self.memory_vbar.value() != value:
                self.memory_vbar.setValue(value)
            for column in self.memory_columns:
                bar = column.verticalScrollBar()
                if bar.value() != value:
                    bar.setValue(value)
        finally:
            self._syncing_scroll = False

    def clear_memory_text(self):
        self._updating_memory_text = True
        self._syncing_scroll = True
        try:
            for column in self.memory_columns:
                column.clear()
            self.sync_memory_scrollbar_range()
            self.memory_vbar.setValue(0)
        finally:
            self._syncing_scroll = False
            self._updating_memory_text = False

    def set_connected(self, connected):
        if connected == self.memory_connected:
            return
        self.memory_connected = connected
        self.memory_revision += 1
        if connected:
            self.memory_page = None
            self.clear_memory_text()
            self.memory_due = 0
            self.memory_status.setText('输入地址或数组名后自动读取。')
        else:
            self.memory_status.setText('J-Link 已断开。')
        self.update_memory_controls()

    def invalidate_memory_view(self):
        self.memory_revision += 1
        self.memory_offset = 0
        self.memory_count = self.memory_length.value() or None
        # 等待输入稳定后再读，避免将尚未输完的地址送到探针。
        self.memory_due = time.monotonic() + .25
        self.memory_page = None
        self.clear_memory_text()
        if not self.memory_connected:
            message = '启动并连接 J-Link 后可读取内存。'
        elif not self.memory_target.text().strip():
            message = '输入地址或数组名后自动读取。'
        else:
            message = '等待自动读取…'
        self.memory_status.setText(message)
        self.update_memory_controls()

    def update_memory_controls(self):
        page = self.memory_page
        self.memory_prev.setEnabled(bool(self.memory_connected and page and page['offset'] > 0))
        self.memory_next.setEnabled(bool(self.memory_connected and page and page['offset'] + page['length'] < page['size']))

    def move_memory_page(self, direction):
        page = self.memory_page
        step = self.memory_length.value() or MEMORY_DEFAULT_LENGTH
        offset = max(0, page['offset'] - step) if direction < 0 else page['offset'] + page['length']
        if offset == self.memory_offset:
            return
        self.memory_revision += 1
        self.memory_offset = offset
        self.memory_count = min(step, page['size'] - offset)
        self.memory_due = 0
        self.memory_status.setText('正在自动读取该页…')

    def refresh_memory_view(self):
        now = time.monotonic()
        if self.memory_pending is not None:
            future, deadline, revision = self.memory_pending
            if not future.done():
                if deadline is not None and now >= deadline:
                    if revision == self.memory_revision:
                        self.memory_status.setText('等待 J-Link 读取内存超时。')
                        self.memory_due = now + 1
                    # 无法取消已交给探针的读取时，仍等待它结束，避免堆积请求。
                    future.cancel()
                    self.memory_pending = (future, None, revision)
                return
            self.memory_pending = None
            if revision == self.memory_revision and not future.cancelled():
                try:
                    page = future.result()
                except ValueError as exc:
                    self.memory_status.setText(str(exc))
                    # 地址或范围不合法时等待输入修改。
                    self.memory_due = float('inf')
                except Exception as exc:
                    self.memory_status.setText(str(exc))
                    self.memory_due = now + 1
                else:
                    self.show_memory_page(page)
        target = self.memory_target.text().strip()
        if not self.isVisible() or not self.memory_connected or not target or now < self.memory_due:
            return
        try:
            future = self.reader.request_memory(target, self.memory_count, self.memory_offset)
        except RuntimeError as exc:
            self.memory_status.setText(str(exc))
            self.memory_due = now + 1
            return
        self.memory_pending = (future, now + MEMORY_TIMEOUT, self.memory_revision)

    def show_memory_page(self, page):
        previous = self.memory_page
        self.memory_page = page
        same_page = (previous is not None and previous['address'] == page['address']
                     and previous['length'] == page['length'])
        if not same_page or previous['hex'] != page['hex']:
            cursors = [(col.textCursor().anchor(), col.textCursor().position()) for col in self.memory_columns]
            scroll_y = self.memory_vbar.value()
            scroll_x = self.memory_scroll.horizontalScrollBar().value()
            address = int(page['address'], 16)
            hex_bytes = page['hex'].split()
            address_rows = ['Address']
            hex_rows = ['Hex']
            ascii_rows = ['ASCII']
            for index in range(0, page['length'], 16):
                address_rows.append(f'0x{address + index:08X}')
                hex_rows.append(' '.join(hex_bytes[index:index + 16]))
                ascii_rows.append(page['ascii'][index:index + 16])
            self._updating_memory_text = True
            self._syncing_scroll = True
            try:
                for col, rows in zip(self.memory_columns, (address_rows, hex_rows, ascii_rows)):
                    col.setPlainText('\n'.join(rows))
                self.sync_memory_scrollbar_range()
                if same_page:
                    for col, (anchor, position) in zip(self.memory_columns, cursors):
                        max_pos = max(0, col.document().characterCount() - 1)
                        cursor = col.textCursor()
                        cursor.setPosition(min(anchor, max_pos))
                        cursor.setPosition(min(position, max_pos), QtGui.QTextCursor.MoveMode.KeepAnchor)
                        col.setTextCursor(cursor)
                    for col in self.memory_columns:
                        col.verticalScrollBar().setValue(scroll_y)
                    self.memory_vbar.setValue(scroll_y)
                    self.memory_scroll.horizontalScrollBar().setValue(scroll_x)
                else:
                    for col in self.memory_columns:
                        col.verticalScrollBar().setValue(0)
                    self.memory_vbar.setValue(0)
            finally:
                self._syncing_scroll = False
                self._updating_memory_text = False
        self.memory_status.setText(f'{page["address"]} · {page["length"]} 字节 · 自动刷新 100 ms')
        self.update_memory_controls()


class Window(SettingsMixin, QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('J-Link Watch · 变量监控')
        icon_path = Path(sys._MEIPASS) / 'JLinkWatch_JW.ico' if getattr(sys, 'frozen', False) else Path(__file__).resolve().with_name('JLinkWatch_JW.ico')
        self.setWindowIcon(QtGui.QIcon(str(icon_path)))
        self.resize(1380, 820)
        self.setMinimumSize(1150, 780)
        self.settings_path = ROOT / 'settings.json'
        self.default_elf = DEFAULT_ELF
        self.default_dll = DEFAULT_DLL
        self.default_svd = DEFAULT_SVD
        self.elf_history = []
        self.restoring = False
        self.resume_paused = False
        self.settings_saved_on_close = False
        self.pending_config_import = None
        self.symbols = None
        self.svd = None
        self.items = {}
        self.curves = {}
        self.counter = 0
        self.history_pool = ThreadPoolExecutor(max_workers=1)
        self.export_pool = ThreadPoolExecutor(max_workers=1)
        self.export_future = None
        self.export_path = None
        self.busy = False
        self.paused = False
        self.loading = False
        self.origin = time.monotonic()
        self.reader = Reader()
        self.keil_watch = KeilDownloadWatch(self.stop_for_keil_download) if sys.platform == 'win32' else None
        self.reader.connected.connect(self.on_connected)
        self.reader.failed.connect(self.on_failure)
        self.reader.sampled.connect(self.on_samples)
        self.reader.stopped.connect(self.on_stopped)
        self.reader.cpu_state.connect(self.on_cpu_state)
        self.reader.message.connect(self.on_reader_message)
        self.reader.reset_finished.connect(self.on_reset_finished)
        self.reset_pending = False
        self.service = DataService(ROOT, self.reader.request_memory, self.reader.request_write)
        self.variable_write = None
        self.cache_label_updated_at = 0
        self.closing = False
        self.keil_job = None
        self.keil_job_id = None
        self.keil_resume_paused = None
        self.keil_options = None
        self.keil_process = QtCore.QProcess(self)
        self.keil_process.finished.connect(self.on_keil_finished)
        self.keil_process.errorOccurred.connect(self.on_keil_error)
        self.keil_lookup_timer = QtCore.QTimer(self, singleShot=True)
        self.keil_lookup_timer.timeout.connect(self.refresh_keil_buttons)
        self.keil_run_timer = QtCore.QTimer(self, singleShot=True)
        self.keil_run_timer.timeout.connect(self.on_keil_timeout)
        self.build_ui()
        self.restore()
        self.keil_lookup_timer.stop()
        self.refresh_keil_buttons()
        self.refresh_timer = QtCore.QTimer(self)
        self.refresh_timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self.refresh_timer.timeout.connect(self.draw)
        self.refresh_timer.start(100)
        QtCore.QTimer.singleShot(250, self.finish_restore)

    def button(self, text, action, primary=False):
        button = QtWidgets.QPushButton(text)
        button.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(action)
        if primary:
            button.setProperty('primary', True)
        return button

    def setup_tree(self, tree, editable=False):
        tree.setHeaderLabels(['名称', '数值', '类型', '备注'])
        tree.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        tree.setColumnWidth(0, 170)
        tree.setColumnWidth(1, 95)
        tree.setColumnWidth(2, 145)
        tree.setColumnWidth(3, 180)
        tree.setColumnHidden(3, True)
        tree.header().setStretchLastSection(True)
        tree.setAlternatingRowColors(True)
        tree.setUniformRowHeights(True)
        tree.setIndentation(12)
        tree.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        if editable:
            tree.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.DoubleClicked | QtWidgets.QAbstractItemView.EditTrigger.EditKeyPressed)
            tree.setItemDelegate(NameDelegate(tree))
        else:
            tree.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        tree.itemChanged.connect(self.item_changed)
        tree.itemExpanded.connect(self.expand)
        tree.itemCollapsed.connect(lambda _: self.update_plan())
        tree.itemClicked.connect(self.clicked)
        if editable:
            tree.itemDoubleClicked.connect(self.watch_double_clicked)
        tree.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        tree.customContextMenuRequested.connect(lambda point, source=tree: self.context_menu(source, point))

    def build_ui(self):
        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        layout = QtWidgets.QVBoxLayout(central)
        layout.setContentsMargins(20, 10, 20, 8)
        layout.setSpacing(7)

        settings = QtWidgets.QGridLayout()
        settings.setHorizontalSpacing(12)
        settings.setVerticalSpacing(5)
        self.elf_edit = HistoryLineEdit(DEFAULT_ELF)
        self.elf_edit.setToolTip('AXF / ELF 路径，可直接修改；点击开始时自动重新加载')
        self.elf_edit.history_requested.connect(self.show_elf_history)
        self.browse = self.button('加载 AXF / ELF', self.choose_elf)
        self.device_edit = QtWidgets.QLineEdit('GD32F303VG')
        self.device_edit.setMaximumWidth(170)
        self.interval = QtWidgets.QSpinBox()
        self.interval.setRange(1, 5000)
        self.interval.setValue(100)
        self.interval.setSuffix(' ms')
        self.interval.valueChanged.connect(self.update_plan)
        self.dll_edit = QtWidgets.QLineEdit(DEFAULT_DLL)
        self.dll_edit.setToolTip('J-Link 64 位 DLL 路径，可修改')
        self.dll_browse = self.button('加载 DLL', self.choose_dll)
        self.state = QtWidgets.QLabel('●  未连接')
        self.state.setAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
        self.state.setStyleSheet('color:#67758b; font-weight:600')
        settings.addWidget(QtWidgets.QLabel('固件符号'), 0, 0)
        settings.addWidget(self.elf_edit, 0, 1)
        settings.addWidget(self.browse, 0, 2)
        settings.addWidget(QtWidgets.QLabel('芯片'), 0, 3)
        settings.addWidget(self.device_edit, 0, 4)
        settings.addWidget(QtWidgets.QLabel('采样间隔'), 0, 5)
        settings.addWidget(self.interval, 0, 6, 1, 2)
        settings.addWidget(QtWidgets.QLabel('J-Link DLL'), 1, 0)
        settings.addWidget(self.dll_edit, 1, 1)
        settings.addWidget(self.dll_browse, 1, 2)
        settings.addWidget(self.state, 1, 7)
        self.compile_button = self.button('编译', lambda: self.start_keil('-b'))
        self.download_button = self.button('下载', lambda: self.start_keil('-f'))
        self.reset_button = self.button('芯片复位', self.reset_chip)
        self.reset_button.setEnabled(False)
        self.reset_button.setToolTip('明确执行芯片复位；将重新运行固件，原有断点仍可能导致暂停')
        self.keil_result = QtWidgets.QLabel()
        self.keil_result.setMinimumWidth(195)
        self.keil_result.setAccessibleName('Keil 编译与下载结果')
        keil_actions = QtWidgets.QHBoxLayout()
        keil_actions.setSpacing(6)
        for control in (self.compile_button, self.download_button, self.reset_button, self.keil_result):
            keil_actions.addWidget(control)
        keil_actions.addStretch()
        settings.addLayout(keil_actions, 1, 3, 1, 4)
        self.elf_edit.textChanged.connect(self.on_keil_path_changed)
        self.elf_edit.textChanged.connect(self.publish_paths)
        self.dll_edit.textChanged.connect(self.publish_paths)
        layout.addLayout(settings)
        splitter = QtWidgets.QSplitter()
        self.splitter = splitter
        layout.addWidget(splitter, 1)
        left = QtWidgets.QFrame()
        left.setObjectName('panel')
        ll = QtWidgets.QVBoxLayout(left)
        ll.setContentsMargins(16, 16, 16, 12)
        toolbar = QtWidgets.QHBoxLayout()
        self.display_mode = QtWidgets.QComboBox()
        self.display_mode.addItems(['单曲线模式', '单地址模式', '地址与地址模式', '曲线与曲线模式', '地址与曲线模式'])
        self.display_mode.setAccessibleName('显示模式')
        toolbar.addWidget(self.display_mode)
        toolbar.addStretch()
        self.start_button = self.button('▶  开始', self.start, True)
        self.pause_button = self.button('Ⅱ  暂停', self.pause)
        self.stop_button = self.button('■  停止', self.stop)
        self.reset_view_button = self.button('恢复视图', self.reset_view)
        self.clear_button = self.button('清空', self.clear)
        for b in (self.start_button, self.pause_button, self.stop_button,
                  self.reset_view_button, self.clear_button):
            toolbar.addWidget(b)
        self.pause_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self.pause_button.setToolTip('冻结曲线显示，后台采集和 Watch 数值继续更新；再次点击恢复')
        self.stop_button.setToolTip('停止采集并断开 J-Link，保留已有曲线')
        self.reset_view_button.setToolTip('重新定位到当前曲线，并恢复自动纵轴和跟随最新')
        self.clear_button.setToolTip('清除所有曲线历史，时间轴重新从零开始')
        ll.addLayout(toolbar)
        self.display_area = DisplayArea()
        ll.addWidget(self.display_area, 1)
        pg.setConfigOptions(antialias=False, background='w', foreground='#66758b')
        self.chart = CurvePane(self, self.curves)
        self.lower_chart = CurvePane(self, {}, secondary=True)
        self.chart_panes = (self.chart, self.lower_chart)
        self.curve_destination = 0
        self.chart.activated.connect(lambda: self.set_curve_destination(0))
        self.lower_chart.activated.connect(lambda: self.set_curve_destination(1))
        self.memory_panes = (MemoryPane(self), MemoryPane(self))
        for pane in (*self.chart_panes, *self.memory_panes):
            pane.hide()
        self.plot, self.timeline = self.chart.plot, self.chart.timeline
        self.follow, self.region = self.chart.follow, self.chart.region
        self.chart_hint = self.chart.chart_hint
        primary_memory, lower_memory = self.memory_panes
        self.display_modes = ((self.chart,), (primary_memory,), (primary_memory, lower_memory),
                              (self.chart, self.lower_chart), (primary_memory, self.chart))
        self.display_mode.currentIndexChanged.connect(self.switch_display_mode)
        self.switch_display_mode(0)
        splitter.addWidget(left)
        right = QtWidgets.QFrame()
        right.setObjectName('panel')
        rl = QtWidgets.QVBoxLayout(right)
        rl.setContentsMargins(0, 8, 0, 8)
        rl.setSpacing(4)
        watch_header = QtWidgets.QHBoxLayout()
        watch_header.setContentsMargins(14, 0, 14, 0)
        watch_title = QtWidgets.QLabel('Watch')
        watch_title.setStyleSheet('font-size:17px;font-weight:600')
        watch_header.addWidget(watch_title)
        self.watch_mode = QtWidgets.QComboBox()
        self.watch_mode.addItems(['变量', '寄存器'])
        self.watch_mode.setFixedSize(82, 30)
        self.watch_mode.currentIndexChanged.connect(self.switch_watch_mode)
        watch_header.addWidget(self.watch_mode)

        self.svd_button = self.button('SVD…', self.choose_svd)
        self.svd_button.setToolTip('加载 CMSIS-SVD 芯片寄存器描述文件')
        self.svd_button.setFixedHeight(30)
        watch_header.addWidget(self.svd_button)
        watch_header.addStretch()
        self.export_data_button = self.button('导出数据', self.export_data)
        watch_header.addWidget(self.export_data_button)
        self.export_config_button = self.button('导出配置', self.export_config)
        self.import_config_button = self.button('导入配置', self.import_config)
        watch_header.addWidget(self.export_config_button)
        watch_header.addWidget(self.import_config_button)
        rl.addLayout(watch_header)
        self.tree = QtWidgets.QTreeWidget()
        self.setup_tree(self.tree, True)
        self.register_tree = QtWidgets.QTreeWidget()
        self.setup_tree(self.register_tree)
        self.tree_stack = QtWidgets.QStackedWidget()
        self.tree_stack.addWidget(self.tree)
        self.tree_stack.addWidget(self.register_tree)
        rl.addWidget(self.tree_stack, 1)
        self.footer_widget = QtWidgets.QWidget()
        footer = QtWidgets.QHBoxLayout()
        footer.setContentsMargins(14, 0, 14, 0)
        self.footer_widget.setLayout(footer)
        self.show_notes_button = self.button('显示备注', self.toggle_notes)
        self.show_notes_button.setCheckable(True)
        self.show_notes_button.setFixedHeight(30)
        self.show_notes_button.setStyleSheet(
            'QPushButton{border-radius:8px;padding:0 10px}'
            'QPushButton:checked{background:#e7efff;border-color:#2563eb;color:#173f88;font-weight:600}'
        )
        self.show_notes_button.setToolTip('显示或隐藏 Watch 表格中类型右侧的备注列')
        self.add_button = self.button('＋', self.add_row)
        self.remove_button = self.button('−', self.remove_row)
        for b in (self.add_button, self.remove_button):
            b.setFixedSize(44, 30)
            b.setStyleSheet('font-size:18px;border-radius:8px;padding:0')
        self.clear_watch_button = self.button('清空', self.clear_watch)
        self.clear_watch_button.setFixedSize(58, 30)
        self.clear_watch_button.setStyleSheet('border-radius:8px;padding:0')
        self.add_button.setToolTip('在选中监控项下一行插入空白项')
        self.remove_button.setToolTip('删除选中的监控项；成员行仅从本次 Watch 中移除')
        self.clear_watch_button.setToolTip('清除未钉住的 Watch 变量及其曲线')
        footer.addStretch()
        footer.addWidget(self.show_notes_button)
        footer.addWidget(self.add_button)
        footer.addWidget(self.remove_button)
        footer.addWidget(self.clear_watch_button)
        rl.addWidget(self.footer_widget)
        self.switch_watch_mode(0)
        splitter.addWidget(right)
        splitter.setSizes([820, 550])
        status_bar = QtWidgets.QHBoxLayout()
        status_bar.setSpacing(12)
        self.cache_label = QtWidgets.QLabel('历史缓存 ≤ 500 MB · 关闭清除 · 本机数据接口')
        self.cache_label.setStyleSheet('color:#7b8799;font-size:11px')
        self.status = QtWidgets.QLabel('准备就绪')
        self.status.setWordWrap(False)
        signature = QtWidgets.QLabel('GEJIAJUN CREATE')
        signature.setAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
        signature.setStyleSheet('color:#8a96a8;font-size:10px;font-weight:600')
        status_bar.addWidget(self.cache_label, 1)
        status_bar.addWidget(self.status, 1)
        status_bar.addWidget(signature)
        layout.addLayout(status_bar)
        self.setStyleSheet('''
            QMainWindow {background:#f3f6fa} QWidget {font-family:"Microsoft YaHei UI";font-size:12px;color:#25364c}
            QDialog,QInputDialog,QMessageBox {background:#f3f6fa;color:#25364c}
            QDialog QLabel,QInputDialog QLabel,QMessageBox QLabel {color:#25364c;background:transparent}
            QFrame#panel {background:white;border:1px solid #dfe6ef;border-radius:12px}
            QPushButton {background:#f6f8fc;border:1px solid #dce3ee;border-radius:7px;padding:6px 12px}
            QPushButton:hover {background:#eaf0fd;border-color:#9db8ef}
            QPushButton[primary="true"] {background:#2563eb;color:white;border:1px solid #2563eb}
            QPushButton:disabled {color:#a3adba;background:#f4f5f7;border-color:#e5e8ec}
            QLineEdit,QSpinBox,QComboBox {background:white;border:1px solid #dce3ee;border-radius:6px;padding:5px 7px}
            QToolButton#elfHistoryButton {background:transparent;border:0;border-radius:4px;padding:0}
            QToolButton#elfHistoryButton:hover {background:#eaf0fd}
            QToolButton#elfHistoryButton:pressed {background:#dce7fb}
            QTreeWidget {background:white;alternate-background-color:#f8fafc;border:0;outline:0}
            QTreeWidget::item {height:28px;border-right:1px solid #d9e1ec;padding-left:0}
            QTreeWidget::item:selected {background:#e7efff;color:#173f88}
            QTreeWidget::indicator:unchecked {width:14px;height:14px;border:1px solid #25364c;border-radius:3px;background:#ffffff}
            QTreeWidget::indicator:unchecked:hover {border-color:#2563eb;background:#f5f8ff}
            QScrollBar:vertical {background:#f1f4f8;width:14px;margin:0;border-left:1px solid #d9e1ec}
            QScrollBar::handle:vertical {background:#9aa9bc;min-height:36px;border-radius:6px;margin:2px}
            QScrollBar::handle:vertical:hover {background:#71839a}
            QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical {height:0;background:none}
            QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical {background:none}
            QHeaderView::section {background:#f5f7fb;color:#6a778b;border:0;border-right:1px solid #d9e1ec;border-bottom:1px solid #d3dce8;padding:6px;text-align:left}
            QMenu {background:#ffffff;color:#25364c;border:1px solid #cfd8e6;border-radius:7px;padding:4px}
            QMenu::item {background:transparent;color:#25364c;padding:7px 24px 7px 12px;border-radius:4px}
            QMenu::item:selected {background:#e7efff;color:#173f88}
            QComboBox QAbstractItemView {background:#ffffff;color:#25364c;selection-background-color:#e7efff;selection-color:#173f88}
        ''')

    def switch_display_mode(self, index):
        active = self.display_modes[index]
        self.display_area.set_panes(active)
        has_chart = any(pane in active for pane in self.chart_panes)
        for button in (self.pause_button, self.reset_view_button, self.clear_button):
            button.setVisible(has_chart)
        dual_curve = index == 3
        self.chart.show_upper_only = dual_curve
        if dual_curve:
            self.sync_lower_chart()
        self.chart.update_curve_visibility()
        for pane in self.chart_panes:
            pane.curve_target.setVisible(dual_curve)
            pane.hover_pos = None
            pane.hide_curve_hover()
        self.set_curve_destination(0)

    def set_curve_destination(self, destination):
        if self.display_mode.currentIndex() != 3:
            destination = 0
        self.curve_destination = destination
        for index, pane in enumerate(self.chart_panes):
            pane.curve_target.setChecked(index == destination)

    def sync_lower_chart(self):
        self.lower_chart.sync_series({key: curve for key, curve in self.curves.items() if curve['pane'] == 1})

    def dialog_directory(self, operation):
        previous = self.dialog_directories.get(operation)
        if isinstance(previous, str):
            directory = Path(previous)
            if directory.is_absolute() and directory.is_dir():
                return directory
        default_dir = Path.home()
        if not default_dir.is_dir():
            default_dir = Path(QtCore.QStandardPaths.writableLocation(QtCore.QStandardPaths.StandardLocation.DocumentsLocation))
        return default_dir

    def export_data(self):
        if self.export_future is not None:
            return
        options = ['全部保留数据', '当前曲线时间范围']
        scope, accepted = QtWidgets.QInputDialog.getItem(self, '导出数据', '时间范围', options, editable=False)
        if not accepted:
            return
        interval = None
        if scope == options[1]:
            interval = tuple(self.chart_panes[self.curve_destination].plot.viewRange()[0])
        default_dir = self.dialog_directory('export_data')
        filename = time.strftime('JLinkWatch-%Y%m%d-%H%M%S.xlsx')
        selected, _ = QtWidgets.QFileDialog.getSaveFileName(self, '导出数据', str(default_dir / filename), 'Excel (*.xlsx)')
        if not selected:
            return
        path = Path(selected)
        if path.suffix.lower() != '.xlsx':
            path = path.with_suffix('.xlsx')
            if path.exists() and QtWidgets.QMessageBox.question(
                    self, '覆盖数据', f'是否覆盖 {path.name}？') != QtWidgets.QMessageBox.StandardButton.Yes:
                return
        scales = {}
        stack = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        while stack:
            item = stack.pop()
            if item.data(0, ROLE + 1) == 'page':
                continue
            scale = str(item.data(0, SCALE_ROLE) or '')
            if scale:
                scales[self.full_name(item).strip()] = scale
            stack.extend(item.child(i) for i in range(item.childCount()))
        self.dialog_directories['export_data'] = str(path.parent)
        self.export_path = path
        self.export_data_button.setEnabled(False)
        self.status.setText(f'正在导出数据 · {path.name}')
        self.export_future = self.export_pool.submit(self.service.export_xlsx, path, interval, scales)

    def finish_data_export(self):
        if self.export_future is None or not self.export_future.done():
            return
        try:
            count = self.export_future.result()
            self.status.setText(f'已导出 {count:,} 条采样 · {self.export_path}')
        except Exception as exc:
            self.status.setText(f'导出数据失败：{exc}')
        finally:
            self.export_future = None
            self.export_data_button.setEnabled(True)

    def export_config(self):
        default_path = str(self.dialog_directory('export_config') / 'JLinkWatch.ini')
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, '导出配置', default_path, 'INI 配置 (*.ini)')
        if not path:
            return
        if Path(path).suffix.lower() != '.ini':
            path += '.ini'
            if Path(path).exists() and QtWidgets.QMessageBox.question(
                    self, '覆盖配置', f'是否覆盖 {Path(path).name}？') != QtWidgets.QMessageBox.StandardButton.Yes:
                return
        self.dialog_directories['export_config'] = str(Path(path).parent)
        try:
            save_config_ini(path, self.capture_settings())
        except (OSError, ValueError) as exc:
            QtWidgets.QMessageBox.warning(self, '导出配置失败', str(exc))
            return
        self.status.setText(f'已导出配置 · {Path(path).name}')

    def import_config(self):
        default_dir = str(self.dialog_directory('import_config'))
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, '导入配置', default_dir, 'INI 配置 (*.ini)')
        if not path:
            return
        self.dialog_directories['import_config'] = str(Path(path).parent)
        try:
            config = load_config_ini(path)
        except (OSError, ValueError) as exc:
            QtWidgets.QMessageBox.warning(self, '导入配置失败', str(exc))
            return
        if self.busy:
            self.pending_config_import = (path, config)
            self.import_config_button.setEnabled(False)
            self.stop()
            self.status.setText('正在停止采集并导入配置…')
        else:
            self.finish_config_import(path, config)

    def finish_config_import(self, path, config):
        previous = self.capture_settings()
        try:
            self.resume_paused = False
            self.apply_settings(config)
        except (ValueError, TypeError, KeyError, RuntimeError, OverflowError) as exc:
            self.apply_settings(previous)
            QtWidgets.QMessageBox.warning(self, '导入配置失败', str(exc))
            return
        try:
            self.save_settings()
        except OSError as exc:
            QtWidgets.QMessageBox.warning(self, '配置已导入，保存失败', str(exc))
            return
        message = f'已导入配置 · {Path(path).name}'
        if self.symbols is None or config['svd'] and self.svd is None:
            message += ' · 请检查 AXF / ELF 或 SVD 路径'
        self.status.setText(message)

    def on_keil_path_changed(self):
        self.service.set_status(keil={'available': False, 'reason': '正在查找 Keil 工程。'})
        if self.keil_job is None:
            self.set_keil_result('')
        for button in (self.compile_button, self.download_button):
            button.setEnabled(False)
        self.keil_lookup_timer.start(250)

    def refresh_keil_buttons(self):
        try:
            project, target, reason = find_keil_project(self.elf_edit.text())
        except (OSError, RuntimeError, ValueError):
            project, target, reason = None, '', '无法访问固件路径或附近的工程目录。'
        executable = find_keil_executable() if project else None
        if project and executable is None:
            reason = '已找到工程，但未找到 Keil µVision（UV4.exe）。'
        self.keil_options = (project, target, executable) if project and executable else None
        available = self.keil_options is not None and not self.closing
        self.service.set_status(keil=dict(available=available, firmware=self.elf_edit.text().strip(),
                                          project=str(project) if project else None, target=target or None,
                                          reason=reason))
        enabled = available and self.keil_job is None
        for button in (self.compile_button, self.download_button):
            button.setEnabled(enabled)
            button.setToolTip(reason or f'{project}\n目标：{target or "Keil 当前目标"}')

    def set_keil_result(self, message, color='#51647e', details=''):
        self.keil_result.setText(message)
        self.keil_result.setStyleSheet(f'color:{color}; font-weight:600')
        self.keil_result.setToolTip(details or message)

    def start_keil(self, mode, job=None):
        if self.keil_job is not None or self.closing or self.pending_config_import:
            if job:
                self.service.set_keil_job(job['job_id'], state='failed', success=False, message='窗口当前无法执行 Keil 作业。')
            return
        self.refresh_keil_buttons()
        action = '编译' if mode == '-b' else '下载'
        if job:
            if self.keil_options is None or (
                    self.elf_edit.text().strip(), str(self.keil_options[0]), self.keil_options[1] or None
            ) != (job['firmware'], job['project'], job['target']):
                self.service.set_keil_job(job['job_id'], state='failed', success=False,
                                          message='提交后固件路径或 Keil 工程已变更。')
                return
        else:
            job, error = self.service.begin_keil_job('compile' if mode == '-b' else 'download')
            if not job:
                self.set_keil_result(f'{action}未启动', '#ad630d', error)
                return

        self.keil_log_dir = QtCore.QTemporaryDir()
        if not self.keil_log_dir.isValid():
            message = f'{action}失败 · 无法创建日志'
            self.service.set_keil_job(job['job_id'], state='failed', success=False, message=message)
            self.set_keil_result(message, '#cf4545')
            return

        self.keil_job_id = job['job_id']
        self.keil_job = (mode, *self.keil_options)
        self.keil_resume_paused = None
        if mode == '-f' and self.busy and self.stop_button.isEnabled():
            self.keil_resume_paused = self.paused
        self.elf_edit.setReadOnly(True)
        self.elf_edit.set_history_enabled(False)
        for button in (self.compile_button, self.download_button, self.start_button,
                       self.browse, self.import_config_button):
            button.setEnabled(False)
        if mode == '-f' and self.busy:
            message = '下载等待 J-Link 断开…'
            self.service.set_keil_job(self.keil_job_id, state='waiting_for_jlink', message=message)
            self.set_keil_result(message)
            self.keil_run_timer.start(15_000)
            self.stop()
        else:
            self.launch_keil()

    def launch_keil(self):
        mode, project, target, executable = self.keil_job
        self.keil_log_path = Path(self.keil_log_dir.filePath('keil.log'))
        arguments = [mode, str(project), '-j0', '-o', str(self.keil_log_path)]
        if target:
            arguments.extend(['-t', target])
        message = '正在编译…' if mode == '-b' else '正在下载…'
        self.service.set_keil_job(self.keil_job_id, state='running', message=message)
        self.set_keil_result(message)
        self.keil_run_timer.start(300_000 if mode == '-b' else 120_000)
        self.keil_process.setWorkingDirectory(str(project.parent))
        self.keil_process.start(str(executable), arguments)

    def on_keil_timeout(self):
        if self.keil_job[0] == '-f' and self.busy:
            self.finish_keil('下载失败 · J-Link 断开超时', '#cf4545', '请等待采集停止后再下载。')
            return
        action = '编译' if self.keil_job[0] == '-b' else '下载'
        message = f'{action}超时 · 等待 Keil 退出'
        self.service.set_keil_job(self.keil_job_id, state='timed_out', message=message)
        self.set_keil_result(message, '#ad630d')

    def on_keil_error(self, error):
        if error == QtCore.QProcess.ProcessError.FailedToStart:
            action = '编译' if self.keil_job[0] == '-b' else '下载'
            self.finish_keil(f'{action}失败 · 无法启动 Keil', '#cf4545', self.keil_process.errorString())

    def on_keil_finished(self, exit_code, exit_status):
        mode, project, target, _ = self.keil_job
        try:
            raw = self.keil_log_path.read_bytes()
            if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
                log = raw.decode('utf-16', errors='replace')
            else:
                try:
                    log = raw.decode('utf-8-sig')
                except UnicodeDecodeError:
                    log = raw.decode('mbcs' if sys.platform == 'win32' else 'utf-8', errors='replace')
        except OSError:
            log = ''
        log_tail = '\n'.join(log.splitlines()[-18:])
        details = f'{project}\n目标：{target or "Keil 当前目标"}\nKeil 退出码：{exit_code}'
        if log_tail:
            details += '\n\n' + log_tail
        result = dict(exit_code=exit_code, log_tail=log_tail, success=False)
        normal = exit_status == QtCore.QProcess.ExitStatus.NormalExit
        if mode == '-b':
            counts = KEIL_BUILD_COUNTS.findall(log)
            errors, warnings = map(int, counts[-1]) if counts else (None, None)
            if not normal or exit_code not in (0, 1) or errors:
                message, color = '编译失败', '#cf4545'
            elif errors is None:
                message, color = '编译结束 · 日志无错误统计', '#ad630d'
                result['success'] = None
            else:
                message, color = '编译完成', '#16a085' if not warnings else '#ad630d'
                result['success'] = True
            result.update(errors=errors, warnings=warnings)
            if errors is not None:
                message += f' · {errors} error, {warnings} warning'
        elif not normal or exit_code != 0 or re.search(r'(?im)\b(?:error\s*:|failed\b|failure\b)', log):
            message, color = '下载失败', '#cf4545'
        else:
            verified = re.search(r'\bVerify OK\b', log, re.I) is not None
            programmed = verified or re.search(r'\bProgramming Done\b', log, re.I) is not None
            if programmed:
                message, color = '下载成功', '#16a085'
                result.update(success=True, verified=True if verified else None)
            else:
                message, color = '下载结果未确认', '#ad630d'
                result['success'] = None
        self.finish_keil(message, color, details, **result)

    def finish_keil(self, message, color, details, success=False, **result):
        resume_paused = self.keil_resume_paused
        self.keil_resume_paused = None
        state = 'completed' if success else 'unconfirmed' if success is None else 'failed'
        self.service.set_keil_job(self.keil_job_id, state=state, success=success, message=message, **result)
        self.keil_job_id = None
        self.keil_run_timer.stop()
        self.keil_job = None
        self.keil_log_dir = None
        self.elf_edit.setReadOnly(False)
        self.elf_edit.set_history_enabled(not self.busy)
        self.browse.setEnabled(not self.busy)
        self.start_button.setEnabled(not self.busy)
        self.import_config_button.setEnabled(True)
        self.refresh_keil_buttons()
        self.set_keil_result(message, color, details)
        if success and resume_paused is not None:
            self.resume_paused = resume_paused
            self.start()
            if not self.busy:
                self.resume_paused = False

    def set_elf_history(self, paths):
        cleaned = []
        seen = set()
        for raw in paths or ():
            if not isinstance(raw, str):
                continue
            text = raw.strip()
            key = normalize_history_key(text)
            if text and key not in seen:
                seen.add(key)
                cleaned.append(os.path.normpath(text))
            if len(cleaned) >= MAX_ELF_HISTORY:
                break
        self.elf_history = cleaned

    def record_elf_history(self, path):
        text = str(path).strip()
        key = normalize_history_key(text)
        if not text:
            return
        normalized = os.path.normpath(text)
        remaining = [item for item in self.elf_history if normalize_history_key(item) != key]
        self.elf_history = [normalized] + remaining[:MAX_ELF_HISTORY - 1]

    def show_elf_history(self):
        if self.busy or self.keil_job is not None or self.elf_edit.isReadOnly():
            return
        menu = QtWidgets.QMenu(self)
        menu.setMinimumWidth(self.elf_edit.width())
        current_key = normalize_history_key(self.elf_edit.text())
        if not self.elf_history:
            empty_action = menu.addAction('暂无历史路径')
            empty_action.setEnabled(False)
        else:
            for path in self.elf_history:
                action = menu.addAction(path.replace('&', '&&'))
                action.setToolTip(path)
                if normalize_history_key(path) == current_key:
                    action.setCheckable(True)
                    action.setChecked(True)
                action.triggered.connect(lambda _checked=False, selected=path: self.apply_elf_path(selected))
        menu.exec(self.elf_edit.mapToGlobal(QtCore.QPoint(0, self.elf_edit.height() + 2)))

    def apply_elf_path(self, path):
        if self.busy or self.keil_job is not None or self.elf_edit.isReadOnly():
            return
        self.clear()
        self.elf_edit.setText(path)
        self.load_symbols()
        for i in range(self.tree.topLevelItemCount()):
            self.resolve_item(self.tree.topLevelItem(i))

    def choose_elf(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, '加载固件符号', self.elf_edit.text(), '固件 (*.axf *.elf);;全部文件 (*)')
        if path:
            self.apply_elf_path(path)

    def choose_dll(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, '加载 J-Link DLL', self.dll_edit.text(), '动态链接库 (*.dll);;全部文件 (*)')
        if path:
            self.dll_edit.setText(path)

    def load_symbols(self):
        try:
            path = self.elf_edit.text().strip()
            self.symbols = Symbols(path)
            self.record_elf_history(path)
            self.status.setText(f'已加载 {len(self.symbols.by_name):,} 个变量 · 启动时核对 Flash 与固件符号')
        except Exception as exc:
            self.symbols = None
            self.status.setText('符号加载失败：' + str(exc))
        self.publish_paths()

    def publish_paths(self):
        paths = dict(elf_path=self.elf_edit.text().strip(), dll_path=self.dll_edit.text().strip(),
                     loaded_elf_path=self.symbols.path if self.symbols is not None else None)
        self.service.set_status(paths=paths)
        return paths

    def apply_api_paths(self, paths):
        if self.busy or self.keil_job is not None or self.closing or self.pending_config_import:
            raise MemoryUnavailable('请等待 J-Link 停止采集及 Keil 作业或配置导入结束后再切换路径。')
        settings = {}
        symbols = None
        for field, key, extensions in (('elf_path', 'elf', ('.axf', '.elf')), ('dll_path', 'dll', ('.dll',))):
            if field not in paths:
                continue
            path = Path(paths[field])
            if not path.is_absolute() or path.suffix.lower() not in extensions or not path.is_file():
                raise ValueError(f'{field} 必须指向已存在的绝对路径（{" / ".join(extensions)}）。')
            settings[key] = str(path.resolve(strict=True))
        if 'elf' in settings:
            try:
                symbols = Symbols(settings['elf'])
            except Exception as exc:
                raise ValueError(f'固件符号加载失败：{exc}') from exc
        if 'dll' in settings:
            validate_jlink_dll(settings['dll'])
        self.save_settings(**settings)
        if symbols is not None:
            with QtCore.QSignalBlocker(self.elf_edit):
                self.elf_edit.setText(settings['elf'])
            self.reload_symbols_for_start(symbols)
            self.keil_lookup_timer.stop()
            self.set_keil_result('')
            self.refresh_keil_buttons()
        if 'dll' in settings:
            with QtCore.QSignalBlocker(self.dll_edit):
                self.dll_edit.setText(settings['dll'])
        self.status.setText('已加载并保存路径' +
                            (f' · {len(symbols.by_name):,} 个变量' if symbols is not None else ''))
        return self.publish_paths()

    def reload_symbols_for_start(self, symbols=None):
        saved_watch = [self.pack_item(self.tree.topLevelItem(index)) for index in range(self.tree.topLevelItemCount())]
        selected_path = self.item_path(self.tree.currentItem())
        scroll_position = (self.tree.horizontalScrollBar().value(), self.tree.verticalScrollBar().value())
        saved_curves = []
        for key, curve in self.curves.items():
            pair = self.items.get(key)
            if pair and pair[0].treeWidget() is self.tree:
                saved_curves.append(dict(path=self.item_path(pair[0]), x=list(curve['x']), y=list(curve['y']),
                                         color=curve['plot'].opts['pen'].color().name(), pane=curve['pane']))
        if symbols is None:
            symbols = Symbols(self.elf_edit.text().strip())
        self.symbols = symbols
        self.record_elf_history(self.elf_edit.text())
        for index, saved in enumerate(saved_watch):
            item = self.tree.topLevelItem(index)
            self.resolve_item(item)
            self.unpack_item(item, saved)
        for saved_curve in saved_curves:
            item = self.item_at_path(saved_curve['path'])
            key = item.data(0, ROLE) if item else None
            curve = self.curves.get(key)
            if curve:
                curve['x'].extend(saved_curve['x'])
                curve['y'].extend(saved_curve['y'])
                color = saved_curve['color']
                curve['pane'] = saved_curve['pane']
                curve['plot'].setPen(pg.mkPen(color, width=2))
                curve['mini'].setPen(pg.mkPen(color, width=1))
        self.chart.update_curve_visibility()
        self.sync_lower_chart()
        selected = self.item_at_path(selected_path)
        if selected:
            self.tree.setCurrentItem(selected)
        self.tree.horizontalScrollBar().setValue(scroll_position[0])
        self.tree.verticalScrollBar().setValue(scroll_position[1])
        self.update_plan()
        self.status.setText(f'已自动重新加载 AXF / ELF · {len(symbols.by_name):,} 个变量')

    def switch_watch_mode(self, index):
        if not hasattr(self, 'tree_stack'):
            return
        self.tree_stack.setCurrentIndex(index)
        registers = index == 1
        self.svd_button.setVisible(registers)
        self.footer_widget.setVisible(not registers)
        self.chart_hint.setText('勾选寄存器或位域绘图 · 滚轮缩放 / 拖动平移 · 取消勾选移除曲线'
                                if registers else '勾选 Watch 变量绘图 · 滚轮缩放 / 拖动平移 · 取消勾选移除曲线')
        self.update_plan()

    def choose_svd(self):
        start = str(self.svd.path if self.svd else DEFAULT_SVD)
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, '加载芯片 SVD', start,
                                                        'CMSIS-SVD (*.svd *.SVD);;全部文件 (*)')
        if path:
            self.load_svd(path)
            self.update_plan()

    def load_svd(self, path):
        try:
            database = SvdDatabase(path)
        except Exception as exc:
            self.status.setText('SVD 加载失败：' + str(exc))
            return False
        self.loading = True
        try:
            for i in range(self.register_tree.topLevelItemCount()):
                self.forget(self.register_tree.topLevelItem(i))
            self.register_tree.clear()
            self.svd = database
            for node in database.peripherals:
                item = QtWidgets.QTreeWidgetItem(self.register_tree, [node.name, '', '', ''])
                self.bind(item, node)
        finally:
            self.loading = False
        self.status.setText(f'已加载 {database.device_name} · {len(database.peripherals)} 个外设')
        return True

    def set_item_format(self, item, index):
        pair = self.items.get(item.data(0, ROLE))
        if not pair:
            return
        item.setData(0, ROLE + 9, index)
        if self.node_monitorable(pair[1]):
            raw_text = item.data(1, ROLE + 7)
            number = item.data(1, ROLE + 8)
            if isinstance(number, str):
                number = int(number)
            if raw_text is not None:
                item.setText(1, self.format_value(item, pair[1], raw_text, number))
        for child_index in range(item.childCount()):
            child = item.child(child_index)
            if child.data(0, ROLE) in self.items:
                self.set_item_format(child, index)

    def format_value(self, item, node, raw_text, number):
        if not isinstance(number, (int, float)) or isinstance(number, bool):
            return raw_text
        label = None
        if raw_text.endswith(')') and ' (' in raw_text:
            label = raw_text.rsplit(' (', 1)[0]
        value_format = item.data(0, ROLE + 9) or 0
        if value_format == 0:
            scale = item.data(0, SCALE_ROLE) or ''
            if scale:
                scaled = apply_scale(number, scale)
                value_text = f'{scaled:.6f}'.rstrip('0').rstrip('.')
                if value_text == '-0':
                    value_text = '0'
                return f'{label} ({value_text})' if label else value_text
            if not isinstance(number, int):
                return raw_text
            value_text = str(number)
        elif not isinstance(number, int):
            return raw_text
        else:
            if hasattr(node, 'kind'):
                bits = node.bit_width if node.kind == 'field' else node.bits
            elif node.bit_size:
                bits = node.bit_size
            else:
                bits = self.symbols.size(node) * 8
            bits = max(1, bits)
            value = number & ((1 << bits) - 1)
            if value_format == 1:
                value_text = f'0x{value:0{max(1, (bits + 3) // 4)}X}'
            else:
                data = value.to_bytes(max(1, (bits + 7) // 8), 'little')
                escaped = []
                escape_table = {0x09: r'\t', 0x0A: r'\n', 0x0D: r'\r'}
                for byte in data:
                    if byte in escape_table:
                        escaped.append(escape_table[byte])
                    elif 0x20 <= byte <= 0x7E and byte not in (0x27, 0x5C):
                        escaped.append(chr(byte))
                    elif byte == 0x27:
                        escaped.append(r"\'")
                    elif byte == 0x5C:
                        escaped.append(r'\\')
                    else:
                        escaped.append(f'\\x{byte:02X}')
                value_text = "'" + ''.join(escaped) + "'"
        return f'{label} ({value_text})' if label else value_text

    def node_database(self, node):
        return self.svd if hasattr(node, 'kind') else self.symbols

    def node_compound(self, node):
        database = self.node_database(node)
        return bool(database and database.compound(node))

    def node_type_name(self, node):
        database = self.node_database(node)
        return database.type_name(node) if database else ''

    def node_monitorable(self, node):
        if hasattr(node, 'kind'):
            return node.readable
        return not self.node_compound(node)

    def toggle_notes(self, checked=False):
        self.set_show_notes(bool(checked))

    def set_show_notes(self, visible):
        visible = bool(visible)
        with QtCore.QSignalBlocker(self.show_notes_button):
            self.show_notes_button.setChecked(visible)
        for tree in (self.tree, self.register_tree):
            tree.setColumnHidden(3, not visible)

    def update_item_tooltip(self, item):
        pair = self.items.get(item.data(0, ROLE))
        if not pair:
            return
        node = pair[1]
        description = getattr(node, 'description', '')
        scale = item.data(0, SCALE_ROLE) or ''
        tooltip = f'地址：0x{node.address:08X}'
        if description:
            tooltip += f'\n{description}'
        if scale:
            tooltip += f'\n系数：{scale}'
        item.setToolTip(0, tooltip)

    def refresh_item_display(self, item):
        pair = self.items.get(item.data(0, ROLE))
        if not pair or not self.node_monitorable(pair[1]):
            return
        raw_text = item.data(1, ROLE + 7)
        number = item.data(1, ROLE + 8)
        if isinstance(number, str):
            number = int(number)
        if raw_text is not None:
            item.setText(1, self.format_value(item, pair[1], raw_text, number))

    def set_item_scale(self, item, expression):
        scale = parse_scale(expression)
        with QtCore.QSignalBlocker(item.treeWidget()):
            item.setData(0, SCALE_ROLE, scale)
        self.update_item_tooltip(item)
        self.refresh_item_display(item)
        item.treeWidget().viewport().update()
        return scale

    def edit_scale(self, item):
        pair = self.items.get(item.data(0, ROLE))
        if not pair or not self.node_monitorable(pair[1]):
            return
        current = item.data(0, SCALE_ROLE) or ''
        symbol = self.full_name(item).strip()
        text, accepted = QtWidgets.QInputDialog.getText(
            self, '设置变量系数',
            f'{symbol}\n输入系数，如 *355、/355、*0.355（最多 6 位小数）\n留空或输入 1 清除系数',
            text=current)
        if not accepted:
            return
        try:
            scale = self.set_item_scale(item, text)
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(self, '系数格式无效', str(exc))
            return
        self.status.setText(f'已设置系数 · {symbol} {scale}' if scale else f'已清除系数 · {symbol}')

    def apply_api_watch_note(self, name, note, show_notes=None):
        if self.closing:
            raise MemoryUnavailable('J-Link Watch 正在关闭。')
        matches = []
        stack = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        while stack:
            item = stack.pop()
            if item.data(0, ROLE + 1) == 'page':
                continue
            if self.full_name(item).strip() == name:
                matches.append(item)
            stack.extend(item.child(i) for i in range(item.childCount()))
        if not matches:
            raise LookupError(f'Watch 中未找到变量：{name}')
        previous_notes = [item.text(3) for item in matches]
        previous_show = self.show_notes_button.isChecked()
        with QtCore.QSignalBlocker(self.tree):
            for item in matches:
                item.setText(3, note)
        if show_notes is not None:
            self.set_show_notes(show_notes)
        try:
            self.save_settings()
        except Exception:
            with QtCore.QSignalBlocker(self.tree):
                for item, previous in zip(matches, previous_notes):
                    item.setText(3, previous)
            if show_notes is not None:
                self.set_show_notes(previous_show)
            raise
        self.status.setText(f'已更新备注 · {name}')
        return {'success': True, 'name': name, 'note': note, 'updated': len(matches),
                'show_notes': self.show_notes_button.isChecked()}

    def apply_api_watch_scale(self, name, scale):
        if self.closing:
            raise MemoryUnavailable('J-Link Watch 正在关闭。')
        scale = parse_scale(scale)
        matches = []
        stack = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        while stack:
            item = stack.pop()
            if item.data(0, ROLE + 1) == 'page':
                continue
            if self.full_name(item).strip() == name:
                matches.append(item)
            stack.extend(item.child(i) for i in range(item.childCount()))
        if not matches:
            raise LookupError(f'Watch 中未找到变量：{name}')
        previous_scales = [str(item.data(0, SCALE_ROLE) or '') for item in matches]
        for item in matches:
            self.set_item_scale(item, scale)
        try:
            self.save_settings()
        except Exception:
            for item, previous in zip(matches, previous_scales):
                self.set_item_scale(item, previous)
            raise
        self.status.setText(f'已更新系数 · {name} {scale}' if scale else f'已清除系数 · {name}')
        return {'success': True, 'name': name, 'scale': scale, 'updated': len(matches)}

    def add_row(self, checked=False, name=None):
        selected = self.tree.currentItem()
        while selected and selected.parent():
            selected = selected.parent()
        index = self.tree.indexOfTopLevelItem(selected) + 1 if selected else self.tree.topLevelItemCount()
        if not self.restoring:
            index = max(index, self.pinned_watch_count())
        item = QtWidgets.QTreeWidgetItem([name or '', '', '', ''])
        item.setFlags(item.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
        self.tree.insertTopLevelItem(index, item)
        self.tree.setCurrentItem(item)
        if name:
            self.resolve_item(item)
        elif not self.restoring:
            self.tree.editItem(item, 0)
        return item

    def pinned_watch_count(self):
        return sum(bool(self.tree.topLevelItem(index).data(0, PIN_ROLE))
                   for index in range(self.tree.topLevelItemCount()))

    def toggle_watch_pin(self, item):
        source = self.tree.indexOfTopLevelItem(item)
        if source < 0:
            return
        pinned = not bool(item.data(0, PIN_ROLE))
        destination = 0 if pinned else self.pinned_watch_count() - 1
        with QtCore.QSignalBlocker(self.tree):
            item.setData(0, PIN_ROLE, pinned)
            if source != destination:
                expanded = []
                branch = [item]
                while branch:
                    node = branch.pop()
                    if node.isExpanded():
                        expanded.append(node)
                    branch.extend(node.child(index) for index in range(node.childCount()))
                self.tree.takeTopLevelItem(source)
                self.tree.insertTopLevelItem(destination, item)
                for node in expanded:
                    node.setExpanded(True)
        self.tree.setCurrentItem(item)
        self.tree.scrollToItem(item)
        self.update_plan()

    def forget(self, item):
        for i in range(item.childCount()):
            self.forget(item.child(i))
        key = item.data(0, ROLE)
        self.items.pop(key, None)
        self.remove_curve(key)

    def remove_row(self):
        item = self.tree.currentItem()
        if item is None:
            return
        self.forget(item)
        parent = item.parent()
        if parent:
            parent.takeChild(parent.indexOfChild(item))
        else:
            self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(item))
        self.update_plan()

    def clear_watch(self):
        self.loading = True
        try:
            for index in range(self.tree.topLevelItemCount() - 1, -1, -1):
                item = self.tree.topLevelItem(index)
                if not item.data(0, PIN_ROLE):
                    self.forget(item)
                    self.tree.takeTopLevelItem(index)
        finally:
            self.loading = False
        self.update_plan()
        self.status.setText('已清除未钉住的 Watch 变量')

    def bind(self, item, node):
        self.counter += 1
        key = self.counter
        item.setData(0, ROLE, key)
        inherited_format = item.parent().data(0, ROLE + 9) if item.parent() else 0
        item.setData(0, ROLE + 9, int(inherited_format or 0))
        self.items[key] = (item, node)
        item.setText(2, self.node_type_name(node))
        self.update_item_tooltip(item)
        if self.node_compound(node):
            item.setText(1, f'0x{node.address:08X}')
            item.setChildIndicatorPolicy(QtWidgets.QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
        if self.node_monitorable(node):
            item.setFlags(item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(0, QtCore.Qt.CheckState.Unchecked)
            item.setText(1, '—')
        elif hasattr(node, 'kind') and node.kind in ('register', 'field'):
            item.setText(1, '读取有副作用' if node.read_action else '只写')

    def resolve_item(self, item):
        self.loading = True
        try:
            self.forget(item)
            item.takeChildren()
            item.setData(0, ROLE + 4, False)
            item.setData(0, ROLE, None)
            item.setData(0, ROLE + 1, None)
            item.setData(0, QtCore.Qt.ItemDataRole.CheckStateRole, None)
            item.setChildIndicatorPolicy(QtWidgets.QTreeWidgetItem.ChildIndicatorPolicy.DontShowIndicator)
            item.setText(2, '')
            if not item.text(0).strip():
                item.setText(1, '')
                return
            if not self.symbols:
                raise ValueError('请先加载有效的 AXF / ELF')
            node = self.symbols.resolve(item.text(0).strip())
            self.bind(item, node)
            item.setData(0, ROLE + 3, item.text(0))
        except Exception as exc:
            item.setText(1, '无法解析')
            item.setToolTip(1, str(exc))
            self.status.setText(str(exc))
        finally:
            self.loading = False
            self.update_plan()

    def expand(self, item):
        if item.childCount() or item.data(0, ROLE + 4) is True:
            self.update_plan()
            return
        self.load_children(item, 0)

    def load_children(self, item, start):
        pair = self.items.get(item.data(0, ROLE))
        if not pair:
            return
        self.loading = True
        try:
            database = self.node_database(pair[1])
            children, total = database.children(pair[1], start)
            item.setData(0, ROLE + 4, True)
            for node in children:
                child = QtWidgets.QTreeWidgetItem(item, [node.name, '', '', ''])
                if item.treeWidget() is self.tree:
                    child.setFlags(child.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
                self.bind(child, node)
            if start + len(children) < total:
                more = QtWidgets.QTreeWidgetItem(item, [f'加载更多… ({start + len(children)}/{total})'])
                more.setData(0, ROLE + 1, 'page')
                more.setData(0, ROLE + 2, start + len(children))
        except Exception as exc:
            self.status.setText('展开失败：' + str(exc))
        finally:
            self.loading = False
            self.update_plan()

    def clicked(self, item, column):
        if item.data(0, ROLE + 1) == 'page':
            parent, start = item.parent(), item.data(0, ROLE + 2)
            parent.takeChild(parent.indexOfChild(item))
            self.load_children(parent, start)

    def full_name(self, item):
        text = item.text(0)
        while item.parent():
            item = item.parent()
            text = item.text(0) + ('' if text.startswith('[') else '.') + text
        return text

    def item_changed(self, item, column):
        if self.loading or column != 0:
            return
        key = item.data(0, ROLE)
        pair = self.items.get(key)
        if item.treeWidget() is self.tree and item.parent() is None and (not pair or item.text(0) != item.data(0, ROLE + 3)):
            self.resolve_item(item)
            self.loading = True
            item.setData(0, ROLE + 3, item.text(0))
            self.loading = False
            return
        if pair and self.node_monitorable(pair[1]):
            if item.checkState(0) == QtCore.Qt.CheckState.Checked:
                if key not in self.curves:
                    if len(self.curves) >= 32:
                        item.setCheckState(0, QtCore.Qt.CheckState.Unchecked)
                        self.status.setText('最多同时显示 32 条曲线，以限制绘图缓存。')
                        return
                    color = COLORS[len(self.curves) % len(COLORS)]
                    name = self.full_name(item)
                    self.curves[key] = dict(x=deque(maxlen=RECENT_POINTS), y=deque(maxlen=RECENT_POINTS),
                        name=name, pane=self.curve_destination,
                        plot=self.plot.plot([], [], pen=pg.mkPen(color, width=2)),
                        mini=self.timeline.plot([], [], pen=pg.mkPen(color, width=1)))
                    self.chart.update_curve_visibility()
            else:
                self.remove_curve(key)
            self.update_plan()

    def remove_curve(self, key):
        curve = self.curves.pop(key, None)
        if curve:
            self.plot.removeItem(curve['plot'])
            self.timeline.removeItem(curve['mini'])
            self.chart.update_curve_hover()

    def watch_double_clicked(self, item, column):
        if column == 1:
            self.edit_variable(item)
        elif column == 0 and item.parent() is not None and item.data(0, ROLE) in self.items:
            name = self.full_name(item).strip()
            QtWidgets.QApplication.clipboard().setText(name)
            self.status.setText(f'已复制变量名 · {name}')

    def edit_variable(self, item):
        pair = self.items.get(item.data(0, ROLE))
        if not pair or item.treeWidget() is not self.tree or not self.symbols:
            return
        if not self.stop_button.isEnabled() or not self.reset_button.isEnabled():
            self.status.setText('请先连接 J-Link 并等待当前操作完成。')
            return
        if self.variable_write is not None:
            self.status.setText('正在等待上一次变量写入结果。')
            return
        symbol = self.full_name(item).strip()
        try:
            node, _, _, _ = self.symbols.write_target(symbol)
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        session = self.reader.thread
        value, accepted = QtWidgets.QInputDialog.getText(
            self, '修改变量值', f'{symbol} · 0x{node.address:08X}\n当前显示：{item.text(1)}\n输入新值（十六进制使用 0x 前缀）')
        if not accepted:
            return
        if session is not self.reader.thread:
            self.status.setText('J-Link 连接已变更，请重新选择变量。')
            return
        try:
            future = self.reader.request_write(symbol, value)
        except MemoryUnavailable as exc:
            self.status.setText(str(exc))
            return
        self.variable_write = (future, symbol, time.monotonic() + MEMORY_TIMEOUT)
        self.status.setText(f'正在写入 {symbol}…')

    def refresh_variable_write(self):
        if self.variable_write is None:
            return
        future, symbol, deadline = self.variable_write
        if future.done():
            self.variable_write = None
            try:
                result = future.result()
            except Exception as exc:
                self.status.setText(f'{symbol} 写入失败：{exc}')
            else:
                self.status.setText(f'{symbol} = {result["text"]} · 已读回校验 {result["address"]}')
        elif time.monotonic() >= deadline:
            self.variable_write = None
            message = '写入仍在排队，已取消。' if future.cancel() else '写入结果未确认，请先读取变量确认当前值。'
            self.status.setText(f'{symbol}：{message}')

    def context_menu(self, tree, point):
        item = tree.itemAt(point)
        if not item:
            return
        tree.setCurrentItem(item)
        pair = self.items.get(item.data(0, ROLE))
        if not pair:
            return
        menu = QtWidgets.QMenu(self)
        if tree is self.tree:
            edit_action = menu.addAction('修改变量值…')
            edit_action.setEnabled(self.stop_button.isEnabled() and self.reset_button.isEnabled()
                                   and self.node_monitorable(pair[1]))
            edit_action.triggered.connect(lambda: self.edit_variable(item))
            current_scale = item.data(0, SCALE_ROLE) or ''
            scale_label = f'设置变量系数 ({current_scale})…' if current_scale else '设置变量系数…'
            scale_action = menu.addAction(scale_label)
            scale_action.setEnabled(self.node_monitorable(pair[1]))
            scale_action.triggered.connect(lambda: self.edit_scale(item))
            menu.addSeparator()
        decimal_action = menu.addAction('十进制')
        hex_action = menu.addAction('十六进制')
        ascii_action = menu.addAction('ASCII')
        for action in (decimal_action, hex_action, ascii_action):
            action.setCheckable(True)
        current = item.data(0, ROLE + 9) or 0
        decimal_action.setChecked(current == 0)
        hex_action.setChecked(current == 1)
        ascii_action.setChecked(current == 2)
        decimal_action.triggered.connect(lambda: self.set_item_format(item, 0))
        hex_action.triggered.connect(lambda: self.set_item_format(item, 1))
        ascii_action.triggered.connect(lambda: self.set_item_format(item, 2))
        menu.exec(tree.viewport().mapToGlobal(point))

    def update_plan(self, *_):
        if not self.symbols:
            return
        plan = []
        active_tree = self.tree_stack.currentWidget()
        for key, (item, node) in self.items.items():
            if not self.node_monitorable(node):
                continue
            visible = item.treeWidget() is active_tree
            parent = item.parent()
            while parent:
                if not parent.isExpanded():
                    visible = False
                    break
                parent = parent.parent()
            if visible or key in self.curves:
                plan.append((key, node))
        self.reader.set_plan(plan, self.interval.value() / 1000)
        self.service.set_status(active_variables=[self.full_name(self.items[key][0]) for key, _ in plan], interval_ms=self.interval.value())

    def start(self):
        if self.busy or self.keil_job is not None:
            return
        try:
            self.reload_symbols_for_start()
            self.publish_paths()
        except Exception as exc:
            message = 'AXF / ELF 自动重新加载失败：' + str(exc)
            self.status.setText(message)
            self.service.set_status(state='error', error=message)
            return
        if not Path(self.dll_edit.text().strip()).is_file():
            message = 'J-Link DLL 路径不存在。'
            self.status.setText(message)
            self.service.set_status(state='error', error=message)
            return
        self.busy = True
        self.paused = False
        self.state.setText('●  正在连接和核对固件')
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.browse.setEnabled(False)
        self.elf_edit.set_history_enabled(False)
        self.dll_browse.setEnabled(False)
        self.device_edit.setEnabled(False)
        self.dll_edit.setEnabled(False)
        self.update_plan()
        self.service.set_status(state='starting', error='')
        if self.keil_watch is not None:
            try:
                self.keil_watch.start()
            except OSError as exc:
                self.status.setText(f'Keil 下载联动不可用：{exc}')
        self.reader.start(self.device_edit.text().strip(), self.dll_edit.text().strip(), self.symbols)

    def on_connected(self, message):
        if self.reader.stop_event.is_set():
            return
        self.state.setText('●  正在采集')
        self.state.setStyleSheet('color:#16a085;font-weight:600')
        if self.keil_watch is not None and not self.keil_watch.hooks:
            message += ' · Keil 下载联动不可用'
        self.status.setText(message + ' · API ' + self.service.base_url)
        for pane in self.memory_panes:
            pane.set_connected(True)
        self.service.set_status(state='running', device=self.device_edit.text(), firmware=self.elf_edit.text())
        self.pause_button.setEnabled(True)
        self.reset_button.setEnabled(True)
        if self.resume_paused:
            self.resume_paused = False
            self.pause()
        if not any(c['x'] for c in self.curves.values()):
            self.origin = time.monotonic()

    def reset_chip(self):
        if self.closing or self.reset_pending or not self.reset_button.isEnabled():
            return False
        self.reset_pending = True
        self.reset_button.setEnabled(False)
        self.service.set_status(last_reset_result={'state': 'pending', 'timestamp': time.time()})
        self.reader.reset()
        self.status.setText('正在执行芯片复位…')
        return True

    def on_reset_finished(self, started_at, error):
        self.reset_pending = False
        self.reset_button.setEnabled(self.busy and self.stop_button.isEnabled() and not self.closing)
        result = {'state': 'failed' if error else 'completed', 'success': not error,
                  'started_at': started_at, 'timestamp': time.time()}
        if error:
            result['error'] = error
        self.service.set_status(last_reset_result=result)
        message = '芯片复位失败：' + error if error else '已执行芯片复位；若已有断点命中，CPU 仍可能暂停。'
        self.on_reader_message(message)

    def on_reader_message(self, message):
        self.status.setText(message)
        self.service.set_status(last_device_event=message, event_timestamp=time.time())

    def on_cpu_state(self, halted):
        self.service.set_status(cpu_halted=halted)
        if not self.paused:
            self.state.setText('●  采集中 · CPU 已暂停' if halted else '●  采集中 · CPU 运行中')

    def on_failure(self, message):
        self.service.set_status(state='error', error=message)
        self.state.setText('●  连接或采集失败')
        self.state.setStyleSheet('color:#cf4545;font-weight:600')
        self.status.setText(message)
        self.loading = True
        for item, node in self.items.values():
            if self.node_monitorable(node):
                item.setText(1, '读取失败')
                item.setToolTip(1, message)
        self.loading = False

    def on_stopped(self):
        if self.keil_watch is not None:
            self.keil_watch.close()
        if self.reset_pending:
            self.reset_pending = False
            self.service.set_status(last_reset_result={'state': 'failed', 'success': False,
                                                      'error': 'J-Link 已停止采集。', 'timestamp': time.time()})
        for pane in self.memory_panes:
            pane.set_connected(False)
        self.busy = False
        self.reset_button.setEnabled(False)
        self.service.set_status(state='stopped')
        self.start_button.setEnabled(self.keil_job is None)
        self.stop_button.setEnabled(False)
        self.pause_button.setEnabled(False)
        self.pause_button.setText('Ⅱ  暂停')
        self.browse.setEnabled(self.keil_job is None)
        self.elf_edit.set_history_enabled(self.keil_job is None)
        self.dll_browse.setEnabled(True)
        self.device_edit.setEnabled(True)
        self.dll_edit.setEnabled(True)
        self.paused = False
        self.resume_paused = False
        if '失败' not in self.state.text():
            self.state.setText('●  已停止 · 数值为最后采样')
            self.state.setStyleSheet('color:#67758b;font-weight:600')
        if self.pending_config_import:
            pending = self.pending_config_import
            self.pending_config_import = None
            self.import_config_button.setEnabled(True)
            if not self.closing:
                self.finish_config_import(*pending)
        self.draw()
        if self.keil_job is not None and self.keil_job[0] == '-f':
            self.launch_keil()
        if self.closing:
            QtCore.QTimer.singleShot(0, self.close)

    def stop_for_keil_download(self):
        if not self.busy:
            return
        self.stop()
        # Windows 的低级输入回调有时限，最多等半秒让采样线程关闭探针。
        thread = self.reader.thread
        if thread is not None:
            thread.join(timeout=.5)
        if thread is not None and thread.is_alive():
            self.status.setText('检测到 Keil 下载，正在释放 J-Link。若下载失败，请在停止后重试。')
        else:
            self.status.setText('Keil 下载已触发，J-Link 已停止采集。')

    def stop(self):
        for pane in self.memory_panes:
            pane.set_connected(False)
        self.reset_button.setEnabled(False)
        self.state.setText('●  正在停止')
        self.service.set_status(state='stopping')
        self.reader.stop()
        self.stop_button.setEnabled(False)

    def process_api_commands(self):
        command = self.service.take_command()
        while command is not None:
            action = command['action']
            if action == 'paths_load':
                future = command['future']
                if future.set_running_or_notify_cancel():
                    try:
                        future.set_result(self.apply_api_paths(command['paths']))
                    except Exception as exc:
                        future.set_exception(exc)
                command = self.service.take_command()
                continue
            if action == 'watch_note':
                future = command['future']
                if future.set_running_or_notify_cancel():
                    try:
                        future.set_result(self.apply_api_watch_note(command['name'], command['note'],
                                                                    command['show_notes']))
                    except Exception as exc:
                        future.set_exception(exc)
                command = self.service.take_command()
                continue
            if action == 'watch_scale':
                future = command['future']
                if future.set_running_or_notify_cancel():
                    try:
                        future.set_result(self.apply_api_watch_scale(command['name'], command['scale']))
                    except Exception as exc:
                        future.set_exception(exc)
                command = self.service.take_command()
                continue
            result = {'action': action, 'success': True, 'timestamp': time.time()}
            try:
                if action == 'start':
                    if self.keil_job is not None:
                        raise ValueError('Keil 正在编译或下载。')
                    if not self.busy and not self.closing:
                        self.start()
                elif action == 'stop':
                    self.keil_resume_paused = None
                    if self.busy:
                        self.stop()
                elif action == 'reset':
                    if not self.reset_chip():
                        raise ValueError('J-Link 未连接、正在停止或已有复位请求。')
                    result['state'] = 'pending'
                elif action in ('compile', 'download'):
                    job = command['job']
                    try:
                        self.start_keil('-b' if action == 'compile' else '-f', job)
                    except (OSError, RuntimeError, ValueError) as exc:
                        if self.keil_job_id == job['job_id']:
                            self.finish_keil('Keil 作业启动失败', '#cf4545', str(exc))
                        else:
                            self.service.set_keil_job(job['job_id'], state='failed', success=False, message=str(exc))
                        raise
                    result.update(job_id=job['job_id'], state=self.service.get_keil_status(job['job_id'])['job']['state'])
                    result['success'] = result['state'] not in ('failed', 'unconfirmed')
                elif action == 'watch_add':
                    name = command['name']
                    existing = next((self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())
                                     if self.tree.topLevelItem(i).text(0).strip() == name), None)
                    item = existing or self.add_row(name=name)
                    if item.data(0, ROLE) not in self.items:
                        raise ValueError(item.toolTip(1) or f'无法解析变量：{name}')
                    result['name'] = name
                    result['created'] = existing is None
                elif action == 'watch_remove':
                    name = command['name']
                    removed = 0
                    for index in range(self.tree.topLevelItemCount() - 1, -1, -1):
                        item = self.tree.topLevelItem(index)
                        if item.text(0).strip() == name:
                            self.forget(item)
                            self.tree.takeTopLevelItem(index)
                            removed += 1
                    if removed == 0:
                        raise ValueError(f'未找到变量：{name}')
                    self.update_plan()
                    result['name'] = name
                    result['removed'] = removed
            except Exception as exc:
                result['success'] = False
                result['error'] = str(exc)
                self.status.setText('API 命令失败：' + str(exc))
            self.service.set_status(last_api_result=result)
            command = self.service.take_command()

    def pause(self):
        self.paused = not self.paused
        self.pause_button.setText('▶  继续' if self.paused else 'Ⅱ  暂停')
        self.state.setText('●  曲线已暂停 · Watch 继续更新' if self.paused else '●  正在采集')

    def clear(self):
        if self.export_future is not None and not self.export_future.done():
            self.status.setText('数据正在导出，请在导出结束后清空。')
            return
        try:
            self.service.clear()
        except Exception as exc:
            self.status.setText(f'清空历史缓存失败：{exc}')
            return
        for pane in self.chart_panes:
            pane.clear_view()
        self.origin = time.monotonic()
        self.cache_label_updated_at = 0
        for curve in self.curves.values():
            curve['x'].clear()
            curve['y'].clear()

    def reset_view(self):
        self.sync_lower_chart()
        for pane in self.chart_panes:
            pane.reset_view()

    def on_sample(self, timestamp, results):
        self.on_samples([(timestamp, results)])

    def on_samples(self, samples):
        latest = {}
        names = {}
        rows = []
        first_elapsed = None
        wall_offset = time.time() - time.monotonic()
        for timestamp, results in samples:
            elapsed = timestamp - self.origin
            if elapsed < 0:
                continue
            if first_elapsed is None:
                first_elapsed = elapsed
            last_elapsed = elapsed
            for key, text, number in results:
                pair = self.items.get(key)
                if pair is not None:
                    item, _ = pair
                    if key not in names:
                        names[key] = self.full_name(item).strip()
                    latest[key] = (text, number)
                    if number is not None:
                        rows.append((wall_offset + timestamp, elapsed, names[key], number))
                curve = self.curves.get(key)
                if curve is not None and number is not None:
                    scaled = apply_scale(number, pair[0].data(0, SCALE_ROLE) or '') if pair is not None else number
                    curve['x'].append(elapsed)
                    curve['y'].append(scaled)
        if first_elapsed is None:
            return

        self.loading = True
        values = []
        tooltip = f'最近采样：{time.strftime("%H:%M:%S")}'
        try:
            for key, (text, number) in latest.items():
                item, node = self.items[key]
                display_text = self.format_value(item, node, text, number)
                if item.data(1, ROLE + 7) != text:
                    item.setData(1, ROLE + 7, text)
                # Qt 的整数存储为有符号 64 位，超出的无符号数保留十进制文本。
                stored_number = number
                if isinstance(number, int) and number >= 1 << 63:
                    stored_number = str(number)
                if item.data(1, ROLE + 8) != stored_number:
                    item.setData(1, ROLE + 8, stored_number)
                values.append((names[key], display_text, number, node.address, item.text(2)))
                if item.text(1) != display_text:
                    item.setText(1, display_text)
                if item.toolTip(1) != tooltip:
                    item.setToolTip(1, tooltip)
        finally:
            self.loading = False
        try:
            self.service.append_batch(rows, first_elapsed, last_elapsed, wall_offset + self.origin + last_elapsed, values)
        except Exception as exc:
            self.status.setText('历史缓存失败：' + str(exc))
            self.stop()

    def draw(self):
        self.finish_data_export()
        self.process_api_commands()
        for pane in self.memory_panes:
            pane.refresh_memory_view()
        self.refresh_variable_write()
        now = time.monotonic()
        if now - self.cache_label_updated_at >= 1:
            self.cache_label.setText(f'历史缓存 {self.service.cache_bytes() / 1000000:.2f} / 500 MB · 关闭清除 · 本机数据接口 {self.service.base_url}')
            self.cache_label_updated_at = now
        if not self.lower_chart.isHidden():
            self.sync_lower_chart()
        for pane in self.chart_panes:
            if not pane.isHidden():
                if not self.paused:
                    pane.draw()

    def closeEvent(self, event):
        if self.export_future is not None and not self.export_future.done():
            self.status.setText('数据正在导出，请在导出结束后关闭。')
            event.ignore()
            return
        if self.service.active_keil_job is not None:
            self.status.setText('Keil 正在执行，请等待编译或下载结束后再关闭。')
            event.ignore()
            return
        if not self.settings_saved_on_close:
            try:
                self.clearFocus()
                self.save_settings()
                self.settings_saved_on_close = True
            except OSError as exc:
                self.status.setText('设置保存失败：' + str(exc))
                event.ignore()
                return
        if not self.service.suspend_keil_commands():
            self.settings_saved_on_close = False
            self.status.setText('Keil 正在执行，请等待编译或下载结束后再关闭。')
            event.ignore()
            return
        if self.busy:
            self.closing = True
            self.stop()
            self.status.setText('正在断开 J-Link 并清除历史缓存…')
            event.ignore()
            return
        self.service.set_status(keil={'available': False, 'reason': 'J-Link Watch 正在关闭。'})
        self.refresh_timer.stop()
        self.history_pool.shutdown(wait=True, cancel_futures=True)
        self.export_pool.shutdown(wait=True, cancel_futures=True)
        self.service.close()
        event.accept()


if __name__ == '__main__':
    app = QtWidgets.QApplication(sys.argv)
    instance_lock = QtCore.QLockFile(str(ROOT / 'instance.lock'))
    if not instance_lock.tryLock(100):
        QtWidgets.QMessageBox.information(None, 'J-Link Watch', '软件已在运行，请使用现有窗口。')
        sys.exit(0)
    window = Window()
    if window.open_maximized:
        window.showMaximized()
    else:
        window.show()
    if '--start' in sys.argv or '--smoke-test' in sys.argv:
        for index in range(min(2, window.tree.topLevelItemCount())):
            item = window.tree.topLevelItem(index)
            if item.data(0, ROLE) in window.items and not window.symbols.compound(window.items[item.data(0, ROLE)][1]):
                item.setCheckState(0, QtCore.Qt.CheckState.Checked)
        QtCore.QTimer.singleShot(200, window.start)
    if '--smoke-test' in sys.argv:
        def finish_smoke():
            result = dict(window.service.status, samples=sum(len(c['x']) for c in window.curves.values()))
            (ROOT / 'smoke_result.json').write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
            window.grab().save(str(ROOT / 'smoke_preview.png'))
            window.close()
        QtCore.QTimer.singleShot(6500, finish_smoke)
    sys.exit(app.exec())
