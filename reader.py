import ctypes
import math
import queue
import threading
import time
from concurrent.futures import Future
from ctypes import wintypes
from PySide6 import QtCore
import pylink


def validate_jlink_dll(path):
    library = None
    try:
        library = pylink.library.Library(dllpath=path)
        # 复用连接时的 DLL 初始化检查，保持探针关闭。
        pylink.JLink(lib=library)
    except (OSError, AttributeError, TypeError) as exc:
        raise ValueError(f'J-Link DLL 加载失败：{exc}') from exc
    finally:
        if library is not None:
            library.unload()


# VARIANT 的联合体在 64 位 Windows 上为两个指针宽度。
class AccessibleVariant(ctypes.Structure):
    _fields_ = [('kind', wintypes.WORD), ('reserved', wintypes.WORD * 3),
                ('value', wintypes.LONG), ('padding', ctypes.c_byte * (ctypes.sizeof(ctypes.c_void_p) * 2 - 4))]


class KeilDownloadWatch:
    """在 Keil 收到下载操作前，通知采集端释放探针。"""

    def __init__(self, before_download):
        self.before_download = before_download
        self.hooks = []
        self.user = ctypes.WinDLL('user32', use_last_error=True)
        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.oleacc = ctypes.WinDLL('oleacc')
        self.oleaut = ctypes.WinDLL('oleaut32')
        result = ctypes.c_ssize_t
        hook_proc = ctypes.WINFUNCTYPE(result, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        self.keyboard_callback = hook_proc(self.keyboard_event)
        self.mouse_callback = hook_proc(self.mouse_event)
        self.user.SetWindowsHookExW.argtypes = (ctypes.c_int, hook_proc, wintypes.HINSTANCE, wintypes.DWORD)
        self.user.SetWindowsHookExW.restype = wintypes.HHOOK
        self.user.UnhookWindowsHookEx.argtypes = (wintypes.HHOOK,)
        self.user.CallNextHookEx.argtypes = (wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        self.user.CallNextHookEx.restype = result
        self.user.GetForegroundWindow.restype = wintypes.HWND
        self.user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        self.user.WindowFromPoint.argtypes = (wintypes.POINT,)
        self.user.WindowFromPoint.restype = wintypes.HWND
        self.user.GetAsyncKeyState.argtypes = (ctypes.c_int,)
        self.user.GetAsyncKeyState.restype = wintypes.SHORT
        self.kernel.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
        self.kernel.GetModuleHandleW.restype = wintypes.HMODULE
        self.kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.QueryFullProcessImageNameW.argtypes = (
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
        self.kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.oleacc.AccessibleObjectFromPoint.argtypes = (
            wintypes.POINT, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(AccessibleVariant))
        self.oleaut.SysFreeString.argtypes = (ctypes.c_void_p,)

    def start(self):
        module = self.kernel.GetModuleHandleW(None)
        for kind, callback in ((13, self.keyboard_callback), (14, self.mouse_callback)):
            hook = self.user.SetWindowsHookExW(kind, callback, module, 0)
            if not hook:
                error = ctypes.WinError(ctypes.get_last_error())
                self.close()
                raise error
            self.hooks.append(hook)

    def close(self):
        for hook in self.hooks:
            self.user.UnhookWindowsHookEx(hook)
        self.hooks.clear()

    def is_keil(self, hwnd):
        pid = wintypes.DWORD()
        if not hwnd or not self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
            return False
        process = self.kernel.OpenProcess(0x1000, False, pid.value)
        if not process:
            return False
        try:
            path = ctypes.create_unicode_buffer(32768)
            length = wintypes.DWORD(len(path))
            return bool(self.kernel.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(length))
                        and path.value.rsplit('\\', 1)[-1].casefold() == 'uv4.exe')
        finally:
            self.kernel.CloseHandle(process)

    def download_at(self, point):
        accessible = ctypes.c_void_p()
        child = AccessibleVariant()
        if self.oleacc.AccessibleObjectFromPoint(point, ctypes.byref(accessible), ctypes.byref(child)) < 0:
            return False
        if not accessible:
            return False
        vtable = ctypes.cast(accessible, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        release = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(vtable[2])
        try:
            name = ctypes.c_void_p()
            get_name = ctypes.WINFUNCTYPE(wintypes.LONG, ctypes.c_void_p, AccessibleVariant,
                                          ctypes.POINTER(ctypes.c_void_p))(vtable[10])
            if get_name(accessible, child, ctypes.byref(name)) < 0 or not name:
                return False
            try:
                label = ctypes.wstring_at(name).replace('&', '').split('\t')[0].strip()
            finally:
                self.oleaut.SysFreeString(name)
            if label.casefold() not in {'download', 'download to flash', 'download (f8)'}:
                return False
            get_data = ctypes.WINFUNCTYPE(wintypes.LONG, ctypes.c_void_p, AccessibleVariant,
                                          ctypes.POINTER(AccessibleVariant))
            role, state = AccessibleVariant(), AccessibleVariant()
            return (get_data(vtable[13])(accessible, child, ctypes.byref(role)) >= 0
                    and role.kind == 3 and role.value in (12, 43)
                    and get_data(vtable[14])(accessible, child, ctypes.byref(state)) >= 0
                    and state.kind == 3 and not state.value & 1)
        finally:
            release(accessible)

    def keyboard_event(self, code, message, data):
        # 只处理前台 Keil 的 F8，其他按键原样交给 Windows。
        if code == 0 and message == 0x100 and ctypes.cast(data, ctypes.POINTER(wintypes.DWORD))[0] == 0x77:
            if self.is_keil(self.user.GetForegroundWindow()) and not any(
                    self.user.GetAsyncKeyState(key) < 0 for key in (0x10, 0x11, 0x12, 0x5b, 0x5c)):
                self.before_download()
        return self.user.CallNextHookEx(None, code, message, data)

    def mouse_event(self, code, message, data):
        # 在按下下载按钮时开始释放探针，原始鼠标事件仍由 Keil 处理。
        if code == 0 and message == 0x201:
            point = ctypes.cast(data, ctypes.POINTER(wintypes.POINT)).contents
            if self.is_keil(self.user.WindowFromPoint(point)) and self.download_at(point):
                self.before_download()
        return self.user.CallNextHookEx(None, code, message, data)


MEMORY_MAX_LENGTH = 4096
MEMORY_DEFAULT_LENGTH = 256
MEMORY_TIMEOUT = 5


class MemoryUnavailable(RuntimeError):
    pass


class Reader(QtCore.QObject):
    connected = QtCore.Signal(str)
    failed = QtCore.Signal(str)
    sampled = QtCore.Signal(object)
    stopped = QtCore.Signal()
    cpu_state = QtCore.Signal(bool)
    message = QtCore.Signal(str)
    reset_finished = QtCore.Signal(float, str)

    def __init__(self):
        super().__init__()
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.plan = []
        self.interval = .1
        self.thread = None
        self.commands = queue.Queue()
        self.memory_requests = queue.Queue(maxsize=8)
        self.memory_ready = False
        self.wakeup = threading.Event()

    def set_plan(self, plan, interval):
        with self.lock:
            self.plan = list(plan)
            self.interval = interval

    def start(self, device, dll, symbols):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.wakeup.clear()
        while not self.commands.empty():
            self.commands.get_nowait()
        self.thread = threading.Thread(target=self.run, args=(device, dll, symbols), daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.wakeup.set()

    def reset(self):
        self.commands.put('reset')
        self.wakeup.set()

    def request_memory(self, target, length=None, offset=0):
        return self.queue_memory(self.read_memory, target, length, offset)

    def request_write(self, symbol, value):
        return self.queue_memory(self.write_variable, symbol, value)

    def queue_memory(self, operation, *args):
        future = Future()
        with self.lock:
            if not self.memory_ready or self.stop_event.is_set():
                raise MemoryUnavailable('请先启动并连接 J-Link。')
            try:
                self.memory_requests.put_nowait((future, operation, args))
            except queue.Full as exc:
                raise MemoryUnavailable('内存操作队列已满，请稍后重试。') from exc
            self.wakeup.set()
        return future

    def handle_memory_request(self, link, symbols):
        try:
            future, operation, args = self.memory_requests.get_nowait()
        except queue.Empty:
            return
        if not future.set_running_or_notify_cancel():
            return
        try:
            future.set_result(operation(link, symbols, *args))
        except Exception as exc:
            future.set_exception(exc)

    def read_memory(self, link, symbols, target, length, offset):
        symbol = None
        if target.lower().startswith('0x'):
            if not target[2:] or any(c not in '0123456789abcdefABCDEF' for c in target[2:]):
                raise ValueError('请输入有效的 0x 十六进制地址。')
            base = int(target, 16)
            if base >= 1 << 32:
                raise ValueError('地址超出 32 位范围。')
            size = (1 << 32) - base
        else:
            node = symbols.resolve(target)
            base = node.address
            size = symbols.size(node)
            if node.bit_size:
                raise ValueError('位域没有独立的字节范围，请输入其所在对象或地址。')
            symbol = target
        if not 0 <= offset < size or not 0 <= base + offset < 1 << 32:
            raise ValueError('偏移超出可读取范围。')
        address = base + offset
        available = min(size - offset, (1 << 32) - address)
        count = min(MEMORY_DEFAULT_LENGTH, available) if length is None else length
        if not 1 <= count <= MEMORY_MAX_LENGTH:
            raise ValueError(f'读取字节数必须为 1～{MEMORY_MAX_LENGTH}。')
        if count > available:
            raise ValueError(f'从当前偏移最多可读取 {available} 字节。')
        data = bytes(link.memory_read8(address, count))
        if len(data) != count:
            raise RuntimeError(f'内存读取不完整：0x{address:08X}，应读 {count} 字节，实际 {len(data)} 字节。')
        return dict(address=f'0x{address:08X}', symbol=symbol, offset=offset,
                    size=size, length=count, timestamp=time.time(), hex=data.hex(' ').upper(),
                    ascii=''.join(chr(byte) if 32 <= byte <= 126 else '.' for byte in data))

    def write_variable(self, link, symbols, symbol, value):
        node, data = symbols.encode_write(symbol, value)
        address = node.address
        size = len(data)
        # 对齐的半字和字使用对应访问宽度，减少多字节变量出现中间值的机会。
        width = min(4, size)
        while address % width:
            width //= 2
        units = [int.from_bytes(data[i:i + width], 'little') for i in range(0, size, width)]
        try:
            written = link.memory_write(address, units, nbits=width * 8)
        except Exception as exc:
            raise RuntimeError(f'0x{address:08X} 写入报错，写入状态未确认：{exc}') from exc
        if written != size:
            raise RuntimeError(f'0x{address:08X} 写入不完整：应写 {size} 字节，实际 {written} 字节。')
        try:
            actual = bytes(link.memory_read8(address, size))
        except Exception as exc:
            raise RuntimeError(f'0x{address:08X} 已提交写入，读回失败：{exc}') from exc
        if actual != data:
            raise RuntimeError(f'0x{address:08X} 读回校验不一致：写入 {data.hex(" ").upper()}，'
                               f'读回 {actual.hex(" ").upper() or "空"}。')
        text, number = symbols.decode(node, actual)
        return dict(success=True, verified=True, symbol=symbol, address=f'0x{address:08X}',
                    type=symbols.type_name(node), length=size, text=text, value=number,
                    hex=actual.hex(' ').upper(), timestamp=time.time())

    def configure_connection(self, link):
        # 按实际命令支持情况兼容旧 DLL，只忽略明确的未知命令错误。
        unsupported = []
        for command in ('ForceAttachTarget=1', 'InhibitConnectRetries=1'):
            try:
                result = link.exec_command(command)
            except pylink.errors.JLinkException as exc:
                if str(exc).strip().casefold() != 'error: unknown command':
                    raise
                unsupported.append(command)
            else:
                if result != 0:
                    raise RuntimeError(f'J-Link 命令失败：{command}，返回值 {result}')
        # Flash 保护命令不可跳过；连接和采样均不主动复位或启停 CPU。
        for command in ('DisableFlashDL', 'DisableFlashBPs'):
            result = link.exec_command(command)
            if result != 0:
                raise RuntimeError(f'J-Link 命令失败：{command}，返回值 {result}')
        if unsupported:
            self.message.emit(
                f'J-Link {link.version} 使用旧版兼容模式；不支持 {", ".join(unsupported)}。'
                '连接行为由旧 DLL 决定，无法禁用其内部初始化或连接失败后的复位重试。')
        return unsupported

    def run(self, device, dll, symbols):
        link = None
        batch = []
        next_delivery = 0
        try:
            link = pylink.JLink(lib=pylink.library.Library(dllpath=dll))
            probes = link.connected_emulators()
            if len(probes) != 1:
                raise RuntimeError(f'检测到 {len(probes)} 个 J-Link；当前版本请仅连接一个探针。')
            link.open(serial_no=probes[0].SerialNumber)
            legacy_commands = self.configure_connection(link)
            link.set_tif(pylink.enums.JLinkInterfaces.SWD)
            link.connect(device, speed=1000, verbose=False)
            checked = 0
            for address, data in symbols.flash_regions():
                for offset in range(0, len(data), 2048):
                    if self.stop_event.is_set():
                        return
                    part = data[offset:offset + 2048]
                    actual = bytes(link.memory_read8(address + offset, len(part)))
                    if actual != part:
                        raise RuntimeError(f'芯片固件与 AXF/ELF 不一致：0x{address + offset:08X}。请加载与已烧录固件匹配的文件。')
                    checked += len(part)
            if not checked:
                raise RuntimeError('未找到可核对的 Flash 段；当前版本支持 0x08000000 区域的固件。')
            state = 'CPU 已暂停' if link.halted() else 'CPU 运行中'
            mode = ' · 旧版兼容模式' if legacy_commands else ''
            with self.lock:
                self.memory_ready = not self.stop_event.is_set()
            self.connected.emit(f'{device} · J-Link {link.version}{mode} · SWD 1 MHz · {state} · Flash 已核对 {checked:,} 字节')
            last_state_check = 0
            while not self.stop_event.is_set():
                self.wakeup.clear()
                if not self.commands.empty():
                    command = self.commands.get_nowait()
                    if command == 'reset':
                        # 在采样线程执行显式复位，避免与其他 J-Link 调用并发。
                        reset_started_at = time.time()
                        try:
                            link.reset(halt=False)
                        except Exception as exc:
                            self.reset_finished.emit(reset_started_at, str(exc) or type(exc).__name__)
                        else:
                            self.reset_finished.emit(reset_started_at, '')
                if not self.stop_event.is_set():
                    self.handle_memory_request(link, symbols)
                started = time.monotonic()
                if started - last_state_check >= 1:
                    self.cpu_state.emit(link.halted())
                    last_state_check = started
                with self.lock:
                    plan, interval = list(self.plan), self.interval
                results = []
                for key, node in plan:
                    if self.stop_event.is_set():
                        break
                    # SVD 节点自带寄存器宽度和解码规则，变量仍由 ELF 符号解析器处理。
                    size = node.byte_size if hasattr(node, 'byte_size') else symbols.size(node)
                    if not 0 < size <= 8:
                        results.append((key, '<不支持该大小>', None))
                        continue
                    address = node.address
                    if not hasattr(node, 'decode') and size in (2, 4) and address % size == 0:
                        byteorder = 'little'
                        if not symbols.elf.little_endian:
                            byteorder = 'big'
                        if size == 2:
                            units = link.memory_read16(address, 1)
                        else:
                            units = link.memory_read32(address, 1)
                        data = b''.join(unit.to_bytes(size, byteorder) for unit in units)
                    else:
                        data = bytes(link.memory_read8(address, size))
                    if len(data) != size:
                        raise RuntimeError(f'读取失败：0x{node.address:08X}')
                    text, number = node.decode(data) if hasattr(node, 'decode') else symbols.decode(node, data)
                    if number is not None and not math.isfinite(number):
                        number = None
                    results.append((key, text, number))
                timestamp = time.monotonic()
                batch.append((timestamp, results))
                if timestamp >= next_delivery:
                    self.sampled.emit(batch)
                    batch = []
                    next_delivery = timestamp + .05
                deadline = started + interval
                while not self.stop_event.is_set() and self.commands.empty():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self.wakeup.clear()
                    if not self.memory_requests.empty():
                        self.handle_memory_request(link, symbols)
                    elif not self.stop_event.is_set() and self.commands.empty():
                        self.wakeup.wait(remaining)
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            if batch:
                self.sampled.emit(batch)
            with self.lock:
                self.memory_ready = False
                while not self.memory_requests.empty():
                    future, *_ = self.memory_requests.get_nowait()
                    if future.set_running_or_notify_cancel():
                        future.set_exception(MemoryUnavailable('J-Link 已断开。'))
            if link is not None:
                try:
                    link.close()
                except Exception:
                    pass
            self.stopped.emit()
