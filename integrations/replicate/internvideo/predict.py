"""Cog adapter for Quorum's InternVideo2 crop-ranking protocol."""
import json
import os
import sys
from pathlib import Path

from cog import BaseRunner, Input

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "source"))
os.environ.update({
    "INTERNVIDEO_CHECKPOINT": str(ROOT / "weights" / "internvideo2_1b_stage2.pth"),
    "INTERNVIDEO_CONFIG": str(ROOT / "source" / "demo" / "internvideo2_stage2_config.py"),
    "INTERNVIDEO_TOKENIZER": str(ROOT / "weights" / "bert-tokenizer"),
    "INTERNVIDEO2_SKIP_BERT_PRETRAIN": "1",
})


class Runner(BaseRunner):
    def setup(self):
        from service.server import Engine
        self.engine = Engine()

    def run(self, payload: str = Input(description="JSON encoded Quorum InternVideo request")) -> dict:
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError("Expected an InternVideo request object")
        return self.engine.predict(data)
