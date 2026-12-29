import sys
import tempfile
import time
import threading
import json
import urllib.request
import urllib.error
from pathlib import Path
from shutil import copyfile
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parent / 'deps'))
import app as module
from app import QtWidgets, QtCore, Symbols
from data_service import DataService

import os
fixture = os.environ.get('JW_TEST_ELF')
if not fixture or not Path(fixture).is_file():
    raise SystemExit('请设置 JW_TEST_ELF，指向测试使用的 AXF / ELF。')
module.DEFAULT_ELF = str(Path(fixture).resolve())
module.DEFAULT_DLL = os.environ.get('JLINK_WATCH_TEST_DLL', '')

module.Window.initial_watch = ['rx_write', 'rx_read', 'samples']
app = QtWidgets.QApplication([])
original_root = module.ROOT
scratch = Path(tempfile.mkdtemp(prefix='qa_', dir=original_root))
module.ROOT = scratch

def pump(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(.01)

w = module.Window()
assert len(w.symbols.by_name) > 100
write = w.tree.topLevelItem(0)
read = w.tree.topLevelItem(1)
write.setCheckState(0, QtCore.Qt.CheckState.Checked)
read.setCheckState(0, QtCore.Qt.CheckState.Checked)
assert len(w.curves) == 2
write.setCheckState(0, QtCore.Qt.CheckState.Unchecked)
assert len(w.curves) == 1
write.setCheckState(0, QtCore.Qt.CheckState.Checked)
w.tree.setCurrentItem(write)
blank = w.add_row()
assert w.tree.topLevelItem(1) is blank
blank.setText(0, 'samples[3]')
assert w.items[blank.data(0, module.ROLE)][1].address == w.symbols.resolve('samples[3]').address
w.remove_row()
assert w.tree.topLevelItem(1) is read
array = w.tree.topLevelItem(2)
array.setExpanded(True)
assert array.childCount() == 5
struct = w.add_row(name='packet')
struct.setExpanded(True)
assert struct.childCount() >= 5
member_array = next(struct.child(i) for i in range(struct.childCount()) if struct.child(i).text(0) == 'Data') if any(struct.child(i).text(0)=='Data' for i in range(struct.childCount())) else None
if member_array:
    member_array.setExpanded(True)
    assert member_array.childCount() > 0
keys = [write.data(0, module.ROLE), read.data(0, module.ROLE)]
w.on_sample(time.monotonic(), [(keys[0], '7', 7), (keys[1], '6', 6)])
w.draw()
w.pause()
before = list(w.curves[keys[0]]['plot'].getData()[1])
w.on_sample(time.monotonic(), [(keys[0], '8', 8)])
w.draw()
assert list(w.curves[keys[0]]['plot'].getData()[1]) == before
assert write.text(1) == '8'
w.pause();w.draw()
assert w.curves[keys[0]]['plot'].getData()[1][-1] == 8
w.follow.setChecked(False)
w.plot.setXRange(1000, 1010, padding=0)
w.plot.setYRange(1000, 1010, padding=0)
w.reset_view()
x_range, y_range = w.plot.viewRange()
assert w.follow.isChecked()
assert x_range[0] < 1 and x_range[1] >= 10
assert y_range[0] <= 8 <= y_range[1]
try:
    urllib.request.urlopen(w.service.base_url + '/api/status')
    raise AssertionError('API accepted request without token')
except urllib.error.HTTPError as exc:
    assert exc.code == 401
req=urllib.request.Request(w.service.base_url+'/api/history?variable=rx_write',headers={'X-JLinkWatch-Token':w.service.token})
with urllib.request.urlopen(req) as response:
    data=json.load(response)
assert len(data['samples']) == 2
w.on_sample(time.monotonic(), [(keys[0], '65', 65)])
w.set_item_format(write, 2)
assert write.text(1) == "'A'"
w.on_sample(time.monotonic(), [(keys[0], '10', 10)])
assert write.text(1) == r"'\n'"
w.on_sample(time.monotonic(), [(keys[0], '128', 128)])
assert write.text(1) == r"'\x80'"
w.set_item_format(write, 0)
w.refresh_timer.stop()
commands = [('start', None, 'start'), ('stop', None, 'stop'),
            ('watch/add', {'name': 'samples[4]'}, 'watch_add'),
            ('watch/remove', {'name': 'samples[4]'}, 'watch_remove')]
for route, body, action in commands:
    raw = json.dumps(body).encode('utf-8') if body else b''
    req=urllib.request.Request(w.service.base_url+'/api/'+route, data=raw, method='POST',
                               headers={'X-JLinkWatch-Token':w.service.token,
                                        'Content-Type':'application/json'})
    with urllib.request.urlopen(req) as response:
        control=json.load(response)
    assert control['accepted'] and control['command'] == action
    command = w.service.take_command()
    assert command['action'] == action
    if body:
        assert command['name'] == body['name']
original_start, original_stop = w.start, w.stop
called = []
w.start = lambda: called.append('start')
w.stop = lambda: called.append('stop')
w.service.commands.put({'action': 'start'})
w.process_api_commands()
w.busy = True
w.service.commands.put({'action': 'stop'})
w.process_api_commands()
assert called == ['start', 'stop']
w.busy = False
w.start, w.stop = original_start, original_stop
api_name = 'samples[4]'
w.service.commands.put({'action': 'watch_add', 'name': api_name})
w.process_api_commands()
assert any(w.tree.topLevelItem(i).text(0) == api_name for i in range(w.tree.topLevelItemCount()))
assert w.service.status['last_api_result']['success']
w.service.commands.put({'action': 'watch_remove', 'name': api_name})
w.process_api_commands()
assert not any(w.tree.topLevelItem(i).text(0) == api_name for i in range(w.tree.topLevelItemCount()))
assert w.service.status['last_api_result']['removed'] == 1
w.refresh_timer.start(100)

# 使用模拟探针贯通 Watch 和 API 写入，验证实际字节和读回结果。
class FakeLink:
    def __init__(self):
        self.writes = []
        self.data = b''
        self.mismatch = False

    def memory_write(self, address, units, nbits):
        self.data = b''.join(value.to_bytes(nbits // 8, 'little') for value in units)
        self.writes.append((address, nbits, self.data))
        return len(self.data)

    def memory_read8(self, address, length):
        return self.data[:length] if not self.mismatch else bytes(length)


def post_write(symbol, value, expected=200, *, authorized=True):
    headers = {'Content-Type': 'application/json'}
    if authorized:
        headers['X-JLinkWatch-Token'] = w.service.token
    req = urllib.request.Request(w.service.base_url + '/api/variables/write',
                                 json.dumps({'symbol': symbol, 'value': value}).encode(), headers)
    try:
        response = urllib.request.urlopen(req, timeout=10)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        assert response.code == expected, (response.code, expected)
        return json.load(response)


fake = FakeLink()
assert post_write('rx_write', 1, 401, authorized=False)['error']
assert post_write('rx_write', 1, 503)['error']
assert post_write('rx_write', None, 400)['error']
w.reader.memory_ready = True
worker_stop = threading.Event()


def fake_worker():
    while not worker_stop.wait(.005):
        w.reader.handle_memory_request(fake, w.symbols)


worker = threading.Thread(target=fake_worker, daemon=True)
worker.start()
try:
    result = post_write('samples[3]', '0xAABBCCDD')
    assert result['success'] and result['verified']
    assert result['value'] == 0xAABBCCDD and result['hex'] == 'DD CC BB AA'
    assert fake.writes[-1] == (w.symbols.resolve('samples[3]').address, 32, bytes.fromhex('DDCCBBAA'))
    assert post_write('rx_write', 256, 400)['error']
    assert post_write('samples', 10, 400)['error']
    assert post_write('0x20000000', 1, 400)['error']
    assert len(fake.writes) == 1
    fake.mismatch = True
    assert post_write('rx_write', 1, 502)['error']
    fake.mismatch = False
    w.stop_button.setEnabled(True)
    w.reset_button.setEnabled(True)
    with patch.object(QtWidgets.QInputDialog, 'getText', return_value=('0x7F', True)):
        w.tree.itemDoubleClicked.emit(write, 1)
    pump(.2)
    assert '已读回校验' in w.status.text() and fake.writes[-1][2] == b'\x7f'
finally:
    worker_stop.set()
    worker.join()
    w.reader.memory_ready = False
    w.stop_button.setEnabled(False)
    w.reset_button.setEnabled(False)
print('PASS: authenticated typed write API, Watch write dialog, validation and readback')

# 高密度曲线降采样时应保留峰谷，历史明细保留无符号 64 位全精度。
x = range(12000)
y = [0] * len(x)
y[6523], y[6577] = 100_000, -90_000
plot_x, plot_y = module.curve_points(x, y, 1600)
assert len(plot_x) <= 1600 and plot_x[0] == 0 and plot_x[-1] == 11999
assert max(plot_y) == 100_000 and min(plot_y) == -90_000
exact = 2**64 - 1
w.on_sample(time.monotonic(), [(keys[0], str(exact), exact)])
w.set_item_format(write, 1)
assert write.text(1) == '0xFF'
w.set_item_format(write, 0)
assert write.text(1) == str(exact)
assert w.service.get_history('rx_write', 100, 0, 0)['samples'][-1]['value'] == exact

assert w.service.db.execute('PRAGMA max_page_count').fetchone()[0] * 4096 <= 448000000
assert w.service.chart(['rx_write'],0,10)['rx_write']
w.clear()
assert not w.curves[keys[0]]['x']
assert w.service.db.execute('SELECT COUNT(*) FROM samples').fetchone()[0] == 0
print('PASS: symbol/array/structure, checkbox, insert/delete/edit, pause/resume/clear, API/auth/history, cache cap')
if '--hardware' in sys.argv:
    w.show()
    w.start()
    pump(6)
    assert w.busy and w.service.status.get('state') == 'running', w.status.text()
    assert w.service.status.get('cpu_halted') is False, w.status.text()
    assert len(w.curves[keys[0]]['x']) >= 10
    print('PASS: hardware sampling while CPU running', len(w.curves[keys[0]]['x']))
    if '--reset' in sys.argv:
        w.reset_chip()
        pump(2)
        assert 'last_device_event' in w.service.status
        print('PASS: explicit reset button; cpu_halted=', w.service.status.get('cpu_halted'))
    w.tree.scrollToTop()
    w.grab().save(str(original_root/'ui_verified.png'))
    w.stop();pump(2)
    assert not w.busy
def post_paths(payload, expected=200, *, authorized=True):
    headers = {'Content-Type': 'application/json'}
    if authorized:
        headers['X-JLinkWatch-Token'] = w.service.token
    request = urllib.request.Request(w.service.base_url + '/api/paths/load',
                                     json.dumps(payload).encode(), headers)
    result = []

    def send():
        try:
            response = urllib.request.urlopen(request, timeout=12)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            result.append((response.code, json.load(response)))

    thread = threading.Thread(target=send)
    thread.start()
    while thread.is_alive():
        pump(.02)
    code, data = result[0]
    assert code == expected, data
    return data


previous_paths = w.publish_paths()
elf = scratch / '固件符号.axf'
copyfile(fixture, elf)
invalid = scratch / 'invalid.dll'
invalid.write_bytes(b'invalid')
post_paths({'elf_path': str(elf)}, 401, authorized=False)
post_paths({}, 400)
post_paths({'elf_path': str(elf), 'dll_path': str(invalid)}, 400)
assert w.publish_paths() == previous_paths
w.busy = True
post_paths({'elf_path': str(elf)}, 409)
w.busy = False
assert w.publish_paths() == previous_paths
with patch.object(w, 'save_settings', side_effect=OSError('test save error')):
    post_paths({'elf_path': str(elf)}, 500)
assert w.publish_paths() == previous_paths
result = post_paths({'elf_path': str(elf)})['paths']
assert result == dict(previous_paths, elf_path=str(elf), loaded_elf_path=str(elf))
assert json.loads(w.settings_path.read_text(encoding='utf-8'))['elf'] == str(elf)
assert w.symbols.resolve('samples[3]').address > 0
if module.DEFAULT_DLL and Path(module.DEFAULT_DLL).is_file():
    result = post_paths({'elf_path': fixture, 'dll_path': module.DEFAULT_DLL})['paths']
    assert result['loaded_elf_path'] == str(Path(fixture).resolve())
    assert result['dll_path'] == str(Path(module.DEFAULT_DLL).resolve())
    assert json.loads(w.settings_path.read_text(encoding='utf-8'))['dll'] == result['dll_path']
print('PASS: authenticated path loading, atomic validation, busy rejection and settings persistence')

w.close();pump(.1)
assert not (scratch/'history.cache').exists()
assert not (scratch/'endpoint.json').exists()
print('PASS: shutdown removes history and endpoint')

# 验证关闭后恢复全部界面与 Watch 设置；历史缓存不参与恢复。
settings_root = Path(tempfile.mkdtemp(prefix='settings_', dir=original_root))
module.ROOT = settings_root
first = module.Window()
first.show()
pump(.3)
first.interval.setValue(250)
first.follow.setChecked(False)
first.region.setRegion([2.5, 7.5])
first.splitter.setSizes([700, 680])
first.tree.setColumnWidth(0, 240)
first.tree.setColumnWidth(1, 160)
first.tree.setColumnWidth(2, 140)
scalar = first.tree.topLevelItem(0)
array = first.tree.topLevelItem(2)
assert first.tree.isColumnHidden(3)
first.show_notes_button.click()
assert not first.tree.isColumnHidden(3)
assert not first.register_tree.isColumnHidden(3)
scalar.setText(3, '发送计数')
first.set_item_format(scalar, 2)
scalar.setCheckState(0, QtCore.Qt.CheckState.Checked)
array.setExpanded(True)
app.processEvents()
array.child(2).setText(3, 'ADC通道2')
array.child(2).setCheckState(0, QtCore.Qt.CheckState.Checked)
first.tree.setCurrentItem(array.child(2))
first.save_settings()
first.close()
app.processEvents()
second = module.Window()
second.show()
pump(.3)
restored_array = second.tree.topLevelItem(2)
assert second.interval.value() == 250
assert not second.follow.isChecked()
assert second.show_notes_button.isChecked()
assert not second.tree.isColumnHidden(3)
assert second.tree.topLevelItem(0).text(3) == '发送计数'
assert restored_array.child(2).text(3) == 'ADC通道2'
assert second.tree.topLevelItem(0).checkState(0) == QtCore.Qt.CheckState.Checked
assert second.tree.topLevelItem(0).data(0, module.ROLE + 9) == 2
assert restored_array.isExpanded() and restored_array.childCount() == 5
assert restored_array.child(2).checkState(0) == QtCore.Qt.CheckState.Checked
assert second.tree.currentItem().text(0) == '[2]'
assert second.tree.columnWidth(0) == 240 and second.tree.columnWidth(1) == 160
assert len(second.curves) == 2

# 通过配置按钮验证默认位置、INI 后缀和导入后恢复的设置。
default_directory = Path.home()
if not default_directory.is_dir():
    default_directory = Path(QtCore.QStandardPaths.writableLocation(QtCore.QStandardPaths.StandardLocation.DocumentsLocation))
export_path = settings_root / '配置 % Watch'
ini_path = export_path.with_suffix('.ini')
with patch.object(QtWidgets.QFileDialog, 'getSaveFileName', return_value=(str(export_path), '')) as save_dialog, \
        patch.object(QtWidgets.QMessageBox, 'warning') as warning:
    second.export_config_button.click()
    save_dialog.assert_called_once_with(second, '导出配置', str(default_directory / 'JLinkWatch.ini'), 'INI 配置 (*.ini)')
    warning.assert_not_called()
assert ini_path.is_file()
assert '已导出配置' in second.status.text()
exported = module.load_config_ini(ini_path)
assert exported['interval'] == 250
assert exported['show_notes'] is True
assert exported['watch'][0]['note'] == '发送计数'
assert exported['watch'][2]['children'][2]['note'] == 'ADC通道2'
assert exported['watch'][0]['format'] == 2
assert exported['watch'][2]['children'][2]['checked']
assert exported['selected'] == ['variable', 2, '[2]']
second.interval.setValue(999)
second.show_notes_button.click()
assert second.tree.isColumnHidden(3)
second.tree.topLevelItem(0).setText(3, '临时备注')
second.tree.topLevelItem(0).setCheckState(0, QtCore.Qt.CheckState.Unchecked)
import_directory = settings_root / '导入来源'
import_directory.mkdir()
import_path = import_directory / ini_path.name
import_path.write_bytes(ini_path.read_bytes())
with patch.object(QtWidgets.QFileDialog, 'getOpenFileName', return_value=(str(import_path), '')), \
        patch.object(QtWidgets.QMessageBox, 'warning') as warning:
    second.import_config_button.click()
    warning.assert_not_called()
assert '已导入配置' in second.status.text()
assert second.interval.value() == 250
assert second.show_notes_button.isChecked()
assert not second.tree.isColumnHidden(3)
assert second.tree.topLevelItem(0).text(3) == '发送计数'
assert second.tree.topLevelItem(2).child(2).text(3) == 'ADC通道2'
assert second.tree.topLevelItem(0).checkState(0) == QtCore.Qt.CheckState.Checked
assert second.tree.currentItem().text(0) == '[2]'
assert len(second.curves) == 2
print('PASS: configuration export and import through Watch buttons')

def post_watch_note(payload, expected=200, *, authorized=True):
    headers = {'Content-Type': 'application/json'}
    if authorized:
        headers['X-JLinkWatch-Token'] = second.service.token
    request = urllib.request.Request(second.service.base_url + '/api/watch/note',
                                     json.dumps(payload).encode(), headers)
    result = []

    def send():
        try:
            response = urllib.request.urlopen(request, timeout=10)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            result.append((response.code, json.load(response)))

    thread = threading.Thread(target=send)
    thread.start()
    while thread.is_alive():
        pump(.02)
    code, data = result[0]
    assert code == expected, (code, data)
    return data

post_watch_note({'name': 'rx_write', 'note': '未授权'}, 401, authorized=False)
post_watch_note({'name': 'rx_write', 'note': 123}, 400)
post_watch_note({'name': 'not_in_watch', 'note': '测试'}, 404)
note_result = post_watch_note({'name': 'rx_write', 'note': 'API备注', 'show_notes': False})
assert note_result == {'success': True, 'name': 'rx_write', 'note': 'API备注', 'updated': 1, 'show_notes': False}
assert second.tree.topLevelItem(0).text(3) == 'API备注'
assert not second.show_notes_button.isChecked() and second.tree.isColumnHidden(3)
child_note = post_watch_note({'name': 'samples[2]', 'note': 'API成员备注', 'show_notes': True})
assert child_note['updated'] == 1 and child_note['show_notes'] is True
assert second.tree.topLevelItem(2).child(2).text(3) == 'API成员备注'
assert second.show_notes_button.isChecked() and not second.tree.isColumnHidden(3)
print('PASS: authenticated watch note API (top-level, child member, show_notes toggle)')

second.close()
app.processEvents()
assert (settings_root / 'settings.json').is_file()
assert not (settings_root / 'history.cache').exists()

# 三种操作使用不同目录，并在重启后使用各自最后选择的目录。
third = module.Window()
data_directory = settings_root / '采样导出'
data_directory.mkdir()
data_path = data_directory / '采样.xlsx'
third.service.append(1, [('rx_write', '7', 7, 0x20000000, 'U8')])
with patch.object(QtWidgets.QInputDialog, 'getItem', return_value=('全部保留数据', True)), \
        patch.object(QtWidgets.QFileDialog, 'getSaveFileName', return_value=(str(data_path), '')):
    third.export_data_button.click()
third.export_future.result(timeout=10)
third.finish_data_export()
assert data_path.is_file()
third.close()
app.processEvents()

fourth = module.Window()
with patch.object(QtWidgets.QFileDialog, 'getSaveFileName', return_value=('', '')) as save_dialog:
    fourth.export_config_button.click()
    save_dialog.assert_called_once_with(fourth, '导出配置', str(settings_root / 'JLinkWatch.ini'), 'INI 配置 (*.ini)')
with patch.object(QtWidgets.QFileDialog, 'getOpenFileName', return_value=('', '')) as open_dialog:
    fourth.import_config_button.click()
    open_dialog.assert_called_once_with(fourth, '导入配置', str(import_directory), 'INI 配置 (*.ini)')
with patch.object(QtWidgets.QInputDialog, 'getItem', return_value=('全部保留数据', True)), \
        patch.object(QtWidgets.QFileDialog, 'getSaveFileName', return_value=('', '')) as save_dialog:
    fourth.export_data_button.click()
    assert Path(save_dialog.call_args.args[2]).parent == data_directory
assert fourth.dialog_directories == dict(export_config=str(settings_root), import_config=str(import_directory),
                                         export_data=str(data_directory))
import_path.unlink()
import_directory.rmdir()
assert fourth.dialog_directory('import_config') == default_directory
fourth.close()
app.processEvents()
print('PASS: independent dialog directories, restart, cancellation and missing directory fallback')

print('PASS: complete settings restore without history restore')
module.ROOT = original_root

# 用小配额验证缓存到达硬上限时淘汰旧记录并继续写入。
service=DataService(scratch)
service.db.execute('PRAGMA max_page_count=64')
for i in range(60):
    service.append(i, [(f'v{k}',str(i),i,0x20000000+k,'U8') for k in range(80)])
    if i % 5 == 4:
        service.flush_history()
service.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
assert service.path.stat().st_size <= 64*4096
assert service.db.execute('SELECT MAX(elapsed) FROM samples').fetchone()[0] == 59
assert service.db.execute('SELECT COUNT(*) FROM samples').fetchone()[0] == service.history_rows
print('PASS: capped cache eviction and continued writes',service.path.stat().st_size)
service.close()
