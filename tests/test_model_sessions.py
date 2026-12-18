"""Authenticated finish requests, queued jobs, and restart recovery."""
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quorum.api.app import create_app
from quorum.config import Config
from quorum.model_sessions import SESSION_HEADER


class ModelSessionsTest(unittest.TestCase):
    def test_finish_waits_for_queued_job_and_keeps_targets_across_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(data_dir=root, db_path=root / 'q.db', blob_dir=root / 'blobs',
                         upload_dir=root / 'uploads', cache_dir=root / 'cache',
                         auth_mode='token', jobs_workers=1)
            app = create_app(cfg)
            host = app.state.host
            for user in ('one', 'two'):
                host.db.insert('users', name=user, token=user, created=0)
            tab = '1' * 32
            headers = {'Authorization': 'Bearer one', 'X-Quorum-Tab': tab}
            other = {**headers, 'Authorization': 'Bearer two'}
            endpoint = 'http://model.example:32951'
            seen = []

            def recognize(ctx):
                seen.append(ctx.model_work.headers(endpoint)[SESSION_HEADER])
                return {}

            host.plugins['actions'].jobs['recognize'] = recognize
            host.blocked = lambda *_args, **_kwargs: None
            gate = threading.Event()
            host.jobs.pool.submit(gate.wait, 10)
            try:
                with TestClient(app) as client, patch('quorum.model_sessions.finish_target', return_value='released') as finish:
                    self.assertEqual(client.post('/api/model-session/finish').status_code, 401)
                    self.assertEqual(client.post('/api/model-session/finish', headers={
                        **headers, 'X-Quorum-Tab': 'invalid'}).status_code, 400)
                    response = client.post('/api/jobs', headers=headers,
                                           json={'plugin': 'actions', 'kind': 'recognize'})
                    self.assertEqual(response.json()['job']['state'], 'queued')
                    self.assertEqual(client.post('/api/model-session/finish', headers=headers).json(), {
                        'services': [{'service': 'internvideo', 'state': 'deferred'}]})
                    finish.assert_not_called()
                    gate.set()
                    # Run after the job and its deferred finish on the single worker.
                    host.jobs.pool.submit(lambda: None).result(timeout=5)
                    finish.assert_called_once_with(seen[0], 'internvideo', endpoint)
                    client.post('/api/jobs', headers=headers, json={'plugin': 'actions', 'kind': 'recognize'})
                    host.jobs.pool.submit(lambda: None).result(timeout=5)
                    self.assertEqual(seen[0], seen[1])
            finally:
                gate.set()
                host.jobs.pool.shutdown(wait=True)

            app = create_app(cfg)
            try:
                with TestClient(app) as client, patch('quorum.model_sessions.finish_target',
                                                     side_effect=['unavailable', 'released']) as finish:
                    self.assertEqual(client.post('/api/model-session/finish', headers=other).json(), {'services': []})
                    for state in ('unavailable', 'released'):
                        self.assertEqual(client.post('/api/model-session/finish', headers=headers).json(), {
                            'services': [{'service': 'internvideo', 'state': state}]})
                    self.assertEqual(client.post('/api/model-session/finish', headers=headers).json(), {'services': []})
                    self.assertEqual(finish.call_count, 2)
                    finish.assert_called_with(seen[0], 'internvideo', endpoint)
            finally:
                app.state.host.jobs.pool.shutdown(wait=True)


if __name__ == '__main__':
    unittest.main()
