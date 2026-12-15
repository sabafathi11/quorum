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

PROXY = Path(__file__).resolve().parents[1] / 'scripts/model-service-proxy.py'
FAKE = '''
import json, os, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
started = 0
class H(BaseHTTPRequestHandler):
    def send(self, d):
        b=json.dumps(d).encode(); self.send_response(200); self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path == "/health": return self.send({"ok":True,"loaded":True})
        if self.path.startswith("/auto/"):
            return self.send({"id":"job1", "state":"done" if time.monotonic()-started > 4 else "running", "lines":["line1","line2"],"n_lines":2,"error":""})
    def do_POST(self):
        global started
        self.rfile.read(int(self.headers.get("Content-Length",0)))
        if self.path == "/auto":
            started=time.monotonic(); return self.send({"id":"job1","state":"queued"})
        time.sleep(4); self.send({"shapes":[]})
ThreadingHTTPServer(("127.0.0.1",int(os.environ["SAM_PORT"])),H).serve_forever()
'''


class ProxyTest(unittest.TestCase):
    def test_job_survives_worker_shutdown_and_health_does_not_start_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp) / 'worker.py'
            worker.write_text(FAKE)
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
            code = ("import importlib.util,sys; sys.argv=['proxy','sam']; "
                    f"spec=importlib.util.spec_from_file_location('proxy',{str(PROXY)!r}); "
                    "m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
                    f"m.WORKER={str(worker)!r}; m.main()")
            env = dict(os.environ, SAM_LISTEN='127.0.0.1', SAM_PORT=str(port), SAM_IDLE_SECONDS='2')
            proc = subprocess.Popen([sys.executable, '-c', code], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            base = f'http://127.0.0.1:{port}'
            def get(path):
                return json.load(urllib.request.urlopen(base + path, timeout=4))
            def children():
                return [pid for task in Path(f'/proc/{proc.pid}/task').iterdir()
                        for pid in (task / 'children').read_text().split()]
            try:
                for _ in range(100):
                    try:
                        health = get('/health'); break
                    except OSError:
                        time.sleep(.05)
                self.assertFalse(health['loaded'])
                self.assertEqual(children(), [])
                request = urllib.request.Request(base + '/auto', data=b'{"video":"x"}', headers={'Content-Type': 'application/json'})
                self.assertEqual(json.load(urllib.request.urlopen(request, timeout=5))['id'], 'job1')
                time.sleep(3)
                self.assertTrue(children(), 'worker was stopped while the job was active')
                for _ in range(100):
                    status = get('/auto/job1?since=1')
                    if status['state'] == 'done' and not children():
                        break
                    time.sleep(.1)
                self.assertEqual(status['state'], 'done')
                self.assertEqual(status['lines'], ['line2'])
                self.assertEqual(children(), [])
                self.assertFalse(get('/health')['loaded'])
                result = []
                def infer():
                    request = urllib.request.Request(base + '/', data=b'{"image":"test"}',
                                                     headers={'Content-Type': 'application/json'})
                    result.append(json.load(urllib.request.urlopen(request, timeout=10)))
                thread = threading.Thread(target=infer)
                thread.start()
                time.sleep(3)
                self.assertTrue(children(), 'worker was stopped during an inference request')
                thread.join(timeout=10)
                self.assertEqual(result, [{'shapes': []}])
                for _ in range(80):
                    if not children():
                        break
                    time.sleep(.1)
                self.assertEqual(children(), [])
            finally:
                proc.terminate()
                proc.wait(timeout=10)


if __name__ == '__main__':
    unittest.main()
