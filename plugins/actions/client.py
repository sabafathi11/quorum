"""Direct HTTP transport for a model on localhost, LAN or Tailscale."""
import json
import urllib.error
import urllib.parse
import urllib.request

DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class InternVideo:
    def __init__(self, url, token="", timeout=180):
        self.url = str(url or "").strip().rstrip("/")
        parsed = urllib.parse.urlsplit(self.url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.query or parsed.fragment or parsed.username:
            raise ValueError("set an InternVideo service URL such as http://100.x.y.z:32951")
        self.token, self.timeout = token, timeout

    def call(self, path, body=None, timeout=None, model_work=None):
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if model_work:
            headers.update(model_work.headers(self.url))
        req = urllib.request.Request(self.url + path, headers=headers,
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with DIRECT.open(req, timeout=timeout or self.timeout) as response:
                result = json.load(response)
        except urllib.error.HTTPError as e:
            raise ValueError(f"InternVideo service answered {e.code}: {e.read(1000).decode(errors='replace')}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ValueError(f"cannot reach InternVideo at {self.url}: {e}; check the service and Tailscale connection") from None
        except (ValueError, UnicodeError):
            raise ValueError("InternVideo service returned invalid JSON") from None
        if not isinstance(result, dict):
            raise ValueError("InternVideo service returned an invalid response")
        return result
