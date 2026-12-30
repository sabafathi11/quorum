"""Keep model HTTP endpoints available while idle GPU workers exit completely."""
import hmac
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

KIND = sys.argv[1]
if KIND not in ('sam', 'internvideo'):
    raise SystemExit('expected sam or internvideo')
PREFIX = 'SAM' if KIND == 'sam' else 'INTERNVIDEO'
ROOT = Path(__file__).resolve().parents[1]
WORKER = Path(os.environ.get(PREFIX + '_WORKER') or
              ROOT / ('plugins/sam/service/server.py' if KIND == 'sam' else 'plugins/actions/service/server.py'))
LISTEN = os.environ.get(PREFIX + '_LISTEN', '127.0.0.1')
PORT = int(os.environ.get(PREFIX + '_PORT', '32950' if KIND == 'sam' else '32951'))
IDLE = float(os.environ.get(PREFIX + '_IDLE_SECONDS', '600'))
MODEL = 'InternVideo2-Stage2-1B-224p-f4'
TERMINAL = {'done', 'failed', 'cancelled'}
lock = threading.RLock()
start_lock = threading.Lock()
worker = None
worker_port = None
active = 0
last_used = time.monotonic()
jobs = {}
participants = set()  # None represents callers without session support.
SESSION_HEADER = 'X-Quorum-Model-Session'
stopping = False


def call_worker(port, method, path, body=None, headers=None, timeout=900):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def vram_mib():
    try:
        output = subprocess.check_output(
            ['nvidia-smi', '--query-gpu=memory.used,memory.total',
             '--format=csv,noheader,nounits'], text=True, timeout=4)
        used, total = map(int, output.splitlines()[0].split(','))
        return {'used': used, 'total': total, 'free': total - used}
    except (OSError, ValueError, subprocess.SubprocessError, IndexError):
        return {}


def fail_jobs(message):
    for job in jobs.values():
        if job.get('state') not in TERMINAL:
            job.update(state='failed', error=message)


def ensure_worker():
    global worker, worker_port
    # start_lock serializes startup without blocking health or job status.
    if worker is not None and worker.poll() is None:
        return worker_port
    with lock:
        if worker is not None:
            fail_jobs('model worker exited unexpectedly')
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()
    env = os.environ.copy()
    env.update({PREFIX + '_LISTEN': '127.0.0.1', PREFIX + '_PORT': str(port), PREFIX + '_IDLE_SECONDS': '0'})
    proc = subprocess.Popen([sys.executable, str(WORKER)], env=env)
    with lock:
        worker, worker_port = proc, port
    deadline = time.monotonic() + 120
    headers = {}
    if KIND == 'internvideo' and os.environ.get('INTERNVIDEO_TOKEN'):
        headers['Authorization'] = 'Bearer ' + os.environ['INTERNVIDEO_TOKEN']
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError('model worker exited during startup')
        try:
            status, _ = call_worker(port, 'GET', '/health', headers=headers, timeout=1)
            if status == 200:
                print(f'[{KIND}] worker started pid={proc.pid}', flush=True)
                return port
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(.1)
    proc.terminate()
    raise RuntimeError('model worker did not start within 120 seconds')


def release_worker():
    global worker, worker_port
    participants.clear()
    proc = worker
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    print(f'[{KIND}] worker stopped pid={proc.pid}', flush=True)
    worker = worker_port = None


def release_if_idle():
    """Called with lock held, including after a finish or completed request."""
    if worker is None or active or any(j.get('state') not in TERMINAL for j in jobs.values()):
        return False
    if participants and not (IDLE > 0 and time.monotonic() - last_used >= IDLE):
        return False
    release_worker()
    return True


