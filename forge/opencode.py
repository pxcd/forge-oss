"""OpenCode 2.4.2 session API."""
import base64
import json
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler


class Blocked(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class OpenCode:
    def __init__(self, url, password):
        address = urlsplit(url)
        if (address.scheme, address.hostname, address.path) != ("http", "127.0.0.1", "") or any(
            (address.username, address.password, address.query, address.fragment)
        ) or not address.port or not password:
            raise Blocked("Use an authenticated OpenCode server on 127.0.0.1.")
        self.url = url
        token = base64.b64encode(f"opencode:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}
        self.http = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, path, payload=None, *, empty_post=False, method=None):
        body = None if payload is None else json.dumps(payload).encode()
        if empty_post:
            body = b""
        try:
            with self.http.open(Request(self.url + path, body, self.headers, method=method), timeout=8) as response:
                data = response.read(2_000_000)
        except HTTPError as error:
            raise Blocked(f"OpenCode returned HTTP {error.code} for {path.split('?', 1)[0]}.") from error
        except OSError as error:
            raise Blocked("OpenCode did not respond on its configured loopback address.") from error
        return json.loads(data) if data else None

    def session(self, session_id):
        if not session_id.startswith("ses_") or not session_id[4:].isalnum():
            raise Blocked("Invalid OpenCode session ID.")
        return self.request(f"/api/session/{session_id}")["data"]

    def preflight(self, root, routes, check_cancelled):
        query = "?" + urlencode({"location[directory]": str(root)})
        deadline = time.monotonic() + 8
        while True:
            check_cancelled()
            models = self.request("/api/model" + query)["data"]
            agents = self.request("/api/agent" + query)["data"]
            missing = self.missing_route(routes, models, agents)
            if missing is None:
                return
            if time.monotonic() >= deadline:
                raise Blocked(missing)
            time.sleep(0.25)

    @staticmethod
    def missing_route(routes, models, agents):
        for role, route in routes.items():
            if not any(agent["id"] == role and agent.get("enabled", True) for agent in agents):
                return f"OpenCode agent {role} is unavailable."
            matching = [
                model for model in models
                if model["providerID"] == route["providerID"] and model["id"] == route["id"] and model["enabled"]
            ]
            if not matching or ("variant" in route and not any(
                variant["id"] == route["variant"] for variant in matching[0]["variants"]
            )):
                return f"Required model or variant for {role} is unavailable."
        return None

    def set_title(self, session_id, title):
        self.request(f"/api/session/{session_id}", {"title": title}, method="PATCH")

    def note(self, session_id, text):
        self.request(f"/api/session/{session_id}/synthetic", {"text": text, "resume": False})

    def interrupt(self, session_id):
        self.request(f"/api/session/{session_id}/interrupt", {"resume": False})

    def create_entry(self, root, model):
        session = self.request("/api/session", {
            "title": "Forge · Codex handoff", "agent": "Cartman", "model": model,
            "location": {"directory": str(root)}, "metadata": {"forgeEntry": "cli"},
        })["data"]
        if Path(session["location"]["directory"]).resolve() != root:
            raise Blocked("OpenCode put the handoff in a different directory.")
        return session

    def create_worker(self, job, role, model):
        session = self.request("/api/session", {
            "title": f"Forge {job.id[:8]} · {role}", "agent": role, "model": model,
            "location": {"directory": str(job.root)}, "metadata": {"forgeRun": job.id, "forgeMulti": "files" in job.policy,
                         "forgeHostedReview": getattr(job, "hosted_review", False)},
            "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
        })["data"]
        if (Path(session["location"]["directory"]).resolve() != job.root
                or session.get("agent") != role or not matches_model(session.get("model", {}), model)):
            raise Blocked(f"{role} opened with the wrong location, agent, or model.")
        return session["id"]

    def prompt(self, session_id, text):
        self.request(f"/api/session/{session_id}/prompt", {"text": text})

    def answer(self, session_id, role, model, check_cancelled, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            check_cancelled()
            session = self.session(session_id)
            if session.get("outcome") == "succeeded":
                messages = self.request(f"/api/session/{session_id}/message")["data"]
                replies = [item for item in messages if item["type"] == "assistant"]
                if len(replies) != 1:
                    raise Blocked(f"{role} returned {len(replies)} model replies. Expected one.")
                reply = replies[0]
                if (reply.get("error") or reply.get("finish") != "stop"
                        or reply["agent"] != role or not matches_model(reply["model"], model)
                        or any(part["type"] == "tool" for part in reply["content"])):
                    raise Blocked(f"{role} did not complete with the pinned route and tool-free contract.")
                return "".join(part["text"] for part in reply["content"] if part["type"] == "text")
            if session.get("outcome") in ("failed", "interrupted"):
                raise Blocked(f"{role}'s OpenCode session {session['outcome']}.")
            time.sleep(0.3)
        raise Blocked(f"{role} exceeded its inference deadline.")


def matches_model(observed, expected):
    return (observed.get("providerID") == expected["providerID"]
            and observed.get("id") == expected["id"]
            and (observed.get("variant") or "default") == expected.get("variant", "default"))
