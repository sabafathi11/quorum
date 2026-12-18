"""Lifecycle regression tests using a small stand-in for the SAM worker."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager

PROXY = Path(__file__).resolve().parents[1] / 'scripts/model-service-proxy.py'
FAKE = '''
import json, os, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
started = 0
job_id = 0
predicting = False
class H(BaseHTTPRequestHandler):
    def send(self, d):
        b=json.dumps(d).encode(); self.send_response(200); self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path == "/health": return self.send({"ok":True,"loaded":True,"busy":predicting})
        if self.path.startswith("/auto/"):
            return self.send({"id":self.path[6:], "state":"done" if time.monotonic()-started > 4 else "running", "lines":["line1","line2"],"n_lines":2,"error":""})
    def do_POST(self):
        global started, job_id, predicting
        body = self.rfile.read(int(self.headers.get("Content-Length",0)))
        if self.path == "/auto":
            job_id+=1; started=time.monotonic(); return self.send({"id":f"job{job_id}","state":"queued"})
        if b"slow" in body:
            predicting = True
            time.sleep(4)
            predicting = False
        self.send({"shapes":[]})
ThreadingHTTPServer(("127.0.0.1",int(os.environ[os.environ["TEST_WORKER_PORT_ENV"]])),H).serve_forever()
'''


class ProxyTest(unittest.TestCase):
    @contextmanager
    def proxy(self, kind, idle):
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp) / 'worker.py'
            worker.write_text(FAKE)
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            prefix = 'SAM' if kind == 'sam' else 'INTERNVIDEO'
            env = dict(os.environ, TEST_WORKER_PORT_ENV=prefix + '_PORT',
                       **{prefix + '_LISTEN': '127.0.0.1',
                                      prefix + '_PORT': str(port),
                                      prefix + '_WORKER': str(worker),
                                      prefix + '_IDLE_SECONDS': str(idle)})
            env.pop('INTERNVIDEO_TOKEN', None)
            proc = subprocess.Popen([sys.executable, str(PROXY), kind], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            base = f'http://127.0.0.1:{port}'

            def call(path, payload=None, session=None):
                headers = {'Content-Type': 'application/json'}
                if session:
                    headers['X-Quorum-Model-Session'] = session
                data = json.dumps(payload).encode() if payload is not None else None
                request = urllib.request.Request(base + path, data=data, headers=headers)
                with urllib.request.urlopen(request, timeout=10) as response:
                    return json.load(response)

            try:
                for _ in range(100):
                    try:
                        self.assertFalse(call('/health')['loaded'])
                        break
                    except OSError:
                        time.sleep(.05)
                else:
                    self.fail('gateway did not start')
                yield call
            finally:
                proc.terminate()
                proc.wait(timeout=20)

    def test_internvideo_releases_after_last_distinct_session_finishes(self):
        a, b, unknown = ('a' * 64, 'b' * 64, 'c' * 64)
        with self.proxy('internvideo', 600) as call:
            self.assertEqual(call('/session/finish', {}, unknown)['state'], 'already_finished')
            self.assertFalse(call('/health')['loaded'])
            call('/predict', {'image': 'one'}, a)
            call('/predict', {'image': 'two'}, b)
            call('/predict', {'image': 'reconnected'}, a)
            self.assertEqual(call('/session/finish', {}, a)['state'], 'waiting_for_clients')
            self.assertEqual(call('/session/finish', {}, a)['state'], 'already_finished')
            self.assertTrue(call('/health')['loaded'])
            self.assertEqual(call('/session/finish', {}, b)['state'], 'released')
            self.assertFalse(call('/health')['loaded'])
            call('/predict', {'image': 'resumed'}, a)
            self.assertEqual(call('/session/finish', {}, a)['state'], 'released')

    def test_sam_defers_release_during_inference_and_auto_job(self):
        session = 'a' * 64
        with self.proxy('sam', 600) as call:
            job = call('/auto', {'video': 'x'}, session)['id']
            self.assertEqual(call('/session/finish', {}, session)['state'], 'waiting_for_work')
            self.assertTrue(call('/health')['loaded'])
            self.wait_until_unloaded(call)
            self.assertEqual(call('/auto/' + job)['state'], 'done')

            # Warm the worker first, then check that the finish request cannot
            # stop the process while a synchronous inference is still running.
            call('/', {'image': 'warmup'}, session)
            results = []
            thread = threading.Thread(target=lambda: results.append(call('/', {'image': 'slow'}, session)))
            thread.start()
            for _ in range(50):
                if call('/health').get('busy'):
                    break
                time.sleep(.02)
            else:
                self.fail('the fake worker did not start inference')
            self.assertEqual(call('/session/finish', {}, session)['state'], 'waiting_for_work')
            self.assertTrue(call('/health')['loaded'])
            thread.join(timeout=10)
            self.assertEqual(results, [{'shapes': []}])
            self.wait_until_unloaded(call)

    def wait_until_unloaded(self, call):
        for _ in range(80):
            if not call('/health')['loaded']:
                return
            time.sleep(.1)
        self.fail('worker did not unload')

    def test_untracked_client_keeps_worker_until_normal_timeout(self):
        a = 'a' * 64
        with self.proxy('sam', 1) as call:
            call('/', {'image': 'legacy'})
            call('/', {'image': 'tracked'}, a)
            self.assertEqual(call('/session/finish', {}, a)['state'], 'waiting_for_clients')
            self.assertTrue(call('/health')['loaded'])
            self.wait_until_unloaded(call)

    def test_timed_shutdown_preserves_job_status_and_protects_inference(self):
        with self.proxy('sam', 2) as call:
            job = call('/auto', {'video': 'x'})['id']
            time.sleep(3)
            self.assertTrue(call('/health')['loaded'], 'worker stopped while the job was active')
            self.wait_until_unloaded(call)
            status = call(f'/auto/{job}?since=1')
            self.assertEqual(status['state'], 'done')
            self.assertEqual(status['lines'], ['line2'])

            result = []
            thread = threading.Thread(target=lambda: result.append(call('/', {'image': 'slow'})))
            thread.start()
            time.sleep(3)
            self.assertTrue(call('/health')['loaded'], 'worker stopped during inference')
            thread.join(timeout=10)
            self.assertEqual(result, [{'shapes': []}])
            self.wait_until_unloaded(call)


if __name__ == '__main__':
    unittest.main()
