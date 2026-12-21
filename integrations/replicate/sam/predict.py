"""Cog adapter for Quorum's SAM interactive and tracking protocol."""
import json
import os
import pathlib
import gzip
import base64
import sys
import threading
from tempfile import TemporaryDirectory
from typing import Optional

from cog import BaseRunner, Input, Path

ROOT = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT / "sam_source"), str(ROOT / "service")]
os.environ["SAM_CKPT"] = str(ROOT / "weights" / "sam3.1_multiplex_fp16.safetensors")
os.environ["SAM_IDLE_SECONDS"] = "0"
os.environ["SAM_ANNOTATOR"] = str(ROOT / "annotator")

AUTO_FLAGS = set("""chunk_frames overlap_frames frame_stride max_resolution fill_hole_area
prompt_search_stride max_obj_ptrs grounding_batch freeze_min_frames freeze_gap_ms freeze_gap_mult""".split())


class Runner(BaseRunner):
    def setup(self):
        import server
        self.server = server
        server.load_model()

    def run(self, payload: Path = Input(description="JSON file containing a Quorum SAM request"),
            video: Optional[Path] = Input(default=None, description="Source video for auto-annotation")) -> dict:
        with payload.open("rb") as request:
            data = json.load(request)
        if not isinstance(data, dict) or not data:
            raise ValueError("Expected a nonempty SAM request")
        if video is not None:
            return self.auto(data, video)
        if "shapes" in data and (not data["shapes"] or any(shape is None for shape in data["shapes"])):
            raise ValueError("Replicate tracking requires an explicit seed shape for each object")
        return self.server.predict_masks(data, persist_states=False)

    def auto(self, data, video):
        flags = data.get("flags", [])
        if len(flags) % 2 or any(not flag.startswith("--") or flag[2:] not in AUTO_FLAGS
                                 for flag in flags[::2]):
            raise ValueError("Unsupported SAM auto-annotation flags")
        for value in flags[1::2]:
            float(value)
        with TemporaryDirectory() as tmp:
            output = pathlib.Path(tmp) / "annotations.xml"
            job = self.server.Job({**data, "video": str(video), "output": str(output)})
            # The annotator changes thread-local autocast state. Give each
            # batch its own thread and restore the process-wide loaders.
            torch = self.server.torch
            load, load_state = torch.load, torch.nn.Module.load_state_dict
            try:
                worker = threading.Thread(target=self.server.run_job, args=(job,))
                worker.start()
                worker.join()
            finally:
                torch.load, torch.nn.Module.load_state_dict = load, load_state
            if job.state != "done" or not output.is_file():
                raise RuntimeError(job.error or "SAM auto-annotation produced no XML")
            result = {"xml": base64.b64encode(gzip.compress(output.read_bytes())).decode(),
                      "lines": job.lines}
            freeze = output.with_name("annotations_freezes.json")
            if freeze.is_file():
                result["freezes"] = json.loads(freeze.read_text())
            return result
