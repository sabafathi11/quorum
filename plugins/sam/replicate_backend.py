"""Request-scoped access to a user's Quorum-compatible Replicate deployment."""
import http.client
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from integrations.replicate import bridge


@dataclass(frozen=True)
class Deployment:
    name: str
    token: str = field(repr=False)

    @classmethod
    def parse(cls, settings):
        if not isinstance(settings, dict):
            raise ValueError("Enter a Replicate deployment and API token")
        value, token = settings.get("deployment"), settings.get("token")
        match = re.fullmatch(
            r"(?:https://replicate\.com/deployments/|"
            r"https://api\.replicate\.com/v1/deployments/)?"
            r"([a-zA-Z0-9_-]{1,100}/[a-zA-Z0-9_-]{1,100})(?:/predictions)?/?",
            value.strip() if isinstance(value, str) else "")
        if not match:
            raise ValueError("Enter a Replicate deployment URL or owner/deployment")
        token = token.strip() if isinstance(token, str) else ""
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", token):
            raise ValueError("Enter a valid Replicate API token")
        return cls(match[1].lower(), token)

    def check(self):
        req = urllib.request.Request(f"{bridge.API}/deployments/{self.name}")
        req.add_unredirected_header("Authorization", "Bearer " + self.token)
        with urllib.request.urlopen(req, timeout=10):
            pass

    def error(self, exc):
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()
            return f"Replicate API returned HTTP {exc.code}"
        return str(exc).replace(self.token, "[redacted]")

    def predict(self, payload, timeout, cancel=None):
        return bridge.prediction(self.name, self.token, payload, timeout, kind="sam", cancel=cancel)

    def auto(self, job, video, output, payload, timeout):
        bridge.auto_job(job, self.name, self.token, video, output, payload, timeout)
        job["error"] = job["error"].replace(self.token, "[redacted]")
        job["lines"] = [line.replace(self.token, "[redacted]") for line in job["lines"]]


ERRORS = (OSError, http.client.HTTPException, ValueError)
