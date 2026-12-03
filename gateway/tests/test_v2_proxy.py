"""Gateway /v2 proxy against a fake upstream (local HTTP server). Run: pytest gateway/tests"""
import hashlib, json, os, sys, threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import main  # noqa: E402

SEEN = []
HEADERS = []          # request headers the fake upstream received on POST
RAW = b'{"b": 1,  "a":[1, 2],\n"u":"\xc3\xa9"}\n'   # deliberately odd formatting: must survive byte-for-byte


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, code, body, extra=()):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in extra: self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        SEEN.append(("GET", self.path, None))
        p = self.path
        if p == "/status/done": self._send(200, RAW, [("X-CF-Evaluator-Sha256", "ab")])
        elif p == "/status/busy": self._send(202, b'{"state":"queued"}', [("Retry-After", "30")])
        elif p == "/health": self._send(503, b'{"ready":false}')
        elif p.startswith("/evaluator/"): self._send(200, b'{"phase":"ready"}')
        else: self._send(404, b'{"error":"NOT_FOUND"}')

    def do_POST(self):
        n = int(self.headers.get("Content-Length", -1))
        if n < 0 or self.headers.get("Transfer-Encoding"):
            return self._send(411, b'{"error":"CONTENT_LENGTH_REQUIRED"}')
        body = self.rfile.read(n)
        HEADERS.append({k.lower(): v for k, v in self.headers.items()})
        SEEN.append(("POST", self.path, hashlib.sha256(body).hexdigest(), n, self.headers.get("Content-Type")))
        if self.path == "/evaluate":
            if b"mismatch" in body[:4096]: return self._send(409, b'{"error":"EVALUATOR_MISMATCH"}')
            return self._send(202, b'{"request_id":"r1"}', [("Location", "/status/r1"), ("X-Request-ID", "r1")])
        if self.path == "/evaluator": return self._send(202, b'{"install_url":"/evaluator/x"}')
        self._send(404, b"{}")


@pytest.fixture(scope="module")
def upstream():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % srv.server_address[1]
    srv.shutdown()


@pytest.fixture
def client(upstream, monkeypatch):
    monkeypatch.setenv("V2_SERVICE_URL", upstream)
    monkeypatch.delenv("V2_ADMIN_TOKEN", raising=False)
    SEEN.clear()
    return TestClient(main.app)


def test_status_passthrough_bytes_and_headers(client):
    r = client.get("/v2/status/done")
    assert r.status_code == 200 and r.content == RAW
    assert r.headers["content-length"] == str(len(RAW))
    assert r.headers["x-cf-evaluator-sha256"] == "ab"


def test_status_202_and_404(client):
    r = client.get("/v2/status/busy")
    assert r.status_code == 202 and r.headers["retry-after"] == "30"
    r = client.get("/v2/status/nope")
    assert r.status_code == 404 and r.json()["error"] == "NOT_FOUND"


def test_evaluate_202_location_rewritten_and_409(client):
    r = client.post("/v2/evaluate", files={"design_zip": ("d.zip", b"x" * 100)}, data={"request_id": "r1"})
    assert r.status_code == 202 and r.content == b'{"request_id":"r1"}'
    assert r.headers["location"] == "/v2/status/r1"
    r = client.post("/v2/evaluate", data={"request_id": "mismatch"})
    assert r.status_code == 409 and r.json()["error"] == "EVALUATOR_MISMATCH"


def test_large_upload_identical_with_content_length(client):
    blob = os.urandom(40 * 1024 * 1024)
    r = client.post("/v2/evaluator", files={"evaluator_zip": ("e.zip", blob)})
    assert r.status_code == 202
    m, path, digest, n, ctype = SEEN[-1]
    assert path == "/evaluator" and ctype.startswith("multipart/form-data")
    assert n > len(blob)
    r = client.post("/v2/evaluator", content=blob, headers={"Content-Type": "application/octet-stream"})
    assert r.status_code == 202
    assert SEEN[-1][2] == hashlib.sha256(blob).hexdigest() and SEEN[-1][3] == len(blob)


