import base64
import gzip
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

import bridge


class Response(io.BytesIO):
    def __init__(self, body):
        super().__init__(json.dumps(body).encode())


class BridgeTest(unittest.TestCase):
    @patch("bridge.time.sleep")
    @patch("bridge.urllib.request.urlopen")
    def test_create_poll_and_return_output(self, open_url, sleep):
        open_url.side_effect = [Response({"id": "pred_1", "status": "starting"}),
                                Response({"id": "pred_1", "status": "succeeded", "output": {"scores": {"walk": 0.5}}})]
        result = bridge.prediction("owner/deployment", "secret", {"images": ["abc"]}, 30)
        self.assertEqual(result, {"scores": {"walk": 0.5}})
        create = open_url.call_args_list[0].args[0]
        self.assertEqual(create.full_url, "https://api.replicate.com/v1/deployments/owner/deployment/predictions")
        self.assertEqual(json.loads(json.loads(create.data)["input"]["payload"]), {"images": ["abc"]})
        self.assertEqual(open_url.call_args_list[1].args[0].full_url, "https://api.replicate.com/v1/predictions/pred_1")

    @patch("bridge.urllib.request.urlopen")
    def test_create_prediction_for_pinned_model_version(self, open_url):
        output = {"scores": {"walk": 0.5}}
        open_url.return_value = Response({"status": "succeeded", "output": output})
        version = "owner/model:" + "a" * 64
        body = {"images": ["abc"]}
        self.assertEqual(bridge.prediction(version, "secret", body, 30), output)
        create = open_url.call_args.args[0]
        self.assertEqual(create.full_url, bridge.API + "/predictions")
        self.assertEqual(json.loads(create.data), {
            "version": version,
            "input": {"payload": json.dumps(body, separators=(",", ":"))},
        })

    @patch("bridge.urllib.request.urlopen")
    def test_rejects_failed_prediction(self, open_url):
        open_url.return_value = Response({"status": "failed", "error": "out of memory"})
        with self.assertRaisesRegex(ValueError, "out of memory"):
            bridge.prediction("owner/deployment", "secret", {}, 30)

    @patch("bridge.urllib.request.urlopen")
    def test_rejects_untrusted_prediction_id(self, open_url):
        open_url.return_value = Response({"status": "starting", "id": "../../elsewhere"})
        with self.assertRaisesRegex(ValueError, "invalid prediction ID"):
            bridge.prediction("owner/deployment", "secret", {}, 30)

    @patch("bridge.urllib.request.urlopen")
    def test_small_sam_payload_uses_a_file_data_uri(self, open_url):
        open_url.return_value = Response({"status": "succeeded", "output": {"shapes": []}})
        body = {"image": "abc", "pos_points": [[4, 12]]}
        bridge.prediction("owner/deployment", "secret", body, 30, kind="sam")
        value = json.loads(open_url.call_args.args[0].data)["input"]["payload"]
        header, encoded = value.split(",", 1)
        self.assertEqual(header, "data:application/json;base64")
        self.assertEqual(json.loads(base64.b64decode(encoded)), body)

    @patch("bridge.urllib.request.urlopen")
    def test_large_sam_payload_uploads_and_deletes_the_prediction_file(self, open_url):
        url = "https://api.replicate.com/v1/files/file_1"
        response = {"shapes": [[{"type": "mask", "points": [1, 0, 0, 0, 0]}]]}
        open_url.side_effect = [Response({"id": "file_1", "urls": {"get": url}}),
                                Response({"status": "succeeded", "output": response}),
                                Response({})]
        body = {"images": ["a" * bridge.SAM_INLINE_BYTES], "shapes": [{"type": "rectangle"}]}
        self.assertEqual(bridge.prediction("owner/deployment", "secret", body, 30, kind="sam"), response)
        upload, create, delete = [call.args[0] for call in open_url.call_args_list]
        self.assertEqual(upload.full_url, bridge.API + "/files")
        self.assertIn(b'name="content"; filename="sam-request.json"', upload.data)
        self.assertEqual(json.loads(upload.data.split(b"\r\n\r\n", 1)[1].split(b"\r\n", 1)[0]), body)
        self.assertEqual(json.loads(create.data)["input"], {"payload": url})
        self.assertEqual((delete.get_method(), delete.full_url), ("DELETE", url))

    @patch("bridge.prediction")
    def test_auto_job_requests_remote_inference_and_saves_its_result(self, predict):
        contents = b"<annotations/>"
        predict.return_value = {"xml": base64.b64encode(gzip.compress(contents)).decode(),
                                "freezes": {"ranges": []}, "lines": ["Tracks found: 0"]}
        with TemporaryDirectory() as directory:
            source = Path(directory) / "source.mp4"
            source.write_bytes(b"sample")
            output = Path(directory) / "camera.xml"
            job = {"state": "queued", "cancel": threading.Event()}
            params = {"prompts": ["person"], "labels": ["person"]}
            bridge.auto_job(job, "owner/deployment", "token", source, output, params, 60)
            predict.assert_called_once_with("owner/deployment", "token", params, 60,
                                            kind="sam", video=source, cancel=job["cancel"])
            self.assertEqual(job["state"], "done")
            self.assertEqual(job["lines"], ["Tracks found: 0"])
            self.assertEqual(output.read_bytes(), contents)
            self.assertEqual(json.loads(output.with_name("camera_freezes.json").read_text()), {"ranges": []})


if __name__ == "__main__":
    unittest.main()
