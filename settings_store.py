import configparser
import json
import math
import os
import re
from io import StringIO
from pathlib import Path
from PySide6 import QtCore
import pyqtgraph as pg

ROLE = QtCore.Qt.ItemDataRole.UserRole
PIN_ROLE = ROLE + 10
SCALE_ROLE = ROLE + 11
SCALE_PATTERN = re.compile(r'^([*/])\s*([+-]?(?:\d+(?:\.\d{1,6})?|\.\d{1,6}))$')


def parse_scale(expression):
    if expression is None:
        return ''
    if not isinstance(expression, str):
        raise ValueError('系数必须是字符串，例如 *355、/355、*0.355。')
    text = expression.strip()
    if not text or text == '1':
        return ''
    match = SCALE_PATTERN.fullmatch(text)
    if not match:
        raise ValueError('系数格式无效：请使用 *数值 或 /数值（如 *355、/355、*0.355），最多支持 6 位小数。')
    operator, number_text = match.groups()
    value = float(number_text)
    if not math.isfinite(value) or value == 0:
        raise ValueError('系数不能为 0 或无穷大。')
    if value == 1.0:
        return ''
    sign = '-' if number_text.startswith('-') else ''
    unsigned = number_text.lstrip('+-')
    if '.' in unsigned:
        integer, fraction = unsigned.split('.', 1)
        fraction = fraction.rstrip('0')
        unsigned = f'{integer or "0"}.{fraction}' if fraction else (integer or '0')
    else:
        unsigned = unsigned.lstrip('0') or '0'
    return f'{operator}{sign}{unsigned}'


def apply_scale(number, scale):
    if not scale or not isinstance(number, (int, float)) or isinstance(number, bool):
        return number
    factor = float(scale[1:])
    return number * factor if scale[0] == '*' else number / factor
INI_SECTIONS = {
    'Device': ('elf', 'dll', 'device', 'interval', 'svd'),
    'Watch': ('watch', 'register_watch', 'watch_mode', 'selected', 'scroll', 'header', 'register_header'),
    'Display': ('display_mode', 'curve_destination', 'chart_views', 'curves', 'geometry', 'maximized', 'splitter'),
    'Memory': ('memory_views',),
}