def test_evaluator_get_and_health(client):
    assert client.get("/v2/evaluator/abc123").json() == {"phase": "ready"}
    r = client.get("/v2/health")
    assert r.status_code == 503 and r.json()["ready"] is False      # the evaluator's answer, plus the gateway's
    assert r.json()["eda_version"] == main.housekeeping.VERSION and "disk" in r.json()


def test_bad_ids_not_forwarded(client):
    assert client.get("/v2/status/..%2f..%2fx").status_code == 404
    assert not SEEN


def test_upstream_down_503(monkeypatch):
    monkeypatch.setenv("V2_SERVICE_URL", "http://127.0.0.1:1")
    c = TestClient(main.app)
    for r in (c.get("/v2/health"), c.post("/v2/evaluate", data={"a": "b"})):
        assert r.status_code == 503 and r.json()["error"] == "V2_UNREACHABLE"


def test_not_configured_503(monkeypatch):
    monkeypatch.setenv("V2_SERVICE_URL", "")
    r = TestClient(main.app).get("/v2/status/x")
    assert r.status_code == 503 and r.json()["error"] == "V2_NOT_CONFIGURED"


def test_admin_token(client, monkeypatch):
    monkeypatch.setenv("V2_ADMIN_TOKEN", "s3")
    assert client.post("/v2/evaluator", data={"a": "b"}).status_code == 401
    r = client.post("/v2/evaluator", data={"a": "b"}, headers={"Authorization": "Bearer s3"})
    assert r.status_code == 202


def test_gateway_health(client):
    assert client.get("/health").json() == {"status": "ok", "eda_version": main.housekeeping.VERSION}


@pytest.mark.parametrize("method", ["get", "post"])
def test_v1_evaluate_is_gone_and_never_forwarded(client, method):
    kw = {"files": {"design_zip": ("d.zip", b"x" * 10)}} if method == "post" else {}
    r = getattr(client, method)("/evaluate", **kw)
    assert r.status_code == 410
    body = r.json()
    assert body["error"]["code"] == "V1_RETIRED" and body["error"]["retryable"] is False
    assert "/v2/evaluate" in body["error"]["message"]
    assert SEEN == []      # nothing reached the v2 service


def test_no_v1_services_referenced():
    src = (Path(main.__file__)).read_text()
    for name in ("verilator-api", "openlane-api", ":8001", ":8003"):
        assert name not in src


def test_evaluate_streams_evaluator_zip_with_design(client):
    evaluator = os.urandom(2 * 1024 * 1024)
    r = client.post('/v2/evaluate', files={
        'design_zip': ('design.zip', b'dummy design'),
        'evaluator_zip': ('evaluator.zip', evaluator),
        'evaluator_sig': ('evaluator.sig', b'detached signature'),
    }, data={'request_id': 'r1'})
    assert r.status_code == 202
    assert SEEN[-1][1] == '/evaluate' and SEEN[-1][3] > len(evaluator)


def test_unsigned_override_headers_preserved(client, monkeypatch):
    def reply(self):
        self._send(200, RAW, [('X-CF-V2-Allow-Unsigned', '1'), ('X-CF-Evaluator-Unsigned', '1'),
                             ('X-CF-Phase', 'done'), ('X-CF-Scope-Backend', 'cfscope')])
    monkeypatch.setattr(Fake, 'do_GET', reply)
    r = client.get('/v2/status/done')
    assert r.content == RAW
    assert r.headers['x-cf-v2-allow-unsigned'] == '1'
    assert r.headers['x-cf-evaluator-unsigned'] == '1'
    assert r.headers['x-cf-phase'] == 'done'
    assert r.headers['x-cf-scope-backend'] == 'cfscope'


