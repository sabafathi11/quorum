"""A tab's model work spans queued jobs and their individual inference calls."""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import sqlite3
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass

from fastapi import HTTPException

SESSION_HEADER = "X-Quorum-Model-Session"
MODEL_JOBS = {("sam", "track"), ("sam", "auto"), ("actions", "recognize"), ("actions", "auto")}
SERVICES = {"sam": "sam", "actions": "internvideo"}
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))
LOG = logging.getLogger(__name__)


def request_session(request, user):
    tab = request.headers.get("X-Quorum-Tab")
    if tab is None:
        return None
    if not re.fullmatch(r"[0-9a-f]{32}", tab):
        raise HTTPException(400, "invalid Quorum tab ID")
    return hashlib.sha256(f'{tab}:{user["name"]}'.encode()).hexdigest()


@dataclass
class Session:
    active: int = 0
    finish_pending: bool = False
    finishing: bool = False


class ModelWork:
    def __init__(self, sessions, session, service):
        self.sessions = sessions
        self.session = session
        self.service = service
        self.targets = set()

    def headers(self, endpoint):
        target = endpoint.rstrip('/')
        if target not in self.targets:
            # Remember the actual endpoint, including capture-specific settings.
            # A server restart or a capture switch must not lose this route.
            self.sessions.db.run("INSERT OR IGNORE INTO model_session_targets VALUES (?, ?, ?)",
                                 self.session, self.service, target)
            self.targets.add(target)
        return {SESSION_HEADER: self.session}

    def close(self):
        self.sessions.end(self.session, self.service)


class ModelSessions:
    def __init__(self, db):
        self.db = db
        self.condition = threading.Condition()
        self.sessions: dict[tuple[str, str], Session] = {}

    def begin(self, session, service):
        if session is None:
            return None
        key = (session, service)
        with self.condition:
            self.condition.wait_for(lambda: key not in self.sessions or not self.sessions[key].finishing)
            state = self.sessions.setdefault(key, Session())
            state.active += 1
            state.finish_pending = False  # A new submission resumes this tab's work.
        return ModelWork(self, session, service)

    def end(self, session, service):
        key = (session, service)
        with self.condition:
            state = self.sessions[key]
            state.active -= 1
            if state.active:
                return
            if not state.finish_pending:
                del self.sessions[key]
                return
            state.finishing = True
        results = self._finish(session, service)
        if any(result['state'] == 'unavailable' for result in results):
            LOG.warning('Could not finish a deferred %s GPU session. The idle policy still applies.', service)

    def finish(self, session):
        results = []
        ready = []
        with self.condition:
            for service in SERVICES.values():
                state = self.sessions.setdefault((session, service), Session())
                if state.active:
                    state.finish_pending = True
                if state.active or state.finishing:
                    results.append({"service": service, "state": "deferred"})
                else:
                    state.finishing = True
                    ready.append(service)
        for service in ready:
            results.extend(self._finish(session, service))
        return {"services": results}

    def _finish(self, session, service):
        try:
            rows = self.db.all("SELECT endpoint FROM model_session_targets WHERE session=? AND service=?",
                               session, service)
            results = []
            for (endpoint,) in rows:
                state = finish_target(session, service, endpoint)
                if state != "unavailable":
                    self.db.run("DELETE FROM model_session_targets WHERE session=? AND service=? AND endpoint=?",
                                session, service, endpoint)
                results.append({"service": service, "state": state})
            return results
        except sqlite3.Error:
            LOG.exception('Could not read or update GPU session targets')
            return [{"service": service, "state": "unavailable"}]
        finally:
            with self.condition:
                del self.sessions[session, service]
                self.condition.notify_all()


def finish_target(session, service, endpoint):
    headers = {SESSION_HEADER: session, "Content-Type": "application/json"}
    if service == "internvideo" and (token := os.environ.get("INTERNVIDEO_TOKEN")):
        headers["Authorization"] = f"Bearer {token}"
    try:
        request = urllib.request.Request(endpoint + "/session/finish", data=b"{}", headers=headers)
        with DIRECT.open(request, timeout=20) as response:
            result = json.load(response)
    except urllib.error.HTTPError as e:
        with e:
            return "unsupported" if e.code in {400, 404, 405, 501} else "unavailable"
    except (OSError, ValueError, http.client.HTTPException):
        return "unavailable"
    state = result.get("state") if isinstance(result, dict) else None
    if state in ("released", "already_finished", "waiting_for_clients", "waiting_for_work"):
        return state
    return "unsupported"
