"""Personal control panel API, hosted on FC (Lambda) or run locally for development."""

import hmac

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .models import AudioRegistration, Dismissal, NewJob, QueryTask, Recovery, Settings
from .service import Service
from .storage import Artifacts, Conflict, Flows, Records


def make_service(settings, context=None, worker=False):
    from .provider import DashScope

    return Service(
        Records(settings, context),
        Artifacts(settings, context),
        Flows(settings, context),
        DashScope(settings.dashscope_key, base_url=settings.dashscope_base_url)
        if settings.dashscope_key
        else None,
        settings,
    )


def create_app(service=None, settings=None):
    settings = settings or Settings.from_env()
    service = service or make_service(settings)
    app = FastAPI(title="Transcript Cloud", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def headers(request, call_next):
        if request.headers.get("origin"):
            return JSONResponse({"detail": "Use the local Compose panel."}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.exception_handler(Conflict)
    async def conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    async def authenticated(request: Request):
        expected = "Bearer " + settings.panel_token
        if not hmac.compare_digest(request.headers.get("authorization", ""), expected):
            raise HTTPException(401, "Enter your personal access token")

    auth = [Depends(authenticated)]
    from .catalog import install_routes

    install_routes(app, service, auth)

    @app.get("/api/config", dependencies=auth)
    def config():
        return {
            "region": settings.region,
            "bucket": settings.bucket,
        }

    @app.get("/api/audio", dependencies=auth)
    def audio(cursor: str | None = None):
        return service.records.list("audio", cursor)

    @app.post("/api/audio", dependencies=auth)
    def register(body: AudioRegistration):
        return service.register(body)

    @app.get("/api/jobs", dependencies=auth)
    def jobs(cursor: str | None = None):
        return service.records.list("job", cursor)

    @app.post("/api/jobs", dependencies=auth)
    def create(body: NewJob):
        return service.create(body)

    @app.post("/api/jobs/{job_id}/retry", dependencies=auth)
    def retry(job_id: str, body: Recovery):
        return service.retry(job_id, body.task_id, body.request_id)

    @app.post("/api/jobs/{job_id}/query", dependencies=auth)
    def query(job_id: str, body: QueryTask):
        return service.query(job_id, body.submission_id)

    @app.post("/api/events/dashscope")
    async def completion(request: Request):
        # EventBridge HTTPS target's documented Token header, over TLS.
        if not hmac.compare_digest(
            request.headers.get("x-eventbridge-signature-token", ""), settings.panel_token
        ):
            raise HTTPException(401, "Invalid event token")
        body = await request.json()
        events = body if isinstance(body, list) else [body]
        if not 1 <= len(events) <= 100 or not all(isinstance(e, dict) for e in events):
            raise HTTPException(400, "Invalid event batch")
        # Run synchronous cloud I/O off the ASGI loop.
        from starlette.concurrency import run_in_threadpool

        return await run_in_threadpool(lambda: [service.receive_event(e) for e in events])

    @app.get("/api/events", dependencies=auth)
    def event_inbox(cursor: str | None = None):
        page = service.records.list("event", cursor)
        return {
            "cursor": page["cursor"],
            "items": [
                {
                    "id": e["id"],
                    "state": e["state"],
                    "created": e["created"],
                    "job_id": e.get("job_id"),
                    "task_id": e["event"]["data"]["task_id"],
                }
                for e in page["items"]
            ],
        }

    @app.post("/api/events/{event_id}/replay", dependencies=auth)
    def replay_event(event_id: str):
        receipt = service.records.get("event", event_id)
        if not receipt:
            raise HTTPException(404, "Event not found")
        return service.receive_event(receipt["event"])

    @app.post("/api/jobs/{job_id}/resume", dependencies=auth)
    def resume(job_id: str):
        return service.resume(job_id)

    @app.post("/api/jobs/{job_id}/export", dependencies=auth)
    def export(job_id: str):
        return service.reexport(job_id)

    @app.post("/api/jobs/{job_id}/dismiss", dependencies=auth)
    def dismiss(job_id: str, body: Dismissal):
        return service.dismiss(job_id)

    @app.get("/api/jobs/{job_id}/files/{fmt}", dependencies=auth)
    def download(job_id: str, fmt: str):
        job = service.require(job_id)
        key = job.get("raw_key") if fmt == "raw" else job["outputs"].get(fmt)
        if not key:
            raise HTTPException(404, "Output is not available")
        return {"url": service.artifacts.url(key, expires=900, download=True)}

    @app.get("/")
    def index():
        return {"service": "transcript-api", "panel": "Run docker compose up locally."}

    return app