def test_a_deadline_is_kept_only_for_an_accepted_evaluation_under_the_same_id(client, monkeypatch, tmp_path):
    """Pen test: a refused request, or one whose header names another evaluation, must not set a deadline (the
    watchdog would cancel that other evaluation)."""
    import time, jobs
    monkeypatch.setattr(jobs, "_store", jobs.Store(None))
    past = str(time.time() - 100)
    client.post("/v2/evaluate", data={"request_id": "mismatch"}, headers={"X-CF-Request-Id": "r1", "X-CF-Deadline": past})
    assert jobs.store().data == {}                                   # refused by the evaluator (409)
    client.post("/v2/evaluate", files={"design_zip": ("d.zip", b"x")}, data={"request_id": "r1"},
                headers={"X-CF-Request-Id": "victim-5HjH8ZqfoW-a", "X-CF-Deadline": past})
    assert jobs.store().data == {}                                   # accepted as r1, header named another one
    future = time.time() + 3600
    client.post("/v2/evaluate", files={"design_zip": ("d.zip", b"x")}, data={"request_id": "r1"},
                headers={"X-CF-Request-Id": "r1", "X-CF-Deadline": str(future)})
    assert jobs.store().data["r1"]["deadline"] == pytest.approx(future)
    client.post("/v2/evaluate", files={"design_zip": ("d.zip", b"x")}, data={"request_id": "r1"},
                headers={"X-CF-Request-Id": "r1", "X-CF-Deadline": str(time.time() + 6 * 86400)})
    assert jobs.store().data["r1"]["deadline"] < time.time() + 86500        # never beyond the 24 h bound


def test_the_deadline_reaches_the_evaluator(client):
    """Quest 3 end-to-end test (29 Nov 2026): the evaluator was never told the validator's deadline, so after a
    restart past it the evaluator ran the abandoned design again until the watchdog's cancel got through. The
    loader takes X-CF-Deadline with X-CF-Request-Id natively (a request past it is never started again)."""
    import time
    HEADERS.clear()
    client.post("/v2/evaluate", files={"design_zip": ("d.zip", b"x")}, data={"request_id": "r1"},
                headers={"X-CF-Request-Id": "r1", "X-CF-Deadline": "%d" % (time.time() + 3600), "X-Other": "dropped"})
    sent = HEADERS[-1]
    assert abs(float(sent["x-cf-deadline"]) - (time.time() + 3600)) < 5 and sent["x-cf-request-id"] == "r1"
    assert "x-other" not in sent


def test_only_a_sane_deadline_is_passed_on(client):
    """Pen test (1.0.7): the loader refuses with 400 INVALID_DEADLINE a deadline more than 7 days ahead or not plain
    decimal, which would fail every evaluation; the gateway passes on only a checked one, bounded at 24 h."""
    import time
    for bad in ("1e10", "nan", "inf", "-5", "abc", str(time.time() + 8 * 86400), str(time.time() - 3 * 86400)):
        HEADERS.clear()
        client.post("/v2/evaluate", files={"design_zip": ("d.zip", b"x")}, data={"request_id": "r1"},
                    headers={"X-CF-Request-Id": "r1", "X-CF-Deadline": bad})
        assert "x-cf-deadline" not in HEADERS[-1], bad
    HEADERS.clear()
    client.post("/v2/evaluate", files={"design_zip": ("d.zip", b"x")}, data={"request_id": "r1"},
                headers={"X-CF-Request-Id": "r1", "X-CF-Deadline": str(time.time() + 3 * 86400)})
    assert float(HEADERS[-1]["x-cf-deadline"]) < time.time() + 86500          # 66 h asked: bounded at 24 h