def save_config_ini(path, config):
    ini = configparser.ConfigParser(interpolation=None)
    ini['JLinkWatch'] = {'format': '1'}
    for section, fields in INI_SECTIONS.items():
        ini[section] = {field: json.dumps(config[field], ensure_ascii=False, allow_nan=False, indent=2)
                        for field in fields}
    ini['Watch']['show_notes'] = json.dumps(bool(config.get('show_notes', False)), ensure_ascii=False)
    file = QtCore.QSaveFile(str(path))
    if not file.open(QtCore.QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(file.errorString())
    stream = StringIO()
    ini.write(stream)
    data = stream.getvalue().encode('utf-8')
    if file.write(data) != len(data) or not file.commit():
        raise OSError(file.errorString())


def watch_entry_valid(entry):
    if not isinstance(entry, dict) or not isinstance(entry.get('name'), str):
        return False
    children = entry.get('children', [])
    offset = entry.get('next_offset')
    if not isinstance(entry.get('note', ''), str):
        return False
    try:
        parse_scale(entry.get('scale', ''))
    except ValueError:
        return False
    return (type(entry.get('format', 0)) is int and 0 <= entry.get('format', 0) <= 2
            and all(type(entry.get(flag, False)) is bool for flag in ('expanded', 'pinned', 'checked', 'loaded'))
            and (offset is None or type(offset) is int and 0 <= offset <= 100000)
            and isinstance(children, list) and all(watch_entry_valid(child) for child in children))


def path_valid(path):
    return (path is None or isinstance(path, list) and len(path) >= 2
            and path[0] in ('variable', 'register') and type(path[1]) is int and path[1] >= 0
            and all(isinstance(part, str) for part in path[2:]))


def pair_valid(pair):
    return (isinstance(pair, list) and len(pair) == 2
            and all(type(value) in (int, float) and math.isfinite(value) for value in pair))


def size_pair_valid(pair):
    return (isinstance(pair, list) and len(pair) == 2
            and all(type(value) is int and 0 <= value <= 2147483647 for value in pair))


def load_config_ini(path):
    ini = configparser.ConfigParser(interpolation=None)
    try:
        with Path(path).open(encoding='utf-8-sig') as handle:
            ini.read_file(handle)
        if ini.get('JLinkWatch', 'format', fallback='') != '1':
            raise ValueError('不是受支持的 J-Link Watch INI 配置。')
        config = {field: json.loads(ini[section][field]) for section, fields in INI_SECTIONS.items() for field in fields}
        if ini.has_option('Watch', 'show_notes'):
            show_notes = json.loads(ini.get('Watch', 'show_notes'))
            if type(show_notes) is not bool:
                raise ValueError('配置字段 show_notes 必须是布尔值。')
            config['show_notes'] = show_notes
        else:
            config['show_notes'] = False
        for field in ('elf', 'dll', 'device', 'svd', 'geometry', 'header', 'register_header'):
            if not isinstance(config[field], str):
                raise ValueError(f'配置字段 {field} 必须是文本。')
        for field, low, high in (('interval', 1, 5000), ('watch_mode', 0, 1), ('display_mode', 0, 4),
                                 ('curve_destination', 0, 1)):
            if type(config[field]) is not int or not low <= config[field] <= high:
                raise ValueError(f'配置字段 {field} 超出范围。')
        for field in ('watch', 'register_watch'):
            if not isinstance(config[field], list) or not all(watch_entry_valid(entry) for entry in config[field]):
                raise ValueError(f'配置字段 {field} 不合法。')
        scroll = config['scroll']
        if (not path_valid(config['selected']) or not size_pair_valid(config['splitter'])
                or not isinstance(scroll, dict) or not all(size_pair_valid(scroll.get(key)) for key in ('variable', 'register'))):
            raise ValueError('Watch 选中项、滚动位置或分栏尺寸不合法。')
        if type(config['maximized']) is not bool:
            raise ValueError('窗口最大化设置不合法。')
        views = config['chart_views']
        if (not isinstance(views, list) or len(views) != 2
                or not all(isinstance(view, dict) and pair_valid(view.get('region')) and
                           pair_valid(view.get('x')) and pair_valid(view.get('y'))
                           and all(type(view.get(flag)) is bool for flag in ('follow', 'auto_y')) for view in views)):
            raise ValueError('曲线视图设置不合法。')
        curves = config['curves']
        if (not isinstance(curves, list) or not all(isinstance(curve, dict)
                and path_valid(curve.get('path')) and isinstance(curve.get('color'), str)
                and curve.get('pane') in (0, 1) for curve in curves)):
            raise ValueError('曲线分组设置不合法。')
        memories = config['memory_views']
        if (not isinstance(memories, list) or len(memories) != 2
                or not all(isinstance(view, dict) and isinstance(view.get('target'), str) and len(view['target']) <= 256
                           and type(view.get('length')) is int and 0 <= view['length'] <= 4096
                           and type(view.get('offset')) is int and 0 <= view['offset'] < (1 << 32)
                           and (view.get('count') is None or type(view['count']) is int and 1 <= view['count'] <= 4096)
                           for view in memories)):
            raise ValueError('地址窗格设置不合法。')
    except (configparser.Error, KeyError, RecursionError, OverflowError) as exc:
        raise ValueError('INI 配置格式不完整或字段不合法。') from exc
    return config


class SettingsMixin:
    def item_path(self, item):
        if item is None:
            return None
        names = []
        while item.parent():
            names.insert(0, item.text(0))
            item = item.parent()
        tree = item.treeWidget()
        source = 'register' if tree is self.register_tree else 'variable'
        return [source, tree.indexOfTopLevelItem(item)] + names

    def item_at_path(self, path):
        if not path:
            return None
        if isinstance(path[0], int):
            tree, index, names = self.tree, path[0], path[1:]
        elif len(path) >= 2 and path[0] in ('variable', 'register'):
            tree = self.register_tree if path[0] == 'register' else self.tree
            index, names = path[1], path[2:]
        else:
            return None
        item = tree.topLevelItem(index)
        for name in names:
            if item is None:
                return None
            item = next((item.child(i) for i in range(item.childCount()) if item.child(i).text(0) == name), None)
        return item

    def pack_item(self, item):
        children = []
        next_offset = None
        for i in range(item.childCount()):
            child = item.child(i)
            if child.data(0, ROLE + 1) == 'page':
                next_offset = child.data(0, ROLE + 2)
            else:
                children.append(self.pack_item(child))
        return dict(name=item.text(0), expanded=item.isExpanded(),
                    pinned=bool(item.data(0, PIN_ROLE)),
                    checked=item.checkState(0) == QtCore.Qt.CheckState.Checked,
                    format=int(item.data(0, ROLE + 9) or 0),
                    note=item.text(3),
                    scale=str(item.data(0, SCALE_ROLE) or ''),
                    loaded=bool(item.childCount()) or item.data(0, ROLE + 4) is True,
                    next_offset=next_offset, children=children)

    def unpack_item(self, item, saved):
        if isinstance(saved.get('note'), str):
            with QtCore.QSignalBlocker(item.treeWidget()):
                item.setText(3, saved['note'])
        if 'scale' in saved:
            scale = parse_scale(saved.get('scale', ''))
            with QtCore.QSignalBlocker(item.treeWidget()):
                item.setData(0, SCALE_ROLE, scale)
            if hasattr(self, 'update_item_tooltip'):
                self.update_item_tooltip(item)
        if saved.get('pinned') and item.treeWidget() is self.tree and item.parent() is None:
            with QtCore.QSignalBlocker(self.tree):
                item.setData(0, PIN_ROLE, True)
        item.setData(0, ROLE + 9, int(saved.get('format', 0)))
        if saved.get('loaded') and item.data(0, ROLE) in self.items:
            node = self.items[item.data(0, ROLE)][1]
            if self.node_compound(node):
                wanted = saved.get('children', [])
                next_offset = saved.get('next_offset')
                database = self.node_database(node)
                _, total = database.children(node, 0, 0)
                stop = total if next_offset is None else min(next_offset, total)
                for offset in range(0, stop, 128):
                    for i in range(item.childCount() - 1, -1, -1):
                        if item.child(i).data(0, ROLE + 1) == 'page':
                            item.takeChild(i)
                    self.load_children(item, offset)
                names = {child['name'] for child in wanted}
                for i in range(item.childCount() - 1, -1, -1):
                    child = item.child(i)
                    if child.data(0, ROLE + 1) != 'page' and child.text(0) not in names:
                        self.forget(child)
                        item.takeChild(i)
                for saved_child in wanted:
                    child = next((item.child(i) for i in range(item.childCount()) if item.child(i).text(0) == saved_child['name']), None)
                    if child:
                        self.unpack_item(child, saved_child)
                item.setData(0, ROLE + 4, True)
        if saved.get('checked') and item.data(0, ROLE) in self.items:
            node = self.items[item.data(0, ROLE)][1]
            if self.node_monitorable(node):
                item.setCheckState(0, QtCore.Qt.CheckState.Checked)
        item.setExpanded(bool(saved.get('expanded')))

    def capture_settings(self):
        svd_path = self.saved_config.get('svd', '')
        if self.svd:
            svd_path = str(self.svd.path)
            if self.svd.path.resolve().parent == self.default_svd.resolve().parent:
                svd_path = 'bundled:' + self.svd.path.name
        active_tree = self.tree_stack.currentWidget()
        return dict(version=5, elf=self.elf_edit.text(), elf_history=list(self.elf_history), dll=self.dll_edit.text(),
                      device=self.device_edit.text(), interval=self.interval.value(),
                      watch=[self.pack_item(self.tree.topLevelItem(i)) for i in range(self.tree.topLevelItemCount())],
                      svd=svd_path,
                      register_watch=[self.pack_item(self.register_tree.topLevelItem(i)) for i in range(self.register_tree.topLevelItemCount())],
                      watch_mode=self.watch_mode.currentIndex(),
                      show_notes=self.show_notes_button.isChecked(),
                      display_mode=self.display_mode.currentIndex(), curve_destination=self.curve_destination,
                      chart_views=[dict(follow=pane.follow.isChecked(), region=list(pane.region.getRegion()),
                                        x=pane.plot.viewRange()[0], y=pane.plot.viewRange()[1],
                                        auto_y=bool(pane.plot.getViewBox().autoRangeEnabled()[1]))
                                   for pane in self.chart_panes],
                      memory_views=[dict(target=pane.memory_target.text(), length=pane.memory_length.value(),
                                         offset=pane.memory_offset, count=pane.memory_count)
                                    for pane in self.memory_panes],
                      follow=self.follow.isChecked(), region=list(self.region.getRegion()),
                      view=self.plot.viewRange(), auto_y=bool(self.plot.getViewBox().autoRangeEnabled()[1]),
                      geometry=bytes(self.saveGeometry().toBase64()).decode('ascii'),
                      maximized=self.isMaximized(), splitter=self.splitter.sizes(),
                      header=bytes(self.tree.header().saveState().toBase64()).decode('ascii'),
                      register_header=bytes(self.register_tree.header().saveState().toBase64()).decode('ascii'),
                      selected=self.item_path(active_tree.currentItem()),
                      scroll=dict(variable=[self.tree.horizontalScrollBar().value(), self.tree.verticalScrollBar().value()],
                                  register=[self.register_tree.horizontalScrollBar().value(), self.register_tree.verticalScrollBar().value()]),
                      resume_sampling=bool(self.busy), paused=bool(self.paused),
                      curves=[dict(path=self.item_path(self.items[key][0]),
                                   color=curve['plot'].opts['pen'].color().name(), pane=curve['pane']) for key, curve in self.curves.items()])
    def save_settings(self, **overrides):
        # 配置采用原子替换，采样数据不写入配置文件。
        config = self.capture_settings()
        config.update(overrides)
        config['dialog_directories'] = self.dialog_directories
        target = self.settings_path
        temporary = target.with_suffix('.json.tmp')
        temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(temporary, target)
        return config

    def restore(self):
        config = {}
        try:
            config = json.loads(self.settings_path.read_text(encoding='utf-8'))
            if not isinstance(config, dict):
                config = {}
        except (OSError, ValueError):
            pass
        directories = config.get('dialog_directories')
        self.dialog_directories = directories if isinstance(directories, dict) else {}
        self.apply_settings(config)

    def apply_settings(self, config):
        self.restoring = True
        try:
            self.rebuild_from_settings(config)
        finally:
            self.restoring = False
        self.update_plan()

    def rebuild_from_settings(self, config):
        self.saved_config = config
        for tree in (self.tree, self.register_tree):
            for index in range(tree.topLevelItemCount()):
                self.forget(tree.topLevelItem(index))
            tree.clear()
        self.svd = None
        if 'elf_history' in config:
            self.set_elf_history(config.get('elf_history'))
        self.elf_edit.setText(config.get('elf', self.default_elf))
        self.device_edit.setText(config.get('device', 'GD32F303VG'))
        self.dll_edit.setText(config.get('dll', self.default_dll))
        self.interval.setValue(config.get('interval', 100))
        if self.elf_edit.text().strip():
            self.load_symbols()
        svd_path = config.get('svd', 'bundled:' + self.default_svd.name)
        if isinstance(svd_path, str) and svd_path.startswith('bundled:'):
            svd_path = self.default_svd.parent / svd_path.split(':', 1)[1]
        if svd_path and Path(svd_path).is_file():
            self.load_svd(svd_path)
        for saved in config.get('watch', getattr(self, 'initial_watch', [])):
            if isinstance(saved, str):
                saved = dict(name=saved)
            item = self.add_row(name=saved.get('name', ''))
            self.unpack_item(item, saved)
        saved_registers = {saved.get('name'): saved for saved in config.get('register_watch', []) if isinstance(saved, dict)}
        for i in range(self.register_tree.topLevelItemCount()):
            item = self.register_tree.topLevelItem(i)
            if item.text(0) in saved_registers:
                self.unpack_item(item, saved_registers[item.text(0)])
        ordered = {}
        for series in config.get('curves', []):
            item = self.item_at_path(series.get('path'))
            key = item.data(0, ROLE) if item else None
            if key in self.curves:
                curve = self.curves[key]
                color = series.get('color', '#2563eb')
                curve['pane'] = int(series.get('pane') == 1)
                curve['plot'].setPen(pg.mkPen(color, width=2))
                curve['mini'].setPen(pg.mkPen(color, width=1))
                ordered[key] = curve
        ordered.update(self.curves)
        self.curves.clear()
        self.curves.update(ordered)
        self.chart.update_curve_visibility()
        self.open_maximized = bool(config.get('maximized', True))
        if config.get('geometry'):
            self.restoreGeometry(QtCore.QByteArray.fromBase64(config['geometry'].encode('ascii')))
        for pane, saved in zip(self.memory_panes, config.get('memory_views', [])):
            pane.memory_target.setText(saved['target'])
            pane.memory_length.setValue(saved['length'])
            pane.invalidate_memory_view()
            pane.memory_offset, pane.memory_count = saved['offset'], saved['count']
        self.apply_view_settings()

    def apply_view_settings(self):
        config = self.saved_config
        self.loading = True
        try:
            if config.get('splitter'):
                self.splitter.setSizes(config['splitter'])
            if config.get('header'):
                self.tree.header().restoreState(QtCore.QByteArray.fromBase64(config['header'].encode('ascii')))
            if config.get('register_header'):
                self.register_tree.header().restoreState(QtCore.QByteArray.fromBase64(config['register_header'].encode('ascii')))
            self.set_show_notes(bool(config.get('show_notes', False)))
            self.watch_mode.setCurrentIndex(config.get('watch_mode', 0))
            self.display_mode.setCurrentIndex(config.get('display_mode', 0))
            self.set_curve_destination(config.get('curve_destination', 0))
            self.follow.setChecked(bool(config.get('follow', True)))
            if config.get('region'):
                self.region.setRegion(config['region'])
            if config.get('view'):
                self.plot.setRange(xRange=config['view'][0], yRange=config['view'][1], padding=0)
            self.plot.enableAutoRange(axis='y', enable=bool(config.get('auto_y', True)))
            for pane, view in zip(self.chart_panes, config.get('chart_views', [])):
                pane.follow.setChecked(bool(view.get('follow', True)))
                pane.region.setRegion(view['region'])
                pane.plot.setRange(xRange=view['x'], yRange=view['y'], padding=0)
                pane.plot.enableAutoRange(axis='y', enable=bool(view.get('auto_y', True)))
                pane.history_dirty = not pane.follow.isChecked()
            selected = self.item_at_path(config.get('selected'))
            if selected:
                selected.treeWidget().setCurrentItem(selected)
            scroll = config.get('scroll', [0, 0])
            if isinstance(scroll, dict):
                variable_scroll = scroll.get('variable', [0, 0])
                register_scroll = scroll.get('register', [0, 0])
            else:
                variable_scroll, register_scroll = scroll, [0, 0]
            self.tree.horizontalScrollBar().setValue(variable_scroll[0])
            self.tree.verticalScrollBar().setValue(variable_scroll[1])
            self.register_tree.horizontalScrollBar().setValue(register_scroll[0])
            self.register_tree.verticalScrollBar().setValue(register_scroll[1])
        finally:
            self.loading = False

    def finish_restore(self):
        self.apply_view_settings()
        self.resume_paused = bool(self.saved_config.get('paused'))
        if self.saved_config.get('resume_sampling'):
            self.start()
