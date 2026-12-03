"""ChipForge EDA gateway, npu-v2 only.

Routes:
  GET  /health   liveness of the gateway itself (no evaluation is run)
  /v2/*          pass-through to the v2 evaluator service (v2_proxy.py); with EDA_MOCK_FILE set, answered by
                 the mock instead (v2_mock.py, testing only)
  /v2/jobs, /v2/cancel/<id>   unfinished evaluations; cancel one (jobs.py: abandoned ones are cancelled automatically)
  /evaluate      the retired npu-v1 route: 410 Gone, with a pointer to /v2/evaluate

V2_ADMIN_TOKEN: when set, every /v2/* route but GET /v2/health needs `Authorization: Bearer <token>` (evaluate,
status, jobs, cancel, evaluator installs): validators send EDA_ADMIN_TOKEN, which must be the same value. Without it
anyone who can reach port 8080 could queue jobs, read or cancel evaluations (pen test, EDA server 1.0.8). Empty =
open, as before, with a warning at start.

npu-v1 has ended; its simulation and synthesis services are no longer part of this server.
"""
import asyncio
import os
import secrets

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import housekeeping
import jobs
from v2_proxy import active_evaluator, router as _v2_router
import v2_mock

app = FastAPI(title="ChipForge EDA Tools Gateway", version="6.0.0",
              docs_url=None, redoc_url=None, openapi_url=None)  # no free schema for a scanner
if v2_mock.enabled():             # TESTING ONLY: EDA_MOCK_FILE answers /v2/* itself (no evaluator needed)
    print(f"[MOCK] v2 mock mode ON ({v2_mock.EDA_MOCK_FILE}): no EDA tools run; never use this to evaluate "
          f"real submissions", flush=True)
    app.include_router(v2_mock.router)
else:
    app.include_router(_v2_router)   # /v2/* pass-through; 503 unless V2_SERVICE_URL is set
app.include_router(jobs.router)       # /v2/jobs, /v2/cancel/<id>: abandoned evaluations are cancelled (jobs.py)

OPEN_V2 = ("/v2/health",)            # the validators' pre-flight check and health reports: never needs the token


def token_refused(path: str, authorization: bytes):
    """401 unless the request carries V2_ADMIN_TOKEN (compared in constant time), for every /v2/* path but /v2/health.
    None when it may go on (also when no token is configured)."""
    if not (path == "/v2" or path.startswith("/v2/")) or path in OPEN_V2:
        return None
    token = os.environ.get("V2_ADMIN_TOKEN", "")
    if not token:
        return None
    if secrets.compare_digest(authorization, ("Bearer " + token).encode()):
        return None
    return JSONResponse({"error": "ADMIN_TOKEN_REQUIRED",
                         "message": "This EDA server needs its token: send `Authorization: Bearer <V2_ADMIN_TOKEN>` "
                                    "(validators: EDA_ADMIN_TOKEN in .env, the same value)."},
                        status_code=401, headers={"Cache-Control": "no-store", "WWW-Authenticate": "Bearer"})


def token_warning():
    """The loud start-up warning when no V2_ADMIN_TOKEN is set (the gateway still works, open, as before 1.0.8)."""
    if os.environ.get("V2_ADMIN_TOKEN", ""):
        return None
    bar = "[gateway] " + "!" * 100
    return "\n".join([bar,
                      "[gateway] WARNING: V2_ADMIN_TOKEN is not set: anyone who can reach this port can queue evaluations "
                      "(ahead of your validator's), read their results and cancel them.",
                      "[gateway] Generate one with `openssl rand -hex 32`, put it in .env as V2_ADMIN_TOKEN=<token> and "
                      "the SAME value as EDA_ADMIN_TOKEN in the validator's .env; then `make start` here and restart "
                      "the validator.",
                      bar])


class V2Token:
    """Plain ASGI middleware (uploads stream through untouched): checks the token before any route runs, so a
    refused request's body is never read."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            auth = next((v for k, v in scope.get("headers") or [] if k == b"authorization"), b"")
            refused = token_refused(scope.get("path", ""), auth)
            if refused is not None:
                await refused(scope, receive, send)
                return
        await self.app(scope, receive, send)


app.add_middleware(V2Token)


@app.get("/health")
async def health():
    """Liveness for validators' pre-flight check (no evaluation is run). /v2/health is the evaluator's."""
    return {"status": "ok", "eda_version": housekeeping.VERSION}


async def _cleanup_loop():
    """Old evaluator versions are deleted every CF_V2_PRUNE_SECONDS (housekeeping.py)."""
    await asyncio.sleep(60)                          # let the evaluator start
    while True:
        try:
            await housekeeping.prune("periodic", await active_evaluator())
        except Exception as e:                       # never let housekeeping take the gateway down
            print(f"[cleanup] failed: {type(e).__name__}", flush=True)
        await asyncio.sleep(housekeeping.prune_seconds())


async def _sweep_loop():
    """What finished evaluations left is deleted every CF_V2_SWEEP_SECONDS, from the start (housekeeping.py)."""
    await asyncio.sleep(20)
    while True:
        try:
            await housekeeping.sweep_designs("periodic")
        except Exception as e:
            print(f"[cleanup] design sweep failed: {type(e).__name__}", flush=True)
        await asyncio.sleep(housekeeping.sweep_seconds())


@app.on_event("startup")
async def _start_cleanup():
    print(f"[gateway] EDA server {housekeeping.VERSION}", flush=True)
    warning = token_warning()
    if warning:
        print(warning, flush=True)
    if not v2_mock.enabled():
        app.state.cleanup = asyncio.create_task(_cleanup_loop())
        app.state.sweep = asyncio.create_task(_sweep_loop())
    # from the start: evaluations an older version left running for nobody are cancelled (jobs.py)
    app.state.watchdog = asyncio.create_task(jobs.loop())


V1_GONE = {
    "success": False,
    "error": {
        "code": "V1_RETIRED", "category": "client", "fault": "client", "retryable": False,
        "stage": "gateway",
        "message": "npu-v1 has ended and this server no longer evaluates v1 submissions. "
                   "Use POST /v2/evaluate (see GET /v2/health).",
    },
}


@app.api_route("/evaluate", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def evaluate_v1_retired(request: Request):
    """The v1 route. The request body is never read."""
    return JSONResponse(V1_GONE, status_code=410, headers={"Cache-Control": "no-store"})
