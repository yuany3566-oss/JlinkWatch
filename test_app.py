import sys
import tempfile
import time
import json
import urllib.request
import urllib.error
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent / 'deps'))
import app as module
from app import QtWidgets, QtCore, QtGui, Symbols
from PySide6 import QtTest
from data_service import DataService

app = QtWidgets.QApplication([])
import os
module.DEFAULT_ELF = os.environ['JW_TEST_ELF']
module.Window.initial_watch = ['rx_write', 'rx_read', 'samples']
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
first.set_item_format(scalar, 2)
scalar.setCheckState(0, QtCore.Qt.CheckState.Checked)
array.setExpanded(True)
app.processEvents()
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
assert second.tree.topLevelItem(0).checkState(0) == QtCore.Qt.CheckState.Checked
assert second.tree.topLevelItem(0).data(0, module.ROLE + 9) == 2
assert restored_array.isExpanded() and restored_array.childCount() == 5
assert restored_array.child(2).checkState(0) == QtCore.Qt.CheckState.Checked
assert second.tree.currentItem().text(0) == '[2]'
assert second.tree.columnWidth(0) == 240 and second.tree.columnWidth(1) == 160
assert len(second.curves) == 2
second.close()
app.processEvents()
assert (settings_root / 'settings.json').is_file()
assert not (settings_root / 'history.cache').exists()
print('PASS: complete settings restore without history restore')

# 验证固件符号最近 5 条历史路径记录、去重、点击切换与持久化恢复。
import shutil
history_root = Path(tempfile.mkdtemp(prefix='history_', dir=original_root))
module.ROOT = history_root
sample_elfs = []
for idx in range(6):
    target = history_root / f'fw_{idx}.axf'
    shutil.copy2(module.DEFAULT_ELF, target)
    sample_elfs.append(target)
hw = module.Window()
assert hw.elf_edit.history_button.isEnabled()
for target in sample_elfs:
    hw.apply_elf_path(str(target).replace('\\', '/'))
assert len(hw.elf_history) == 5
assert hw.elf_history[0] == str(sample_elfs[5])
assert str(sample_elfs[0]) not in hw.elf_history
# 重复选择历史中第 3 条路径应将其置顶且不产生重复条目。
hw.apply_elf_path(str(sample_elfs[2]).lower())
assert len(hw.elf_history) == 5
assert hw.elf_history[0].lower() == str(sample_elfs[2]).lower()
assert hw.symbols is not None
hw.save_settings()
expected_history = list(hw.elf_history)
hw.close()
app.processEvents()
hw2 = module.Window()
assert hw2.elf_history == expected_history
assert hw2.elf_edit.text().lower() == str(sample_elfs[2]).lower()
hw2.close()
app.processEvents()
print('PASS: recent 5 firmware path history deduplication, selection and persistence')
module.ROOT = original_root

# 用小配额验证缓存到达硬上限时淘汰旧记录并继续写入。
service=DataService(scratch)
service.db.execute('PRAGMA max_page_count=64')
for i in range(60):
    service.append(i, [(f'v{k}',str(i),i,0x20000000+k,'U8') for k in range(80)])
assert service.path.stat().st_size <= 64*4096
assert service.db.execute('SELECT MAX(elapsed) FROM samples').fetchone()[0] == 59
print('PASS: capped cache eviction and continued writes',service.path.stat().st_size)
service.close()

# 验证内存视图 Address / Hex / ASCII 三列独立选区、联动滚动与自动刷新保持。
mem_root = Path(tempfile.mkdtemp(prefix='mem_', dir=original_root))
module.ROOT = mem_root
mem_win = module.Window()
mem_win.resize(1380, 820)
mem_win.show()
app.processEvents()
mem_win.display_mode.setCurrentIndex(1)
app.processEvents()
pane = mem_win.memory_panes[0]
pane.set_connected(True)
raw_mem = bytearray(1024)
sample_mem = b'TTM:MAC-63a12007f45f\r\n\x00TTM:OK\r\n\x00TTM:OK\r\n\x00'
raw_mem[:len(sample_mem)] = sample_mem
mem_page = {
    'address': '0x2000427C',
    'symbol': 's_au8_BLE_Rx_Buf',
    'offset': 0,
    'size': 1024,
    'length': 1024,
    'timestamp': 1.0,
    'hex': raw_mem.hex(' ').upper(),
    'ascii': ''.join(chr(b) if 32 <= b <= 126 else '.' for b in raw_mem),
}
pane.show_memory_page(mem_page)
app.processEvents()
addr_ed, hex_ed, ascii_ed = pane.memory_columns

c_ascii = ascii_ed.textCursor()
c_ascii.setPosition(ascii_ed.document().findBlockByNumber(1).position() + 4)
p1 = ascii_ed.cursorRect(c_ascii).center()
c_ascii.setPosition(ascii_ed.document().findBlockByNumber(3).position() + 6)
p2 = QtCore.QPoint(-350, ascii_ed.cursorRect(c_ascii).center().y())
QtTest.QTest.mousePress(ascii_ed.viewport(), QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier, p1)
QtTest.QTest.mouseMove(ascii_ed.viewport(), p2)
QtTest.QTest.mouseRelease(ascii_ed.viewport(), QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier, p2)
app.processEvents()
assert ascii_ed.textCursor().selectedText()
assert addr_ed.textCursor().selectedText() == '' and hex_ed.textCursor().selectedText() == ''

c_hex = hex_ed.textCursor()
c_hex.setPosition(hex_ed.document().findBlockByNumber(1).position() + 3)
hp1 = hex_ed.cursorRect(c_hex).center()
c_hex.setPosition(hex_ed.document().findBlockByNumber(2).position() + 12)
hp2 = QtCore.QPoint(hex_ed.width() + 80, hex_ed.cursorRect(c_hex).center().y())
QtTest.QTest.mousePress(hex_ed.viewport(), QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier, hp1)
QtTest.QTest.mouseMove(hex_ed.viewport(), hp2)
QtTest.QTest.mouseRelease(hex_ed.viewport(), QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier, hp2)
app.processEvents()
hex_cursor = hex_ed.textCursor()
hex_sel = hex_cursor.selectedText()
hex_anchor, hex_pos = hex_cursor.anchor(), hex_cursor.position()
assert hex_sel and ascii_ed.textCursor().selectedText() == '' and addr_ed.textCursor().selectedText() == ''

pane.memory_vbar.setValue(4)
app.processEvents()
assert addr_ed.verticalScrollBar().value() == 4
assert hex_ed.verticalScrollBar().value() == 4
assert ascii_ed.verticalScrollBar().value() == 4

raw_mem[64] = ord('X')
pane.show_memory_page(dict(mem_page, hex=raw_mem.hex(' ').upper(),
                             ascii=''.join(chr(b) if 32 <= b <= 126 else '.' for b in raw_mem)))
app.processEvents()
assert (hex_ed.textCursor().anchor(), hex_ed.textCursor().position()) == (hex_anchor, hex_pos)
assert hex_ed.textCursor().selectedText() == hex_sel
assert pane.memory_vbar.value() == 4
mem_win.close()
app.processEvents()
module.ROOT = original_root
print('PASS: independent three-column memory selection and synchronized scroll')
