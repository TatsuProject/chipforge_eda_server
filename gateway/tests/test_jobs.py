"""Abandoned evaluations are cancelled (gateway/jobs.py). Run: pytest gateway/tests"""
import asyncio
import importlib
import io
import json
import os
import sqlite3
import struct
import sys
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import jobs  # noqa: E402

H = 3600


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "root"
    (r / "loader").mkdir(parents=True)
    db = sqlite3.connect(r / "loader" / "http.sqlite")
    db.executescript("CREATE TABLE jobs (request_id TEXT, sha TEXT, phase TEXT, created REAL, forwarded INTEGER);"
                     "CREATE TABLE installs (sha TEXT, attempt INTEGER, phase TEXT, error TEXT, unsigned INTEGER);")
    db.commit(); db.close()
    monkeypatch.setenv("CF_V2_ROOT", str(r))
    for k in ("CF_V2_WATCHDOG", "CF_V2_MAX_JOB_SECONDS", "CF_V2_MAX_DEADLINE_SECONDS", "CF_V2_ABANDONED_GAP_SECONDS",
              "CF_V2_DEADLINE_GRACE_SECONDS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(jobs, "_store", None)
    monkeypatch.setattr(jobs, "_backend", jobs.RealBackend())
    jobs.recent.clear()
    return r


def job(root, rid, phase, created):
    db = sqlite3.connect(root / "loader" / "http.sqlite")
    db.execute("INSERT INTO jobs VALUES (?,?,?,?,?)", (rid, "a" * 64, phase, created, int(phase == "running")))
    db.commit(); db.close()


@pytest.fixture
def docker(monkeypatch):
    """The loader's POST /cancel/<id> as the evaluator would answer it (recorded as cf-cancel's arguments)."""
    calls = []

    async def fake_cancel(rid, reason, timeout=660):
        calls.append(["cf-cancel", "--reason", reason, "--", rid])
        return {"exit": 0, "output": json.dumps({"request_id": rid, "cancelled": True})}
    monkeypatch.setattr(jobs, "loader_cancel", fake_cancel)
    return calls


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_the_stuck_validators_are_cleaned_up(root, docker):
    """Ours on Nov 10: one evaluation running for 25 h and three designs queued behind it, the newest the current one."""
    now = time.time()
    job(root, "old-running", "running", now - 25 * H)
    job(root, "abandoned-1", "queued", now - 17.5 * H)
    job(root, "abandoned-2", "queued", now - 10.5 * H)
    job(root, "current", "queued", now - 3.3 * H)
    done = run(jobs.watch_once())
    assert sorted(done) == ["abandoned-1", "abandoned-2", "old-running"]
    assert [c[-1] for c in docker] == sorted(done, key=lambda r: ["old-running", "abandoned-1", "abandoned-2"].index(r))
    assert all(c[:2] == ["cf-cancel", "--reason"] and c[3] == "--" for c in docker)   # the ID never reads as an option


def test_a_healthy_validator_loses_nothing(root, docker):
    """RT21: only its current evaluation is unfinished (running for 3 h, no deadline yet): left alone."""
    now = time.time()
    job(root, "current", "running", now - 3 * H)
    assert run(jobs.watch_once()) == [] and docker == []
    assert jobs.store().data["current"]["started_at"]                          # its start is recorded


def test_a_batch_sent_together_is_kept(root, docker):
    now = time.time()
    for i in range(4):
        job(root, f"b{i}", "queued" if i else "running", now - 2 * H + i * 20)
    assert run(jobs.watch_once()) == [] and docker == []


def test_an_all_mode_batch_sent_over_hours_is_kept(root, docker):
    """Pen test: a batch of 8 sent 4 at a time; the 5th goes out hours after the first ones. They all carry the
    batch's deadline: none is cancelled for being older than the newest."""
    now = time.time()
    for i in range(1, 4):
        job(root, f"b{i}", "queued", now - 3 * H)
        jobs.note_deadline(f"b{i}", str(now + 4 * H))
    job(root, "b5", "running", now)
    jobs.note_deadline("b5", str(now + 4 * H))
    assert run(jobs.watch_once()) == [] and docker == []


def test_ids_that_could_read_as_options_are_refused(root):
    for bad in ("-h", "--reason", ".hidden", "a" * 129):
        assert not jobs.ID.match(bad)
        jobs.note_deadline(bad, str(time.time() + 60))
    assert jobs.store().data == {}


def test_a_passed_deadline_is_enforced(root, docker, monkeypatch):
    now = time.time()
    job(root, "late", "running", now - 2 * H)
    jobs.note_deadline("late", str(now - 60))                                  # passed a minute ago
    job(root, "fine", "running", now - 2 * H + 5)
    jobs.note_deadline("fine", str(now + H))
    assert run(jobs.watch_once()) == ["late"]
    monkeypatch.setattr(jobs, "_store", None)                                   # the gateway restarted
    assert jobs.store().data["fine"]["deadline"] == pytest.approx(now + H)       # deadlines are kept on disk


def test_a_deadline_overrides_the_age_cap(root, docker):
    """A validator that sent a deadline later than the cap is trusted with it."""
    now = time.time()
    job(root, "long", "running", now - 8 * H)
    jobs.note_deadline("long", str(now + 600))
    assert run(jobs.watch_once()) == []


def test_the_challenge_servers_window_alone_decides(root, docker):
    """A 9 h (or any) evaluation window needs no change on the EDA server: a deadline past the no-deadline age cap
    (7 h 40 min) is kept as sent, and the evaluation is left running until it passes."""
    now = time.time()
    jobs.note_deadline("nine", str(now + 9 * H))
    assert jobs.store().data["nine"]["deadline"] == now + 9 * H
    job(root, "nine", "running", now)
    assert run(jobs.watch_once(lambda: now + 8 * H)) == []                     # past 7 h 40 min: still running
    assert docker == []
    run(jobs.watch_once(lambda: now + 9 * H + 60))
    assert docker and "nine" in docker[-1]                                     # cancelled once its own deadline passed


def test_a_nonsense_deadline_is_bounded(root, monkeypatch):
    now = time.time()
    jobs.note_deadline("days", str(now + 5 * 86400))
    assert jobs.store().data["days"]["deadline"] <= time.time() + 24 * H
    monkeypatch.setenv("CF_V2_MAX_DEADLINE_SECONDS", "3600")
    jobs.note_deadline("short", str(now + 9 * H))
    assert jobs.store().data["short"]["deadline"] <= time.time() + H


def test_switched_off(root, docker, monkeypatch):
    monkeypatch.setenv("CF_V2_WATCHDOG", "0")
    job(root, "old", "running", time.time() - 25 * H)
    assert run(jobs.watch_once()) == [] and docker == []


def test_a_failed_cancel_is_retried_later(root, monkeypatch):
    calls = []

    async def failing(rid, reason, timeout=660):
        calls.append(rid)
        return {"exit": None, "output": "the evaluator's loader is not reachable"}
    monkeypatch.setattr(jobs, "loader_cancel", failing)
    now = time.time()
    job(root, "old", "running", now - 25 * H)
    assert run(jobs.watch_once()) == [] and len(calls) == 1
    run(jobs.watch_once())
    assert len(calls) == 1                                                      # not hammered
    assert run(jobs.watch_once(lambda: now + 200)) == [] and len(calls) == 2    # retried after 2 min


def test_bad_deadline_headers_are_ignored(root):
    for rid, dl in (("x", "soon"), ("../etc", "1"), ("y", str(time.time() + 30 * 86400)), (None, "1"), ("z", None)):
        jobs.note_deadline(rid, dl)
    assert jobs.store().data == {}


# ------------------------------------------------------------------ the loader's HTTP cancel (no Docker socket)
def test_cancel_goes_to_the_loaders_http_cancel(tmp_path, monkeypatch):
    """EDA server 1.0.8: the gateway cancels through the loader's POST /cancel/<id> (with the token), not docker exec;
    200 -> cancelled, 404 unknown request -> exit 3, anything else -> failed (retried), no answer -> None."""
    from aiohttp import web
    seen = []

    async def cancel(request):
        seen.append((request.match_info["rid"], request.headers.get("X-CF-Reason"),
                     request.headers.get("Authorization"), await request.read()))
        rid = request.match_info["rid"]
        if rid == "unknown":
            return web.json_response({"error": {"code": "NOT_FOUND", "message": "Unknown request ID."}}, status=404)
        if rid == "stuck":
            return web.json_response({"error": {"code": "CANCEL_FAILED"}}, status=502)
        return web.json_response({"request_id": rid, "cancelled": True})

    async def scenario():
        app = web.Application()
        app.router.add_post("/cancel/{rid}", cancel)
        runner = web.AppRunner(app); await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0); await site.start()
        port = site._server.sockets[0].getsockname()[1]
        monkeypatch.setenv("V2_SERVICE_URL", f"http://127.0.0.1:{port}")
        try:
            return [await jobs.loader_cancel(rid, "deadline passed \u2013 gone") for rid in ("r1", "unknown", "stuck")]
        finally:
            await runner.cleanup()
    monkeypatch.setenv("V2_ADMIN_TOKEN", "s3cret")
    ok, unknown, stuck = run(scenario())
    assert ok["exit"] == 0 and unknown["exit"] == 3 and stuck["exit"] == 1
    assert seen[0] == ("r1", "deadline passed ? gone", "Bearer s3cret", b"")
    monkeypatch.setenv("V2_SERVICE_URL", "http://127.0.0.1:1")                 # nothing listens
    assert run(jobs.loader_cancel("r1", "x", timeout=5))["exit"] is None


