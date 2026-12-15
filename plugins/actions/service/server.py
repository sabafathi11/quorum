"""One resident InternVideo2 model, HTTP crops in / cosine rankings out."""
from __future__ import annotations

import base64
import hmac
import json
import os
import sys
import threading
import traceback
import time
import gc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import schema

LOCK = threading.RLock()
STATE = {"ready": True, "model": schema.MODEL, "error": "", "frames_per_clip": 4, "loaded": False}
LAST_USED = time.monotonic()
IDLE_SECONDS = float(os.environ.get("INTERNVIDEO_IDLE_SECONDS", "600"))
ENGINE = None


class Engine:
    def __init__(self):
        import hashlib
        import torch
        from demo.utils import frames2tensor, setup_internvideo2
        from demo_config import Config, eval_dict_leaf
        checkpoint = Path(os.environ["INTERNVIDEO_CHECKPOINT"])
        expected = os.environ.get("INTERNVIDEO_CHECKPOINT_SHA256", "df8cdbe9c3c9f65fbba777afc9ee6fbf58e6d68c4aec2827cac8e2a98d0a8446")
        digest = hashlib.sha256()
        with checkpoint.open("rb") as f:
            for block in iter(lambda: f.read(8 * 1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != expected:
            raise ValueError("checkpoint SHA-256 does not match the tested Stage 2 1B weights")
        cfg = eval_dict_leaf(Config.from_file(os.environ["INTERNVIDEO_CONFIG"]))
        cfg.model.vision_encoder.pretrained = None
        cfg.model.text_encoder.pretrained = os.environ["INTERNVIDEO_TOKENIZER"]
        bert_config = Path(cfg.model.text_encoder.config)
        if not bert_config.is_absolute():
            from demo import utils
            cfg.model.text_encoder.config = str(Path(utils.__file__).resolve().parents[1] / bert_config)
        cfg.pretrained_path = str(checkpoint)
        cfg.model.vision_encoder.use_checkpoint = False
        cfg.model.vision_encoder.checkpoint_num = 0
        cfg.deepspeed.enable = False
        cfg.device = os.environ.get("INTERNVIDEO_DEVICE", "cuda:0")
        self.model, _ = setup_internvideo2(cfg)
        self.model.eval()
        self.torch, self.frames2tensor, self.device = torch, frames2tensor, torch.device(cfg.device)
        self.cache = {}
        STATE["checkpoint_sha256"] = digest.hexdigest()

    def predict(self, body):
        import cv2
        import numpy as np
        vocab = schema.prompts(body.get("prompts"))
        raw = body.get("images")
        if not isinstance(raw, list) or len(raw) != 4:
            raise ValueError("provide exactly four base64 JPEG crops")
        images = []
        for value in raw:
            if not isinstance(value, str) or len(value) > 150000:
                raise ValueError("each crop must be a base64 JPEG of at most 150000 characters")
            try:
                data = base64.b64decode(value, validate=True)
            except ValueError:
                raise ValueError("crop is not valid base64") from None
            # JPEG dimensions are checked before OpenCV allocates decoded pixels.
            import io
            from PIL import Image
            with Image.open(io.BytesIO(data)) as header:
                if header.format != "JPEG" or header.size != (224, 224):
                    raise ValueError("each crop must be a 224×224 JPEG")
            image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                raise ValueError("cannot decode JPEG crop")
            images.append(image)
        # A single GPU forward at a time, including text encoding; health is independent.
        with LOCK, self.torch.inference_mode():
            phrases = [p for group in vocab.values() for p in group]
            key = tuple(phrases)
            if key not in self.cache:
                if len(self.cache) >= 8:
                    self.cache.clear()
                self.cache[key] = self.torch.cat([self.model.get_txt_feat(p) for p in phrases])
            tensor = self.frames2tensor(images, fnum=4, device=self.device)
            sims = (self.model.get_vid_feat(tensor) @ self.cache[key].T).float().cpu().numpy()[0]
            scores, offset = {}, 0
            for label, group in vocab.items():
                scores[label] = float(sims[offset:offset + len(group)].max())
                offset += len(group)
        return schema.prediction({"model": schema.MODEL, "scores": scores}, vocab)


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def authorized(self):
        token = os.environ.get("INTERNVIDEO_TOKEN", "")
        if token and not hmac.compare_digest(self.headers.get("Authorization", ""), f"Bearer {token}"):
            self.reply(401, {"error": "invalid InternVideo bearer token"})
            return False
        return True

    def do_GET(self):
        if self.path != "/health":
            return self.reply(404, {"error": "use GET /health or POST /predict"})
        if self.authorized():
            self.reply(200, STATE)

    def do_POST(self):
        if not self.authorized():
            return
        if self.path != "/predict":
            return self.reply(404, {"error": "use POST /predict"})
        try:
            self.connection.settimeout(30)
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1000000:
                return self.reply(413, {"error": "request must be 1–1000000 bytes"})
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("request must be a JSON object")
            global ENGINE, LAST_USED
            with LOCK:
                try:
                    if ENGINE is None:
                        try:
                            ENGINE = Engine()
                        except Exception as e:
                            STATE.update(ready=False, error=f"model initialization failed: {e}")
                            raise
                        STATE.update(ready=True, loaded=True, error="")
                    result = ENGINE.predict(body)
                finally:
                    LAST_USED = time.monotonic()
            self.reply(200, result)
        except (ValueError, TypeError, OSError) as e:
            self.reply(400, {"error": str(e)})
        except Exception as e:
            traceback.print_exc()
            self.reply(500, {"error": f"inference failed: {e}"})


def idle_reaper():
    global ENGINE
    while True:
        time.sleep(min(max(IDLE_SECONDS / 4, 1), 30))
        with LOCK:
            if (IDLE_SECONDS > 0 and ENGINE is not None
                    and time.monotonic() - LAST_USED >= IDLE_SECONDS):
                import torch
                ENGINE.cache.clear()
                ENGINE.model.to("cpu")
                ENGINE = None
                gc.collect()
                torch.cuda.empty_cache()
                STATE["loaded"] = False
                print("InternVideo2 idle model unloaded", flush=True)


if __name__ == "__main__":
    threading.Thread(target=idle_reaper, daemon=True).start()
    server = ThreadingHTTPServer((os.environ.get("INTERNVIDEO_LISTEN", "127.0.0.1"),
                                  int(os.environ.get("INTERNVIDEO_PORT", "32951"))), Handler)
    server.daemon_threads = True
    server.serve_forever()
