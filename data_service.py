import json
import math
import queue
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from concurrent.futures import Future, TimeoutError
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
import os
import xlsxwriter
from reader import MEMORY_TIMEOUT, MemoryUnavailable
from settings_store import apply_scale, parse_scale


class DataService:
    def __init__(self, root, request_memory=None, request_write=None):
        self.root = Path(root).resolve()
        self.lock = threading.RLock()
        self.path = self.root / 'history.cache'
        for suffix in ('', '-wal', '-shm'):
            Path(str(self.path) + suffix).unlink(missing_ok=True)
        self.db = sqlite3.connect(str(self.path), check_same_thread=False)
        self.db.execute('PRAGMA page_size=4096')
        self.db.execute('PRAGMA max_page_count=109375')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=NORMAL')
        self.db.execute('PRAGMA busy_timeout=150')
        self.db.execute('PRAGMA wal_autocheckpoint=512')
        self.db.execute('PRAGMA journal_size_limit=8388608')
        self.db.execute('PRAGMA cache_size=-8192')
        self.db.execute('CREATE TABLE samples (id INTEGER PRIMARY KEY, timestamp REAL, elapsed REAL, variable TEXT, value TEXT)')
        self.db.execute('CREATE INDEX sample_lookup ON samples(variable, id)')
        self.db.execute('CREATE INDEX sample_elapsed ON samples(variable, elapsed)')
        self.db.commit()
        self.latest = {}
        self.history_start = None
        self.history_end = 0
        self.history_rows = 0
        self.archive_queue = queue.Queue(maxsize=2048)
        self.archive_error = None
        self.archive_thread = threading.Thread(target=self.archive_samples, daemon=True)
        self.archive_thread.start()
        self.status = {'state': 'stopped', 'history_limit_bytes': 448000000, 'total_cache_limit_bytes': 500000000}
        self.commands = queue.Queue()
        self.keil_jobs = {}
        self.active_keil_job = None
        self.keil_accepting = True
        self.token = secrets.token_urlsafe(32)
        service = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.headers.get('X-JLinkWatch-Token') != service.token:
                    self.send_json(401, {'error': 'Unauthorized'})
                    return
                parsed = urlparse(self.path)
                if parsed.path == '/api/keil':
                    query = parse_qs(parsed.query, keep_blank_values=True)
                    job_ids = query.get('job_id', [None])
                    if len(job_ids) != 1 or job_ids[0] == '':
                        self.send_json(400, {'error': '请指定一个有效的 job_id。'})
                        return
                    result = service.get_keil_status(job_ids[0])
                    if job_ids[0] and result['job'] is None:
                        self.send_json(404, {'error': '找不到该 Keil 作业。'})
                    else:
                        self.send_json(200, result)
                    return
                if parsed.path == '/api/memory':
                    self.get_memory(parse_qs(parsed.query, keep_blank_values=True))
                    return
                try:
                    if parsed.path == '/api/status':
                        with service.lock:
                            data = dict(service.status, cache_bytes=service.cache_bytes(),
                                        history_rows=service.history_rows)
                    elif parsed.path == '/api/variables':
                        with service.lock:
                            data = {'variables': list(service.latest.values())}
                    elif parsed.path == '/api/history':
                        query = parse_qs(parsed.query)
                        variable = query.get('variable', [''])[0]
                        limit = min(10000, max(1, int(query.get('limit', ['1000'])[0])))
                        after = int(query.get('after_id', ['0'])[0])
                        since = float(query.get('since', ['0'])[0])
                        data = service.get_history(variable, limit, after, since)
                    else:
                        self.send_json(404, {'error': 'Use /api/status, /api/variables, /api/history, /api/memory or /api/keil'})
                        return
                    self.send_json(200, data)
                except (ValueError, sqlite3.Error) as exc:
                    self.send_json(400, {'error': str(exc)})
                except (TimeoutError, RuntimeError, queue.Full) as exc:
                    self.send_json(503, {'error': str(exc) or '历史缓存暂不可用。'})

            def get_memory(self, query):
                future = None
                try:
                    targets = [(key, query[key]) for key in ('address', 'symbol') if key in query]
                    if len(targets) != 1 or len(targets[0][1]) != 1:
                        raise ValueError('请指定一个 address 或 symbol。')
                    key, values = targets[0]
                    target = values[0].strip()
                    if not target or len(target) > 256 or (key == 'address') != target.lower().startswith('0x'):
                        raise ValueError('address 采用 0x 十六进制格式，symbol 采用 AXF / ELF 变量表达式。')
                    if any(len(query[key]) != 1 for key in ('length', 'offset') if key in query):
                        raise ValueError('length 和 offset 各只能指定一次。')
                    length = int(query['length'][0]) if 'length' in query else None
                    offset = int(query.get('offset', ['0'])[0])
                    if request_memory is None:
                        raise MemoryUnavailable('当前没有可用的 J-Link 连接。')
                    future = request_memory(target, length, offset)
                    data = future.result(timeout=MEMORY_TIMEOUT)
                except ValueError as exc:
                    self.send_json(400, {'error': str(exc)})
                except MemoryUnavailable as exc:
                    self.send_json(503, {'error': str(exc)})
                except TimeoutError:
                    if future is not None:
                        future.cancel()
                    self.send_json(504, {'error': '等待 J-Link 读取内存超时。'})
                except Exception as exc:
                    self.send_json(502, {'error': str(exc)})
                else:
                    self.send_json(200, data)

            def do_POST(self):
                if self.headers.get('X-JLinkWatch-Token') != service.token:
                    self.send_json(401, {'error': 'Unauthorized'})
                    return
                parsed = urlparse(self.path)
                if parsed.path == '/api/variables/write':
                    self.post_write()
                    return
                if parsed.path == '/api/paths/load':
                    self.post_load_paths()
                    return
                if parsed.path == '/api/watch/note':
                    self.post_watch_note()
                    return
                if parsed.path == '/api/watch/scale':
                    self.post_watch_scale()
                    return
                try:
                    command = self.parse_command(parsed.path)
                except (ValueError, json.JSONDecodeError) as exc:
                    self.send_json(400, {'error': str(exc)})
                    return
                if command is None:
                    self.send_json(404, {'error': 'Use POST /api/start, /api/stop, /api/reset, /api/compile, /api/download, /api/watch/add, /api/watch/remove, /api/watch/note, /api/watch/scale, /api/variables/write or /api/paths/load'})
                    return
                if command['action'] in ('compile', 'download'):
                    job, error = service.begin_keil_job(command['action'])
                    if job is None:
                        self.send_json(409, {'error': error})
                        return
                    service.commands.put({'action': command['action'], 'job': job})
                    self.send_json(202, {'accepted': True, 'command': command['action'], 'job_id': job['job_id'],
                                         'state': job['state']})
                    return
                with service.lock:
                    state = service.status.get('state', 'stopped')
                if command['action'] == 'reset' and state != 'running':
                    self.send_json(409, {'error': '请先启动并连接 J-Link。', 'state': state})
                    return
                service.commands.put(command)
                self.send_json(202, {'accepted': True, 'command': command['action'], 'state': state})

            def post_load_paths(self):
                future = None
                try:
                    body = self.read_body()
                    if not isinstance(body, dict) or not body or body.keys() - {'elf_path', 'dll_path'}:
                        raise ValueError('请提供 elf_path 或 dll_path，可以同时指定两项。')
                    paths = {}
                    for field, path in body.items():
                        if not isinstance(path, str) or not path.strip() or '\0' in path:
                            raise ValueError(f'{field} 必须是非空路径字符串。')
                        paths[field] = path.strip()
                    future = Future()
                    service.commands.put({'action': 'paths_load', 'paths': paths, 'future': future})
                    result = future.result(timeout=10)
                except ValueError as exc:
                    self.send_json(400, {'error': str(exc)})
                except MemoryUnavailable as exc:
                    self.send_json(409, {'error': str(exc)})
                except TimeoutError:
                    cancelled = future is not None and future.cancel()
                    message = '路径加载仍在排队，已取消。' if cancelled else '路径加载结果未确认，请查询 /api/status。'
                    self.send_json(504, {'error': message, 'state': 'cancelled' if cancelled else 'unconfirmed'})
                except Exception as exc:
                    self.send_json(500, {'error': str(exc)})
                else:
                    self.send_json(200, {'success': True, 'paths': result})

            def post_watch_note(self):
                future = None
                try:
                    body = self.read_body()
                    if not isinstance(body, dict) or body.keys() - {'name', 'note', 'show_notes'}:
                        raise ValueError('请提供 name 和 note，可选 show_notes。')
                    name = body.get('name')
                    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 256:
                        raise ValueError('name 必须是 1～256 字符的变量名。')
                    note = body.get('note')
                    if not isinstance(note, str) or len(note) > 512 or '\0' in note:
                        raise ValueError('note 必须是长度不超过 512 字符的字符串。')
                    show_notes = body.get('show_notes')
                    if show_notes is not None and type(show_notes) is not bool:
                        raise ValueError('show_notes 必须是布尔值。')
                    future = Future()
                    service.commands.put({'action': 'watch_note', 'name': name.strip(), 'note': note,
                                          'show_notes': show_notes, 'future': future})
                    result = future.result(timeout=10)
                except ValueError as exc:
                    self.send_json(400, {'error': str(exc)})
                except LookupError as exc:
                    self.send_json(404, {'error': str(exc)})
                except MemoryUnavailable as exc:
                    self.send_json(409, {'error': str(exc)})
                except TimeoutError:
                    cancelled = future is not None and future.cancel()
                    message = '备注修改仍在排队，已取消。' if cancelled else '备注修改结果未确认。'
                    self.send_json(504, {'error': message, 'state': 'cancelled' if cancelled else 'unconfirmed'})
                except Exception as exc:
                    self.send_json(500, {'error': str(exc)})
                else:
                    self.send_json(200, result)

            def post_watch_scale(self):
                future = None
                try:
                    body = self.read_body()
                    if not isinstance(body, dict) or body.keys() - {'name', 'scale'}:
                        raise ValueError('请提供 name 和 scale（如 *355、/355、*0.355，留空或 1 清除）。')
                    name = body.get('name')
                    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 256:
                        raise ValueError('name 必须是 1～256 字符的变量名。')
                    if 'scale' not in body:
                        raise ValueError('请提供 scale 字段。')
                    scale = parse_scale(body.get('scale'))
                    future = Future()
                    service.commands.put({'action': 'watch_scale', 'name': name.strip(),
                                          'scale': scale, 'future': future})
                    result = future.result(timeout=10)
                except ValueError as exc:
                    self.send_json(400, {'error': str(exc)})
                except LookupError as exc:
                    self.send_json(404, {'error': str(exc)})
                except MemoryUnavailable as exc:
                    self.send_json(409, {'error': str(exc)})
                except TimeoutError:
                    cancelled = future is not None and future.cancel()
                    message = '系数修改仍在排队，已取消。' if cancelled else '系数修改结果未确认。'
                    self.send_json(504, {'error': message, 'state': 'cancelled' if cancelled else 'unconfirmed'})
                except Exception as exc:
                    self.send_json(500, {'error': str(exc)})
                else:
                    self.send_json(200, result)

            def post_write(self):
                future = None
                try:
                    body = self.read_body()
                    symbol = body.get('symbol') if isinstance(body, dict) else None
                    if not isinstance(symbol, str) or not 1 <= len(symbol.strip()) <= 256:
                        raise ValueError('symbol 必须是 1～256 字符的 AXF / ELF 变量表达式。')
                    value = body.get('value')
                    if (type(value) not in (str, int, float, bool)
                            or (isinstance(value, str) and not 1 <= len(value.strip()) <= 256)
                            or (isinstance(value, float) and not math.isfinite(value))):
                        raise ValueError('value 必须是有限数值、布尔值或非空字符串。')
                    if request_write is None:
                        raise MemoryUnavailable('当前没有可用的 J-Link 连接。')
                    future = request_write(symbol.strip(), value)
                    data = future.result(timeout=MEMORY_TIMEOUT)
                except ValueError as exc:
                    self.send_json(400, {'error': str(exc)})
                except MemoryUnavailable as exc:
                    self.send_json(503, {'error': str(exc)})
                except TimeoutError:
                    cancelled = future is not None and future.cancel()
                    message = '写入仍在排队，已取消。' if cancelled else '写入结果未确认，请先读取变量确认当前值。'
                    self.send_json(504, {'error': message, 'state': 'cancelled' if cancelled else 'unconfirmed'})
                except Exception as exc:
                    self.send_json(502, {'error': str(exc)})
                else:
                    self.send_json(200, data)

            def read_body(self):
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 65536:
                    raise ValueError('请求正文长度无效')
                return json.loads(self.rfile.read(length).decode('utf-8'))

            def parse_command(self, path):
                actions = {'/api/start': 'start', '/api/stop': 'stop', '/api/reset': 'reset',
                           '/api/compile': 'compile', '/api/download': 'download',
                           '/api/watch/add': 'watch_add', '/api/watch/remove': 'watch_remove'}
                action = actions.get(path)
                if action is None:
                    return None
                command = {'action': action}
                if action.startswith('watch_'):
                    body = self.read_body()
                    name = body.get('name') if isinstance(body, dict) else None
                    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 256:
                        raise ValueError('name 必须是1～256字符的变量名')
                    command['name'] = name.strip()
                return command

            def send_json(self, code, data):
                raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(raw)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.server.block_on_close = False
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f'http://127.0.0.1:{self.server.server_port}'
        endpoint = dict(baseUrl=self.base_url, token=self.token, pid=os.getpid(), header='X-JLinkWatch-Token',
                        routes=['GET /api/status', 'GET /api/variables',
                                'GET /api/history?variable=NAME&limit=1000&after_id=0',
                                'GET /api/memory?address=0x20000000&length=256&offset=0',
                                'GET /api/memory?symbol=NAME&length=256&offset=0',
                                'POST /api/start', 'POST /api/stop', 'POST /api/reset',
                                'POST /api/compile', 'POST /api/download', 'GET /api/keil?job_id=ID',
                                'POST /api/watch/add', 'POST /api/watch/remove', 'POST /api/watch/note',
                                'POST /api/watch/scale', 'POST /api/variables/write', 'POST /api/paths/load'])
        (self.root / 'endpoint.json').write_text(json.dumps(endpoint, indent=2), encoding='utf-8')

    def set_status(self, **fields):
        with self.lock:
            self.status.update(fields)

    def begin_keil_job(self, action):
        with self.lock:
            if not self.keil_accepting:
                return None, 'J-Link Watch 正在关闭。'
            selection = self.status.get('keil', {})
            if self.active_keil_job is not None:
                return None, '已有 Keil 编译或下载作业在执行。'
            if not selection.get('available'):
                return None, selection.get('reason') or '当前没有可用的 Keil 工程。'
            now = time.time()
            job_id = secrets.token_hex(12)
            job = dict(job_id=job_id, action=action, state='queued', success=None, timestamp=now, updated_at=now,
                       firmware=selection['firmware'], project=selection['project'], target=selection['target'])
            if len(self.keil_jobs) >= 32:
                self.keil_jobs.pop(next(iter(self.keil_jobs)))
            self.keil_jobs[job_id] = job
            self.active_keil_job = job_id
            self.status['last_keil_job'] = job
            return job, ''

    def set_keil_job(self, job_id, **fields):
        with self.lock:
            job = dict(self.keil_jobs[job_id], updated_at=time.time(), **fields)
            self.keil_jobs[job_id] = job
            self.status['last_keil_job'] = job
            if self.active_keil_job == job_id and job['state'] in ('completed', 'failed', 'unconfirmed'):
                self.active_keil_job = None

    def suspend_keil_commands(self):
        with self.lock:
            if self.active_keil_job is not None:
                return False
            self.keil_accepting = False
            return True

    def get_keil_status(self, job_id):
        with self.lock:
            job = self.keil_jobs.get(job_id) if job_id else self.status.get('last_keil_job')
            return {'keil': self.status.get('keil', {}), 'job': job}

    def take_command(self):
        try:
            return self.commands.get_nowait()
        except queue.Empty:
            return None

    def append(self, elapsed, values):
        now = time.time()
        rows = [(now, elapsed, name, number) for name, _, number, _, _ in values if number is not None]
        self.append_batch(rows, elapsed, elapsed, now, values)

    def append_batch(self, rows, first_elapsed, last_elapsed, timestamp, values):
        with self.lock:
            if self.archive_error is not None:
                raise RuntimeError(str(self.archive_error))
            for name, text, number, address, typ in values:
                self.latest[name] = dict(name=name, text=text, value=number, address=f'0x{address:08X}', type=typ, timestamp=timestamp)
            if rows:
                try:
                    self.archive_queue.put_nowait(rows)
                except queue.Full as exc:
                    raise RuntimeError('历史缓存写入积压，请增大采样间隔。') from exc
            if self.history_start is None:
                self.history_start = first_elapsed
            self.history_end = last_elapsed

    def archive_samples(self):
        pending = self.archive_queue.get()
        while pending is not None:
            if isinstance(pending, Future):
                pending.set_result(None)
                pending = self.archive_queue.get()
                continue
            rows = pending
            deadline = time.monotonic() + .05
            for _ in range(127):
                try:
                    pending = self.archive_queue.get(timeout=max(0, deadline - time.monotonic()))
                except queue.Empty:
                    pending = []
                    break
                if not isinstance(pending, list):
                    break
                rows.extend(pending)
            else:
                pending = []
            if self.archive_error is None:
                try:
                    self.store_samples(rows)
                except (sqlite3.Error, ValueError) as exc:
                    self.db.rollback()
                    self.archive_error = exc
            if isinstance(pending, list):
                pending = self.archive_queue.get()

    def flush_history(self, *, check_error=True):
        # 回看和 API 读取包含请求前已入队的采样。实时绘图无需等待写盘。
        barrier = Future()
        self.archive_queue.put(barrier, timeout=MEMORY_TIMEOUT)
        barrier.result(timeout=MEMORY_TIMEOUT)
        if check_error and self.archive_error is not None:
            raise RuntimeError(str(self.archive_error))

    def store_samples(self, rows):
        used = (self.db.execute('PRAGMA page_count').fetchone()[0] - self.db.execute('PRAGMA freelist_count').fetchone()[0]) * 4096
        if used >= 420000000:
            self.prune()
        # TEXT 列保留整数的十进制表示，避免 64 位无符号数被 SQLite 转为浮点数。
        sql = 'INSERT INTO samples(timestamp,elapsed,variable,value) VALUES (?,?,?,?)'
        rows = [(timestamp, elapsed, name, json.dumps(number, allow_nan=False)) for timestamp, elapsed, name, number in rows]
        try:
            self.db.executemany(sql, rows)
            self.db.commit()
        except sqlite3.OperationalError as exc:
            self.db.rollback()
            if exc.sqlite_errorcode != sqlite3.SQLITE_FULL:
                raise
            self.prune()
            self.db.executemany(sql, rows)
            self.db.commit()
        self.history_rows += len(rows)

    def prune(self):
        deleted = self.db.execute('DELETE FROM samples WHERE id <= (SELECT id FROM samples ORDER BY id LIMIT 1 OFFSET 99999)')
        if not deleted.rowcount:
            deleted = self.db.execute('DELETE FROM samples WHERE id <= (SELECT id FROM samples ORDER BY id DESC LIMIT 1 OFFSET 1)')
        self.db.commit()
        self.history_rows -= deleted.rowcount
        row = self.db.execute('SELECT elapsed FROM samples ORDER BY id LIMIT 1').fetchone()
        if row:
            self.history_start = row[0]

    def cache_bytes(self):
        total = 0
        for path in (self.path, self.path.with_suffix('.cache-wal'), self.path.with_suffix('.cache-shm')):
            try:
                total += path.stat().st_size
            except FileNotFoundError:
                pass
        return total

    def clear(self):
        self.flush_history(check_error=False)
        self.db.execute('DELETE FROM samples')
        self.db.commit()
        self.db.execute('VACUUM')
        self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        with self.lock:
            self.latest.clear()
            self.archive_error = None
            self.history_rows = 0
            self.history_start = None
            self.history_end = 0

    def open_history(self):
        return sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)

    def get_history(self, variable, limit, after, since):
        self.flush_history()
        with closing(self.open_history()) as db:
            db.execute('BEGIN')
            rows = db.execute(
                'SELECT id,timestamp,elapsed,variable,value FROM samples '
                'WHERE variable=? AND id>? AND timestamp>=? ORDER BY id LIMIT ?',
                (variable, after, since, limit)).fetchall()
            retained = db.execute('SELECT MIN(id) FROM samples').fetchone()[0]
        columns = ('id', 'timestamp', 'elapsed', 'variable', 'value')
        return {'samples': [dict(zip(columns, (*row[:4], json.loads(row[4])))) for row in rows],
                'next_after_id': rows[-1][0] if rows else after, 'retained_from_id': retained}

    def export_xlsx(self, path, interval=None, scales=None):
        self.flush_history()
        scales = scales or {}
        sql = 'SELECT elapsed,variable,value FROM samples'
        parameters = ()
        if interval is not None:
            sql += ' WHERE elapsed BETWEEN ? AND ?'
            parameters = interval
        sql += ' ORDER BY variable, id'
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.xlsx', delete=False) as stream:
            temporary = Path(stream.name)
        count = 0
        try:
            with closing(self.open_history()) as db:
                with xlsxwriter.Workbook(temporary, {'constant_memory': True}) as book:
                    header = book.add_format({'bold': True, 'bg_color': '#DDEBFA'})
                    row_limit = 1_048_576
                    row = row_limit
                    last_name = None
                    current_scale = ''
                    used_names = {'history'}
                    for elapsed, name, raw in db.execute(sql, parameters):
                        if name != last_name or row == row_limit:
                            current_scale = scales.get(name, '')
                            base = re.sub(r"[\[\]:*?/\\\x00-\x1f]", "_", name).strip(" '") or '变量'
                            title = base[:31].rstrip("'")
                            suffix_number = 2
                            while title.casefold() in used_names:
                                suffix = f' ({suffix_number})'
                                title = base[:31 - len(suffix)] + suffix
                                suffix_number += 1
                            used_names.add(title.casefold())
                            sheet = book.add_worksheet(title)
                            sheet.freeze_panes(2, 0)
                            sheet.set_column(0, 0, 18)
                            sheet.set_column(1, 1, 24)
                            if current_scale:
                                sheet.set_column(2, 2, 24)
                                sheet.write_string(0, 0, '变量', header)
                                sheet.write_string(0, 1, name)
                                sheet.write_string(0, 2, f'系数：{current_scale}', header)
                                sheet.write_row(1, 0, ['采样时间 (s)', '原始值', f'缩放值 ({current_scale})'], header)
                            else:
                                sheet.write_string(0, 0, '变量', header)
                                sheet.write_string(0, 1, name)
                                sheet.write_row(1, 0, ['采样时间 (s)', '原始值'], header)
                            last_name = name
                            row = 2
                        value = json.loads(raw)
                        sheet.write_number(row, 0, elapsed)
                        # Excel 的数值精度为 15 位，较长的整数以文本保存。
                        if isinstance(value, int) and abs(value) >= 10**15:
                            sheet.write_string(row, 1, raw)
                        else:
                            sheet.write_number(row, 1, value)
                        if current_scale:
                            scaled = round(apply_scale(value, current_scale), 6)
                            if scaled == 0:
                                scaled = 0
                            sheet.write_number(row, 2, scaled)
                        row += 1
                        count += 1
            if not count:
                raise ValueError('所选范围内没有采样数据。')
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return count

    def chart(self, names, start, end):
        if not names:
            return {}
        self.flush_history()
        bucket = max((end - start) / 1000, .000001)
        result = {}
        with closing(self.open_history()) as db:
            for name in dict.fromkeys(names):
                args = (name, start, end)
                points = db.execute(
                    'SELECT elapsed,value FROM samples WHERE variable=? AND elapsed BETWEEN ? AND ? '
                    'ORDER BY elapsed LIMIT 2001', args).fetchall()
                if len(points) <= 2000:
                    result[name] = [(elapsed, json.loads(value)) for elapsed, value in points]
                    continue
                # 对历史大范围保留各桶内的峰谷及其时间。
                points = []
                for aggregate in ('MIN', 'MAX'):
                    sql = (f'SELECT elapsed,{aggregate}(CAST(value AS REAL)) FROM samples '
                           'WHERE variable=? AND elapsed BETWEEN ? AND ? GROUP BY CAST((elapsed-?)/? AS INTEGER)')
                    points.extend(db.execute(sql, (*args, start, bucket)).fetchall())
                result[name] = sorted(set(points))
        return result

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.archive_queue.put(None)
        self.archive_thread.join()
        self.db.close()
        for suffix in ('', '-journal', '-wal', '-shm'):
            Path(str(self.path) + suffix).unlink(missing_ok=True)
        (self.root / 'endpoint.json').unlink(missing_ok=True)