def test_the_gateway_needs_no_docker_socket():
    import yaml
    compose = yaml.safe_load((Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text())
    gw = compose["services"]["eda-gateway"]
    assert not any("docker.sock" in str(v) for v in gw.get("volumes") or [])
    assert "V2_ADMIN_TOKEN=${V2_ADMIN_TOKEN:-}" in compose["services"]["v2-evaluator"]["environment"]
    assert not hasattr(jobs, "docker_exec")


# ------------------------------------------------------------------ the mock: one evaluation at a time, cancellable
def _zip(tag):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("top.v", f"// {tag}\n")
    return buf.getvalue()


@pytest.fixture
def mock(tmp_path, monkeypatch):
    cfg = tmp_path / "eda_mock.json"
    cfg.write_text(json.dumps({"delay_seconds": 2, "status": "PASSED"}))
    monkeypatch.setenv("EDA_MOCK_FILE", str(cfg))
    monkeypatch.setenv("CF_V2_ROOT", str(tmp_path / "nothing"))
    monkeypatch.setenv("CF_V2_WATCHDOG", "0")                 # the test drives it
    import v2_mock, main
    importlib.reload(v2_mock); importlib.reload(jobs); importlib.reload(main)
    yield TestClient(main.app)
    monkeypatch.delenv("EDA_MOCK_FILE")                      # leave the modules as the other tests expect them
    importlib.reload(v2_mock); importlib.reload(jobs); importlib.reload(main)


def send(c, rid, tag, deadline=None):
    h = {"X-CF-Request-Id": rid, **({"X-CF-Deadline": str(deadline)} if deadline else {})}
    return c.post("/v2/evaluate", files={"design_zip": ("d.zip", _zip(tag), "application/zip")},
                  data={"mode": "DEV", "request_id": rid}, headers=h)


def test_mock_runs_one_at_a_time_and_a_cancel_frees_the_machine(mock):
    assert send(mock, "a", "a").status_code == 202
    assert send(mock, "b", "b").status_code == 202
    j = {x["request_id"]: x["phase"] for x in mock.get("/v2/jobs").json()["jobs"]}
    assert j == {"a": "running", "b": "queued"}
    assert mock.get("/v2/status/b").headers["X-CF-Phase"] == "queued"
    r = mock.post("/v2/cancel/a", headers={"X-CF-Reason": "deadline passed"})
    assert r.status_code == 200 and r.json()["cancelled"]
    done = mock.get("/v2/status/a")
    assert done.status_code == 200 and done.json()["status"] == "ERROR"
    assert done.json()["problems"][0]["code"] == "EVALUATION_CANCELLED"
    assert {x["request_id"]: x["phase"] for x in mock.get("/v2/jobs").json()["jobs"]} == {"b": "running"}
    time.sleep(2.2)
    assert mock.get("/v2/status/b").json()["status"] == "PASSED"


def test_mock_watchdog_cancels_past_its_deadline(mock, monkeypatch):
    monkeypatch.setenv("CF_V2_WATCHDOG", "1")
    send(mock, "late", "x", deadline=time.time() - 120)
    send(mock, "next", "y", deadline=time.time() + 600)
    assert run(jobs.watch_once()) == ["late"]
    assert mock.get("/v2/status/late").json()["problems"][0]["code"] == "EVALUATION_CANCELLED"
    assert mock.get("/v2/jobs").json()["jobs"][0]["request_id"] == "next"
    assert mock.get("/v2/health").json()["watchdog"]["recent_cancellations"][0]["request_id"] == "late"


def test_unknown_or_bad_ids(mock):
    assert mock.post("/v2/cancel/..%2F..").status_code in (404, 405)
    r = mock.post("/v2/cancel/nope")
    assert r.status_code == 200 and r.json()["cancelled"]                       # unknown: nothing to stop


def test_the_kill_switch_cancels_everything(mock):
    for rid in ("k1", "k2", "k3"):
        send(mock, rid, rid)
    r = mock.post("/v2/cancel-all", headers={"X-CF-Reason": "kill switch #1"})
    assert r.status_code == 200 and sorted(r.json()["cancelled"]) == ["k1", "k2", "k3"]
    assert mock.get("/v2/jobs").json()["jobs"] == []
    assert mock.get("/v2/status/k2").json()["problems"][0]["code"] == "EVALUATION_CANCELLED"
    assert mock.post("/v2/cancel-all").json()["cancelled"] == []              # nothing left: fine


def test_the_kill_switch_needs_the_token_when_set(mock, monkeypatch):
    monkeypatch.setenv("V2_ADMIN_TOKEN", "s3cret")
    assert mock.post("/v2/cancel-all").status_code == 401
    assert mock.post("/v2/cancel-all", headers={"Authorization": "Bearer s3cret"}).status_code == 200


def test_a_quest3_run_counts_as_started(root):
    """Quest 3 end-to-end test (29 Nov 2026): loader 2.0.6 keeps a quest-engine run in phase "queued" but records
    when it started; /v2/jobs reports that start (a restarted validator reads it to tell a late start from a slow
    design). Older loader tables without `started` keep working (the other tests)."""
    db = sqlite3.connect(root / "loader" / "http.sqlite")
    db.executescript("DROP TABLE jobs; CREATE TABLE jobs (request_id TEXT, sha TEXT, phase TEXT, created REAL, "
                     "forwarded INTEGER, started REAL);")
    now = time.time()
    db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?)", ("q3-run", "a" * 64, "queued", now - 600, 1, now - 590))
    db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?)", ("waiting", "a" * 64, "queued", now - 60, 1, None))
    db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?)", ("odd", "a" * 64, "queued", now - 30, 1, "garbage"))
    db.commit(); db.close()
    run(jobs.watch_once())
    st = jobs.store()
    assert st.data["q3-run"]["started_at"] == pytest.approx(now - 590)
    assert not st.data["waiting"].get("started_at") and not st.data["odd"].get("started_at")


def test_the_mock_caps_unfinished_jobs_too(mock, monkeypatch):
    monkeypatch.setenv("CF_V2_MAX_UNFINISHED_JOBS", "2")
    assert send(mock, "c1", "a").status_code == 202 and send(mock, "c2", "b").status_code == 202
    r = send(mock, "c3", "c")
    assert r.status_code == 429 and r.json()["error"]["code"] == "TOO_MANY_UNFINISHED_JOBS"
    assert send(mock, "c2", "b").status_code == 202                          # re-sent: not new
    assert mock.get("/v2/status/c1").headers["X-CF-Design-Sha256"] == __import__("hashlib").sha256(_zip("a")).hexdigest()
    mock.post("/v2/cancel/c1")
    assert send(mock, "c3", "c").status_code == 202