def maintain():
    global last_used
    while not stopping:
        time.sleep(1)
        with lock:
            if worker is None:
                continue
            if worker.poll() is not None:
                if active:
                    continue  # A request may already be starting its replacement.
                fail_jobs('model worker exited unexpectedly')
                release_worker()
                continue
            if KIND == 'sam':
                for jid, old in list(jobs.items()):
                    if old.get('state') in TERMINAL:
                        continue
                    try:
                        status, data = call_worker(worker_port, 'GET', '/auto/' + jid, timeout=1)
                        if status == 200:
                            jobs[jid] = json.loads(data)
                            if jobs[jid].get('state') in TERMINAL:
                                last_used = time.monotonic()
                        elif status == 404:
                            old.update(state='failed', error='job disappeared from model worker')
                            last_used = time.monotonic()
                    except (OSError, ValueError, http.client.HTTPException):
                        pass
            release_if_idle()


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def send(self, status, body):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def authorized(self):
        token = os.environ.get('INTERNVIDEO_TOKEN', '') if KIND == 'internvideo' else ''
        if token and not hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + token):
            self.send(401, {'error': 'invalid InternVideo bearer token'})
            return False
        return True

    def health(self):
        with lock:
            alive = worker is not None and worker.poll() is None
            if alive:
                try:
                    headers = {'Authorization': self.headers.get('Authorization', '')}
                    return call_worker(worker_port, 'GET', '/health', headers=headers, timeout=1)
                except (OSError, http.client.HTTPException):
                    pass
        if KIND == 'sam':
            checkpoints = ['original']
            if os.path.isfile(os.environ.get('SAM_PEOPLE_R8_CKPT', '')):
                checkpoints.append('people_r8')
            return 200, {'ok': True, 'vram': vram_mib(), 'busy': False, 'loaded': False,
                         'job': None, 'max_objects': int(os.environ.get('SAM_MAX_OBJECTS', '20')),
                         'checkpoints': checkpoints, 'loaded_checkpoint': None}
        return 200, {'ready': True, 'model': MODEL, 'error': '', 'loaded': False, 'frames_per_clip': 4}

    def do_GET(self):
        if not self.authorized():
            return
        path = urllib.parse.urlsplit(self.path)
        if path.path == '/health' or (KIND == 'sam' and path.path == '/'):
            return self.send(*self.health())
        if KIND == 'sam' and path.path.startswith('/auto/'):
            jid = path.path[len('/auto/'):].strip('/')
            with lock:
                job = jobs.get(jid)
                if job is not None:
                    result = dict(job)
                    try:
                        since = int(urllib.parse.parse_qs(path.query).get('since', ['0'])[0])
                    except ValueError:
                        return self.send(400, {'error': 'invalid since'})
                    result['lines'] = result.get('lines', [])[since:]
                    return self.send(200, result)
        self.send(404, {'error': 'not found'})

    def do_POST(self):
        global active, last_used
        if not self.authorized():
            return
        path = urllib.parse.urlsplit(self.path).path
        # SAM clients probe availability with an empty POST; do not start a worker.
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if length < 0 or (KIND == 'internvideo' and length > 1_000_000):
                return self.send(413, {'error': 'invalid request size'})
            body = self.rfile.read(length)
            session = self.headers.get(SESSION_HEADER)
            if session is not None and not re.fullmatch(r'[0-9a-f]{64}', session):
                return self.send(400, {'error': 'invalid model session'})
            if path == '/session/finish':
                if session is None:
                    return self.send(400, {'error': 'a model session is required'})
                with lock:
                    if session not in participants:
                        state = 'already_finished'
                    else:
                        participants.remove(session)
                        if release_if_idle():
                            state = 'released'
                        elif participants:
                            state = 'waiting_for_clients'
                        else:
                            state = 'waiting_for_work'
                return self.send(200, {'state': state})
            if KIND == 'sam' and path == '/' and body.strip() in (b'', b'{}'):
                return self.send(400, {'error': 'empty request'})
            if KIND == 'internvideo' and path != '/predict':
                return self.send(404, {'error': 'use POST /predict'})
            cancel = KIND == 'sam' and path.startswith('/auto/') and path.endswith('/cancel')
            if cancel:
                jid = path[len('/auto/'):-len('/cancel')]
            with lock:
                if cancel:
                    job = jobs.get(jid)
                    if job is None:
                        return self.send(404, {'error': f'no job {jid}'})
                    if job.get('state') in TERMINAL:
                        return self.send(200, {'id': jid, 'state': job['state'], 'cancelling': False})
                else:
                    participants.add(session)
                active += 1
            try:
                with start_lock:
                    port = ensure_worker()
                headers = {'Content-Type': self.headers.get('Content-Type', 'application/json')}
                if self.headers.get('Authorization'):
                    headers['Authorization'] = self.headers['Authorization']
                # Keep counting inference even if the upstream caller times out.
                status, result = call_worker(port, 'POST', self.path, body, headers, timeout=None)
                if KIND == 'sam' and path == '/auto' and status == 200:
                    item = json.loads(result)
                    with lock:
                        jobs[item['id']] = {'id': item['id'], 'state': item['state'], 'error': '',
                                            'lines': [], 'n_lines': 0, 'seconds': 0}
            finally:
                with lock:
                    active -= 1
                    last_used = time.monotonic()
                    release_if_idle()
            self.send(status, result)
        except Exception as e:
            print(f'[{KIND}] request failed: {e}', file=sys.stderr, flush=True)
            self.send(503, {'error': f'model service unavailable: {e}'})


def shutdown(signum, frame):
    global stopping
    stopping = True
    # systemd also terminates children in the service cgroup.
    with lock:
        release_worker()
    raise SystemExit(0)


def main():
    signal.signal(signal.SIGTERM, shutdown)
    threading.Thread(target=maintain, daemon=True).start()
    server = ThreadingHTTPServer((LISTEN, PORT), Handler)
    server.daemon_threads = True
    print(f'[{KIND}] gateway on {LISTEN}:{PORT}, idle timeout {IDLE:g}s', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
