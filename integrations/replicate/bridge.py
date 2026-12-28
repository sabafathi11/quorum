"""Loopback-only bridge from Quorum's model protocols to Replicate."""
import argparse
import base64
import gzip
import http.client
import json
import math
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

API = "https://api.replicate.com/v1"
MODEL = "InternVideo2-Stage2-1B-224p-f4"
SAM_MAX_BYTES = 99_000_000  # Leave room for multipart headers within the 100 MB upload limit.
SAM_INLINE_BYTES = 180_000  # Base64 increases the size by about a third.
DEPLOYMENT = r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+"
MODEL_VERSION = DEPLOYMENT + r":[a-f0-9]{64}"


def prediction(target, token, body, timeout, *, kind="internvideo", video=None, cancel=None):
    deadline = time.monotonic() + timeout
    uploads = []

    def request(path, data=None, *, content_type="application/json", method=None, headers=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Replicate prediction timed out")
        req = urllib.request.Request(API + path, data=data, method=method, headers={
            "Content-Type": content_type,
            "User-Agent": "quorum-replicate-bridge/1.0",
            **(headers or {}),
        })
        req.add_unredirected_header("Authorization", "Bearer " + token)
        with urllib.request.urlopen(req, timeout=min(remaining, 65)) as response:
            if method == "DELETE":
                return None
            result = json.load(response)
        if not isinstance(result, dict):
            raise ValueError("Replicate returned an invalid API response")
        return result

    def upload(raw, filename, content_type):
        boundary = uuid.uuid4().hex
        prefix = (f"--{boundary}\r\n"
                  f'Content-Disposition: form-data; name="content"; filename="{filename}"\r\n'
                  f"Content-Type: {content_type}\r\n\r\n").encode()
        uploaded = request("/files", prefix + raw + f"\r\n--{boundary}--\r\n".encode(),
                           content_type=f"multipart/form-data; boundary={boundary}")
        file_id = uploaded.get("id")
        if isinstance(file_id, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", file_id):
            uploads.append(file_id)
        urls = uploaded.get("urls")
        value = urls.get("get") if isinstance(urls, dict) else None
        if not isinstance(value, str) or not value.startswith("https://"):
            raise ValueError("Replicate did not return a file download URL")
        return value

    raw = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
    if kind == "sam":
        if len(raw) > SAM_MAX_BYTES:
            raise ValueError("SAM request exceeds Replicate's file upload limit. Reduce SAM track_batch_frames.")
        if len(raw) <= SAM_INLINE_BYTES:
            value = "data:application/json;base64," + base64.b64encode(raw).decode()
        else:
            value = upload(raw, "sam-request.json", "application/json")
    else:
        value = raw.decode()

    inputs = {"payload": value}
    if isinstance(video, Path):
        inputs["video"] = upload(video.read_bytes(), "source.mp4", "video/mp4")
    elif video:
        inputs["video"] = video
    payload = {"input": inputs}
    if ":" in target:
        path = "/predictions"
        payload["version"] = target
    else:
        path = f"/deployments/{target}/predictions"
    remaining = max(5, math.ceil(deadline - time.monotonic()))
    result = request(path, json.dumps(payload).encode(),
                     headers={"Cancel-After": f"{remaining}s"})
    while result.get("status") in ("starting", "processing"):
        # Construct the URL ourselves rather than forwarding credentials to a URL
        # returned by a remote response.
        ident = result.get("id", "")
        if not isinstance(ident, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", ident):
            raise ValueError("Replicate returned an invalid prediction ID")
        if time.monotonic() >= deadline:
            raise TimeoutError("Replicate prediction timed out; check it in the Replicate dashboard")
        delay = min(1, max(0, deadline - time.monotonic()))
        if cancel is not None and cancel.wait(delay):
            result = request(f"/predictions/{ident}/cancel", b"{}")
            if result.get("status") in ("starting", "processing"):
                time.sleep(delay)
            continue
        if cancel is None:
            time.sleep(delay)
        result = request(f"/predictions/{ident}")
    if result.get("status") in ("succeeded", "failed", "canceled", "aborted"):
        for file_id in uploads:
            try:
                request(f"/files/{file_id}", method="DELETE")
            except (OSError, http.client.HTTPException):
                pass
    if result.get("status") != "succeeded":
        raise ValueError("Replicate prediction failed: " + str(result.get("error") or result.get("status")))
    output = result.get("output")
    if not isinstance(output, dict):
        raise ValueError("Replicate prediction returned an invalid output")
    return output


def atomic_write(path, contents):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(contents)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def auto_job(job, target, token, video, output, params, timeout):
    cancel = job["cancel"]
    try:
        source = video
        if video.stat().st_size > SAM_MAX_BYTES:
            bucket = os.environ.get("REPLICATE_SAM_VIDEO_BUCKET")
            if not bucket:
                raise ValueError("Videos over 99 MB require REPLICATE_SAM_VIDEO_BUCKET")
            import boto3
            s3 = boto3.client("s3")
            key = f"quorum-replicate/{uuid.uuid4().hex}{video.suffix}"
            s3.upload_file(str(video), bucket, key)
            source = s3.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key},
                                               ExpiresIn=min(604800, math.ceil(timeout) + 300))
        job["state"] = "running"
        if cancel.is_set():
            return
        result = prediction(target, token, params, timeout, kind="sam", video=source, cancel=cancel)
        if cancel.is_set():
            return
        xml = gzip.decompress(base64.b64decode(result["xml"], validate=True))
        freeze = output.with_name(output.stem + "_freezes.json")
        if "freezes" in result:
            atomic_write(freeze, json.dumps(result["freezes"]).encode())
        else:
            freeze.unlink(missing_ok=True)
        atomic_write(output, xml)
        job.update(state="done", lines=result.get("lines", []))
    except Exception as exc:
        job.update(state="failed", error=str(exc))
    finally:
        if cancel.is_set() and job["state"] != "done":
            job["state"] = "cancelled"
        job["finished"] = time.monotonic()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("kind", choices=["sam", "internvideo"])
    p.add_argument("--port", type=int)
    p.add_argument("--timeout", type=float, default=900)
    args = p.parse_args()
    if not math.isfinite(args.timeout) or args.timeout < 5:
        p.error("--timeout must be at least 5 seconds")
    token = os.environ.get("REPLICATE_API_TOKEN", "")
    prefix = "REPLICATE_" + args.kind.upper()
    deployment = os.environ.get(prefix + "_DEPLOYMENT", "")
    version = os.environ.get(prefix + "_MODEL_VERSION", "")
    if not token:
        p.error("set REPLICATE_API_TOKEN")
    if deployment and version:
        p.error(f"set either {prefix}_DEPLOYMENT or {prefix}_MODEL_VERSION")
    if deployment and not re.fullmatch(DEPLOYMENT, deployment):
        p.error(f"set {prefix}_DEPLOYMENT=owner/deployment")
    if not deployment and not re.fullmatch(MODEL_VERSION, version):
        p.error(f"set {prefix}_DEPLOYMENT=owner/deployment or {prefix}_MODEL_VERSION=owner/model:version_id")
    target = deployment or version
    data_dir = Path(os.environ.get("REPLICATE_SAM_DATA_DIR") or Path(__file__).resolve().parents[2] / "data").resolve()
    media_root = Path(os.environ.get("REPLICATE_SAM_MEDIA_ROOT") or data_dir).resolve()
    jobs = {}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def send(self, code, value):
            data = json.dumps(value).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            path = urlsplit(self.path)
            if args.kind == "sam" and path.path.startswith("/auto/"):
                with lock:
                    job = jobs.get(path.path.split("/")[-1])
                if job is None:
                    return self.send(404, {"error": "Unknown SAM auto job"})
                try:
                    since = int(parse_qs(path.query).get("since", ["0"])[0])
                except ValueError:
                    return self.send(400, {"error": "Invalid log offset"})
                snapshot = {k: job[k] for k in ("id", "state", "error", "lines")}
                snapshot["lines"] = snapshot["lines"][since:]
                return self.send(200, snapshot)
            if self.path in ("/", "/health"):
                # Configuration check only; does not start a billable prediction.
                return self.send(200, {"ok": True, "ready": True, "model": MODEL,
                                       "loaded": False, "frames_per_clip": 4})
            self.send(404, {"error": "not found"})

        def do_POST(self):
            if self.path == "/session/finish":
                return self.send(200, {"state": "already_finished"})
            if args.kind == "sam" and re.fullmatch(r"/auto/[a-f0-9]+/cancel", self.path):
                with lock:
                    job = jobs.get(self.path.split("/")[2])
                if job is None:
                    return self.send(404, {"error": "Unknown SAM auto job"})
                job["cancel"].set()
                return self.send(200, {"state": job["state"], "cancelling": True})
            auto = args.kind == "sam" and self.path == "/auto"
            if not auto and self.path != ("/" if args.kind == "sam" else "/predict"):
                return self.send(404, {"error": "not found"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                limit = SAM_MAX_BYTES if args.kind == "sam" else 1_000_000
                if size < 0:
                    return self.send(400, {"error": "invalid content length"})
                if size > limit:
                    detail = "Reduce SAM track_batch_frames." if args.kind == "sam" else "Send four JPEG crops."
                    return self.send(413, {"error": f"Request exceeds {limit} bytes. {detail}"})
                body = json.loads(self.rfile.read(size) or b"{}")
            except (ValueError, UnicodeError):
                return self.send(400, {"error": "invalid JSON request"})
            if not isinstance(body, dict) or not body:
                return self.send(400, {"error": "expected a nonempty JSON object"})
            if auto:
                try:
                    video = Path(body.pop("video")).resolve(strict=True)
                    output = Path(body.pop("output")).resolve()
                    if not video.is_file() or not video.is_relative_to(media_root):
                        raise ValueError("Video must be inside REPLICATE_SAM_MEDIA_ROOT")
                    if output.suffix != ".xml" or not output.is_relative_to(data_dir / "sam_auto"):
                        raise ValueError("Output must be inside REPLICATE_SAM_DATA_DIR/sam_auto")
                except (OSError, TypeError, ValueError, KeyError) as exc:
                    return self.send(400, {"error": str(exc)})
                ident = uuid.uuid4().hex
                job = {"id": ident, "state": "queued", "error": "", "lines": [], "cancel": threading.Event()}
                with lock:
                    for old_id, old in list(jobs.items()):
                        if time.monotonic() - old.get("finished", time.monotonic()) > 3600:
                            del jobs[old_id]
                    jobs[ident] = job
                threading.Thread(target=auto_job, daemon=True,
                                 args=(job, target, token, video, output, body, args.timeout)).start()
                return self.send(200, {"id": ident, "state": job["state"]})
            try:
                self.send(200, prediction(target, token, body, args.timeout, kind=args.kind))
            except urllib.error.HTTPError as exc:
                with exc:
                    detail = exc.read(1000).decode(errors="replace")
                self.send(502, {"error": f"Replicate API returned HTTP {exc.code}: {detail}"})
            except TimeoutError as exc:
                self.send(504, {"error": str(exc)})
            except (OSError, http.client.HTTPException, ValueError) as exc:
                self.send(502, {"error": str(exc)})

    port = args.port or (33950 if args.kind == "sam" else 33951)
    print(f"{args.kind} Replicate bridge listening on 127.0.0.1:{port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
