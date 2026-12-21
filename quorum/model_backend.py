"""Explicit model backend selection for a Quorum process."""
import os


def replicate_url(service):
    backend = os.environ.get("QUORUM_MODEL_BACKEND", "local").strip().lower()
    if backend == "local":
        return None
    if backend != "replicate":
        raise ValueError("QUORUM_MODEL_BACKEND must be local or replicate")
    port = {"sam": 33950, "internvideo": 33951}[service]
    return os.environ.get(f"QUORUM_REPLICATE_{service.upper()}_URL") or f"http://127.0.0.1:{port}/"
