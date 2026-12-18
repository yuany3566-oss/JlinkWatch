import json
import queue
import secrets
import sqlite3
import threading
import time
from concurrent.futures import TimeoutError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
import os
from reader import MEMORY_TIMEOUT, MemoryUnavailable


class DataService:
    def __init__(self, root, request_memory=None):
        self.root = Path(root)
        self.lock = threading.RLock()
        self.path = self.root / 'history.cache'
        self.path.unlink(missing_ok=True)
        self.db = sqlite3.connect(str(self.path), check_same_thread=False)
        self.db.execute('PRAGMA page_size=4096')
        self.db.execute('PRAGMA max_page_count=109375')
        self.db.execute('PRAGMA journal_mode=MEMORY')
        self.db.execute('PRAGMA cache_size=-2048')
        self.db.execute('CREATE TABLE samples (id INTEGER PRIMARY KEY, timestamp REAL, elapsed REAL, variable TEXT, value TEXT)')
        self.db.execute('CREATE INDEX sample_lookup ON samples(variable, timestamp)')
        self.db.execute('CREATE INDEX sample_elapsed ON samples(variable, elapsed)')
        self.db.commit()
        self.latest = {}
        self.history_start = None
        self.history_end = 0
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
                query = parse_qs(parsed.query)
                try:
                    with service.lock:
                        if parsed.path == '/api/status':
                            data = dict(service.status, cache_bytes=service.path.stat().st_size,
                                        history_rows=service.db.execute('SELECT COUNT(*) FROM samples').fetchone()[0])
                        elif parsed.path == '/api/variables':
                            data = {'variables': list(service.latest.values())}
                        elif parsed.path == '/api/history':
                            variable = query.get('variable', [''])[0]
                            limit = min(10000, max(1, int(query.get('limit', ['1000'])[0])))
                            after = int(query.get('after_id', ['0'])[0])
                            since = float(query.get('since', ['0'])[0])
                            rows = service.db.execute('SELECT id,timestamp,elapsed,variable,value FROM samples WHERE variable=? AND id>? AND timestamp>=? ORDER BY id LIMIT ?', (variable, after, since, limit)).fetchall()
                            rows = [(*row[:4], json.loads(row[4])) for row in rows]
                            data = {'samples': [dict(zip(('id', 'timestamp', 'elapsed', 'variable', 'value'), row)) for row in rows],
                                    'next_after_id': rows[-1][0] if rows else after,
                                    'retained_from_id': service.db.execute('SELECT MIN(id) FROM samples').fetchone()[0]}
                        else:
                            self.send_json(404, {'error': 'Use /api/status, /api/variables, /api/history, /api/memory or /api/keil'})
                            return
                    self.send_json(200, data)
                except (ValueError, sqlite3.Error) as exc:
                    self.send_json(400, {'error': str(exc)})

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
                try:
                    command = self.parse_command(parsed.path)
                except (ValueError, json.JSONDecodeError) as exc:
                    self.send_json(400, {'error': str(exc)})
                    return
                if command is None:
                    self.send_json(404, {'error': 'Use POST /api/start, /api/stop, /api/reset, /api/compile, /api/download, /api/watch/add or /api/watch/remove'})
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

            def parse_command(self, path):
                actions = {'/api/start': 'start', '/api/stop': 'stop', '/api/reset': 'reset',
                           '/api/compile': 'compile', '/api/download': 'download',
                           '/api/watch/add': 'watch_add', '/api/watch/remove': 'watch_remove'}
                action = actions.get(path)
                if action is None:
                    return None
                command = {'action': action}
                if action.startswith('watch_'):
                    length = int(self.headers.get('Content-Length', '0'))
                    if length <= 0 or length > 65536:
                        raise ValueError('请求正文长度无效')
                    body = json.loads(self.rfile.read(length).decode('utf-8'))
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
                                'POST /api/watch/add', 'POST /api/watch/remove'])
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
        with self.lock:
            rows = []
            self.history_start = elapsed if self.history_start is None else self.history_start
            self.history_end = elapsed
            for name, text, number, address, typ in values:
                self.latest[name] = dict(name=name, text=text, value=number, address=f'0x{address:08X}', type=typ, timestamp=now)
                if number is not None:
                    rows.append((now, elapsed, name, json.dumps(number, allow_nan=False)))
            used = (self.db.execute('PRAGMA page_count').fetchone()[0] - self.db.execute('PRAGMA freelist_count').fetchone()[0]) * 4096
            if used >= 420000000:
                self.prune()
            try:
                self.db.executemany('INSERT INTO samples(timestamp,elapsed,variable,value) VALUES (?,?,?,?)', rows)
                self.db.commit()
            except sqlite3.OperationalError:
                self.db.rollback()
                self.prune()
                self.db.executemany('INSERT INTO samples(timestamp,elapsed,variable,value) VALUES (?,?,?,?)', rows)
                self.db.commit()

    def prune(self):
        self.db.execute('DELETE FROM samples WHERE id IN (SELECT id FROM samples ORDER BY id LIMIT 100000)')
        self.db.commit()

    def clear(self):
        with self.lock:
            self.db.execute('DELETE FROM samples')
            self.db.commit()
            self.db.execute('VACUUM')
            self.latest.clear()
            self.history_start = None
            self.history_end = 0

    def chart(self, names, start, end):
        bucket = max((end - start) / 1000, .000001)
        result = {}
        with self.lock:
            for name in names:
                points = []
                for aggregate in ('MIN', 'MAX'):
                    sql = f'SELECT elapsed,{aggregate}(CAST(value AS REAL)) FROM samples WHERE variable=? AND elapsed>=? AND elapsed<=? GROUP BY CAST((elapsed-?)/? AS INTEGER)'
                    points.extend(self.db.execute(sql, (name, start, end, start, bucket)).fetchall())
                points.sort(key=lambda pair: pair[0])
                result[name] = points
        return result

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        with self.lock:
            self.db.close()
        for suffix in ('', '-journal', '-wal', '-shm'):
            Path(str(self.path) + suffix).unlink(missing_ok=True)
        (self.root / 'endpoint.json').unlink(missing_ok=True)