def test_cancel_and_jobs_need_the_admin_token_when_set(client, monkeypatch):
    monkeypatch.setenv("V2_ADMIN_TOKEN", "s3cret")
    assert client.get("/v2/jobs").status_code == 401
    assert client.post("/v2/cancel/r1").status_code == 401
    assert client.post("/v2/cancel/r1", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/v2/jobs", headers={"Authorization": "Bearer s3cret"}).status_code == 200


# ------------------------------------------------------------------ pen test (EDA server 1.0.8): the token guards all of /v2
V2_ROUTES = [("POST", "/v2/evaluate"), ("GET", "/v2/status/done"), ("GET", "/v2/jobs"), ("POST", "/v2/cancel/r1"),
             ("POST", "/v2/cancel-all"), ("GET", "/v2/evaluator"), ("GET", "/v2/evaluator/" + "a" * 64),
             ("POST", "/v2/evaluator")]


def test_with_a_token_every_v2_route_but_health_needs_it(client, monkeypatch):
    monkeypatch.setenv("V2_ADMIN_TOKEN", "s3cret")
    for method, path in V2_ROUTES:
        for auth in (None, "Bearer wrong", "s3cret", "Bearer s3cret ", "bearer s3cret"):
            r = client.request(method, path, headers={"Authorization": auth} if auth else {},
                               files={"design_zip": ("d.zip", b"x")} if method == "POST" else None)
            assert r.status_code == 401 and r.json()["error"] == "ADMIN_TOKEN_REQUIRED", (method, path, auth)
    assert SEEN == []                                  # nothing refused ever reached the evaluator
    assert client.get("/v2/health").status_code == 503          # open (the fake evaluator says not ready)
    assert client.get("/health").status_code == 200
    ok = {"Authorization": "Bearer s3cret"}
    assert client.get("/v2/status/done", headers=ok).status_code == 200
    r = client.post("/v2/evaluate", files={"design_zip": ("d.zip", b"x")}, data={"request_id": "r1"}, headers=ok)
    assert r.status_code == 202


def test_without_a_token_v2_stays_open_and_the_start_warns(client, monkeypatch):
    assert client.get("/v2/status/done").status_code == 200
    assert client.get("/v2/jobs").status_code == 200
    warning = main.token_warning()
    assert "V2_ADMIN_TOKEN is not set" in warning and "openssl rand -hex 32" in warning and "EDA_ADMIN_TOKEN" in warning
    monkeypatch.setenv("V2_ADMIN_TOKEN", "s3cret")
    assert main.token_warning() is None


class FakeBackend:
    def __init__(self, n, digest=None):
        self.jobs = [{"request_id": f"j{i}", "phase": "queued", "created": 1.0} for i in range(n)]
        self.digest = digest

    def unfinished(self):
        return self.jobs

    def design_hash(self, rid):
        return self.digest


def test_unfinished_jobs_are_capped(client, monkeypatch):
    import jobs
    monkeypatch.setattr(jobs, "_backend", FakeBackend(4))
    monkeypatch.delenv("CF_V2_MAX_UNFINISHED_JOBS", raising=False)
    send = lambda rid: client.post("/v2/evaluate", files={"design_zip": ("d.zip", b"x")}, data={"request_id": rid},
                                   headers={"X-CF-Request-Id": rid})
    r = send("new")
    assert r.status_code == 429 and r.json()["error"]["code"] == "TOO_MANY_UNFINISHED_JOBS"
    assert r.headers["retry-after"] and SEEN == []           # refused before the upload reached the evaluator
    assert send("j2").status_code == 202                     # one the evaluator already holds is not new
    monkeypatch.setenv("CF_V2_MAX_UNFINISHED_JOBS", "5")
    assert send("new").status_code == 202
    monkeypatch.setattr(jobs, "_backend", FakeBackend(3))
    monkeypatch.delenv("CF_V2_MAX_UNFINISHED_JOBS")
    assert send("other").status_code == 202 and jobs._uploads_in_flight == 0


def test_the_design_hash_is_named(client, monkeypatch):
    import jobs
    monkeypatch.setattr(jobs, "_backend", FakeBackend(0, "cd" * 32))
    assert client.get("/v2/status/done").headers["x-cf-design-sha256"] == "cd" * 32
    assert client.get("/v2/status/busy").headers["x-cf-design-sha256"] == "cd" * 32
    r = client.post("/v2/evaluate", files={"design_zip": ("d.zip", b"x")}, data={"request_id": "r1"})
    assert r.headers["x-cf-design-sha256"] == "cd" * 32
    monkeypatch.setattr(jobs, "_backend", FakeBackend(0, None))
    assert "x-cf-design-sha256" not in client.get("/v2/status/done").headers


def test_the_real_backend_reads_the_design_hash(tmp_path, monkeypatch):
    import sqlite3, jobs
    (tmp_path / "loader").mkdir()
    db = sqlite3.connect(tmp_path / "loader" / "http.sqlite")
    db.execute("CREATE TABLE jobs (request_id TEXT, design_hash TEXT)")
    db.execute("INSERT INTO jobs VALUES ('r1', ?)", ("ef" * 32,))
    db.commit(); db.close()
    monkeypatch.setenv("CF_V2_ROOT", str(tmp_path))
    assert jobs.RealBackend().design_hash("r1") == "ef" * 32 and jobs.RealBackend().design_hash("r2") is None
