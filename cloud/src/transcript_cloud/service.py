"""Durable state transitions. Nothing here requires a running local process."""

import hashlib
import json
import time
import uuid

from .completion import WAITING, Completion
from .exporter import render
from .provider import SubmissionRejected, normalize
from .storage import Conflict

TERMINAL = {"completed", "failed", "needs_attention", "dismissed"}
LEASE_SECONDS = 300  # Longer than the deployed worker's 180-second invocation timeout.


class Service(Completion):
    def __init__(self, records, artifacts, flows, provider, settings, clock=time.time):
        self.records, self.artifacts, self.flows = records, artifacts, flows
        self.provider, self.settings, self.clock = provider, settings, clock

    def register(self, audio):
        existing = self.records.get("audio", audio.sha256)
        if existing and existing.get("state") == "deleting":
            raise Conflict("OSS 文件清理尚未完成，请先重试清理。")
        self.artifacts.verify(audio)
        if existing:
            if existing.get("state") == "deleted":
                return self.records.put(
                    "audio",
                    audio.sha256,
                    {
                        **existing,
                        **audio.model_dump(),
                        "state": "ready",
                        "deleted_at": None,
                    },
                    existing["revision"],
                )
            return existing
        try:
            return self.records.put(
                "audio",
                audio.sha256,
                {**audio.model_dump(), "created": self.clock(), "state": "ready"},
            )
        except Conflict:
            current = self.records.get("audio", audio.sha256)
            if not current or current.get("state") != "ready":
                raise
            return current

    def reserve_media(self, audio_id, job_id, attempt, require_audio=True, exclusive=False):
        """Durable intent fences deletion before a new job/attempt becomes visible.

        A crashed request can replay its job identity. Cleanup refuses incomplete intents
        rather than guessing whether a provider request may still be in flight.
        """
        for _ in range(5):
            audio = self.records.get("audio", audio_id)
            if not audio or audio.get("state") == "deleting":
                raise Conflict("OSS 文件正在清理，请完成清理后再创建任务。")
            if require_audio and audio.get("state") == "deleted":
                raise ValueError("OSS 音频已删除，请先重新下载并上传。")
            active_id = audio.get("active_job")
            if exclusive and active_id and active_id != job_id:
                active = self.records.get("job", active_id)
                if active is None or active["state"] not in {"completed", "failed", "dismissed"}:
                    raise Conflict("该音频已有等待中的任务；请打开该任务查看或手动重新提交。")
            if exclusive:
                # The audio-row CAS serializes concurrent submissions across resources.
                # Scan also protects legacy jobs created before active_job existed.
                if any(
                    j["audio_id"] == audio_id
                    and j["id"] != job_id
                    and j["state"] not in {"completed", "failed", "dismissed"}
                    for j in self._all_jobs()
                ):
                    raise Conflict("该音频已有等待中的任务；请先处理该任务。")
                audio["active_job"] = job_id
            guards = dict(audio.get("job_guards", {}))
            guards[job_id] = max(guards.get(job_id, 0), attempt)
            try:
                return self.records.put(
                    "audio", audio_id, {**audio, "job_guards": guards}, audio["revision"]
                )
            except Conflict:
                continue
        raise Conflict("音频记录已更改，请重试。")

    def create(self, request):
        audio = self.records.get("audio", request.audio_id)
        if not audio:
            raise ValueError("Audio is not registered")
        # Keep the pre-Studio request identity for default output settings so old CLI
        # checkpoints remain idempotent across deployment of the new API.
        from .models import OutputOptions

        payload = request.model_dump()
        if request.output == OutputOptions():
            payload.pop("output")
        identity = json.dumps(payload, sort_keys=True)
        job_id = hashlib.sha256(identity.encode()).hexdigest()[:32]
        job = self.records.get("job", job_id)
        if not job:
            self.reserve_media(request.audio_id, job_id, 1, exclusive=True)
            try:
                job = self.records.put(
                    "job",
                    job_id,
                    {
                        "audio_id": request.audio_id,
                        "title": audio["title"],
                        "options": request.options.model_dump(),
                        "output": request.output.model_dump(),
                        "state": "queued",
                        "attempt": 1,
                        "created": self.clock(),
                        "updated": self.clock(),
                        "lease_until": 0,
                        "deadline": self.clock() + self.settings.job_timeout,
                        "task_id": None,
                        "outputs": {},
                        "error": "",
                    },
                )
            except Conflict:
                job = self.records.get("job", job_id)
        # Start may fail after the record was persisted. Repeating this request resumes dispatch.
        if job["state"] not in TERMINAL and job["state"] not in WAITING:
            self.flows.start(job)
        return job

    def resume(self, job_id):
        with self.job_lock(job_id):
            job = self._resume(job_id)
        if job["state"] not in WAITING:
            self.flows.start(job)
        return self.require(job_id)

    def _resume(self, job_id):
        job = self.require(job_id)
        if job["state"] in WAITING:
            return self.change_job(job_id, lambda j: j.update(state="waiting_result"))
        if job["state"] in TERMINAL:
            raise ValueError("Use retry for a stopped job")
        self.reserve_media(
            job["audio_id"], job_id, job["attempt"] + 1, require_audio=not bool(job.get("raw_key"))
        )
        # Explicit recovery for a workflow that failed outside the worker.
        job["attempt"] += 1
        job = self.save(job)
        return job

    def reexport(self, job_id, output=None):
        with self.job_lock(job_id):
            job = self._reexport(job_id, output)
        self.flows.start(job)
        return self.require(job_id)

    def _reexport(self, job_id, output=None):
        job = self.require(job_id)
        if job["state"] != "completed" or not job.get("raw_key"):
            raise ValueError("Only completed jobs with saved raw results can be re-exported")
        self.reserve_media(job["audio_id"], job_id, job["attempt"] + 1, require_audio=False)
        if output is not None:
            job["output"] = output
        job.update(
            state="exporting",
            attempt=job["attempt"] + 1,
            deadline=self.clock() + self.settings.job_timeout,
        )
        job = self.save(job)
        return job

    def dismiss(self, job_id):
        """User has checked the provider and explicitly releases an unresolved task's slot."""
        with self.job_lock(job_id):
            self._dismiss(job_id)
        return self.require(job_id)

    def _dismiss(self, job_id):
        job = self.require(job_id)
        if job["state"] not in {"completed", "failed"} | WAITING:
            raise ValueError("Only failed or waiting jobs can be dismissed")
        for a in self.submissions(job):
            if a["state"] in {"queued", "submitting", "waiting_result"}:
                a.update(state="abandoned", finished=self.clock())
        job.update(
            state="completed" if job["state"] == "completed" else "dismissed",
            remote_done=True,
            error="Dismissed after manual provider check; no remote cancellation was sent",
        )
        return self.save(job)

    def require(self, job_id):
        job = self.records.get("job", job_id)
        if not job:
            raise ValueError("Job not found")
        return job

    def save(self, job):
        job["updated"] = self.clock()
        return self.records.put("job", job["id"], job, job["revision"])

    def step(self, job_id):
        job = self.require(job_id)
        if job["state"] in WAITING:
            if job["state"] != "waiting_result":

                def migrate(current):
                    self.submissions(current)
                    current.update(state="waiting_result", error="")

                self.change_job(job_id, migrate)
            return {"job_id": job_id, "done": True}
        if job["state"] in TERMINAL:
            return {"job_id": job_id, "done": True}
        if job.get("lease_until", 0) > self.clock():
            return {"job_id": job_id, "done": False}
        if job["state"] == "submitting":
            # Do not issue a second POST after an interrupted submission.
            for a in self.submissions(job):
                if a["state"] == "submitting":
                    a["state"] = "waiting_result"
            job.update(state="waiting_result", lease_until=0, error="")
            self.save(job)
            return {"job_id": job_id, "done": True}
        job.update(lease_until=self.clock() + LEASE_SECONDS, lease_owner=uuid.uuid4().hex)
        try:
            job = self.save(job)
        except Conflict:
            return {"job_id": job_id, "done": False}
        try:
            audio = self.records.get("audio", job["audio_id"])
            if job["state"] == "queued":
                if not job.get("current_submission"):
                    self.new_submission(job, "initial")
                    # new_submission resets the lease; retain this invocation's claim.
                    job["lease_until"] = self.clock() + LEASE_SECONDS
                attempt = next(
                    a for a in job["submissions"] if a["id"] == job["current_submission"]
                )
                suffix = audio["key"].rsplit(".", 1)[-1]
                attempt["source_key"] = (
                    f"audio/{job['audio_id']}/submissions/{attempt['id']}.{suffix}"
                )
                # Persist the exact cleanup path before copying any media.
                job = self.save(job)
                attempt = next(
                    a for a in job["submissions"] if a["id"] == job["current_submission"]
                )
                self.artifacts.copy_audio(audio["key"], attempt["source_key"])
                url = self.artifacts.url(attempt["source_key"], expires=86400)
                attempt.update(source_url=url, state="submitting", started=self.clock())
                job.update(state="submitting", submitted_at=self.clock())
                job = self.save(job)
                sid = attempt["id"]
                try:
                    task_id = self.provider.submit(url, job["options"])
                except Exception as exc:
                    rejected = isinstance(exc, SubmissionRejected)

                    def submission_error(current):
                        a = next(a for a in current["submissions"] if a["id"] == sid)
                        if a["state"] not in {"succeeded", "failed"}:
                            a["state"] = "failed" if rejected else "waiting_result"
                            if rejected:
                                a["finished"] = self.clock()
                            if not current.get("raw_key"):
                                pending = any(
                                    s["state"] in {"submitting", "waiting_result"}
                                    for s in current["submissions"]
                                )
                                current.update(
                                    state="waiting_result" if pending else "failed",
                                    remote_done=not pending,
                                    error=""
                                    if pending
                                    else "提供方拒绝提交；请检查配置后手动重试。",
                                )
                        current["lease_until"] = 0

                    self.change_job(job_id, submission_error)
                    return {"job_id": job_id, "done": True}

                def submitted(current):
                    a = next(a for a in current["submissions"] if a["id"] == sid)
                    a["task_id"] = task_id
                    if a["state"] == "submitting":
                        a["state"] = "waiting_result"
                    if current.get("current_submission") == sid:
                        current["task_id"] = task_id
                    if current["state"] == "submitting":
                        current["state"] = "waiting_result"
                    current["lease_until"] = 0

                self.change_job(job_id, submitted)
                self.replay_events(task_id)
                return {"job_id": job_id, "done": True}
            if job["state"] == "exporting":
                raw = self.artifacts.get_json(job["raw_key"])
                document = normalize(
                    raw, audio["title"], audio["source_url"], job["options"]["language"]
                )
                document["parser"] = job["options"]
                outputs = {}
                prefix = f"results/{job_id}/exports/{job['attempt']}"
                output = job.get("output", {})
                for fmt, content in render(document, output.get("timestamps", False)).items():
                    if fmt not in output.get("formats", ["txt", "srt", "vtt", "json"]):
                        continue
                    key = f"{prefix}/transcript.{fmt}"
                    self.artifacts.put(
                        key,
                        content,
                        "application/json" if fmt == "json" else "text/plain; charset=utf-8",
                    )
                    outputs[fmt] = key
                job.update(outputs=outputs, state="completed", error="", finished_at=self.clock())
        except Conflict:
            # Never overwrite another invocation's state after a conditional-write failure.
            raise
        except Exception as exc:
            stage = job["state"]
            failures = job.get("stage_failures", 0) + 1
            # Only local export work is retried automatically. Never repeat a paid POST.
            state = (
                "waiting_result"
                if stage == "submitting"
                else stage
                if stage in {"running", "exporting"} and failures < 3
                else "failed"
            )
            job.update(
                state=state,
                stage_failures=failures,
                error=(
                    "等待提供方完成通知。"
                    if stage == "submitting"
                    else f"{stage} failed ({type(exc).__name__}); "
                    + (
                        "retrying automatically"
                        if state != "failed"
                        else "retry saved work to resume"
                    )
                ),
            )
            if state == "failed" and stage == "queued":
                for a in job.get("submissions", []):
                    if a["state"] == "queued":
                        a.update(state="failed", finished=self.clock())
                pending = any(
                    a["state"] in {"submitting", "waiting_result"}
                    for a in job.get("submissions", [])
                )
                job["remote_done"] = not pending
                if pending:
                    job.update(state="waiting_result", error="")
            # Do not log arbitrary SDK exception messages (may contain credentials/signed URLs).
            import logging
            import traceback

            logging.getLogger(__name__).error(
                "Job %s stage=%s error_type=%s task_saved=%s frames=%s",
                job_id,
                stage,
                type(exc).__name__,
                bool(job.get("task_id")),
                [
                    (frame.filename, frame.lineno, frame.name)
                    for frame in traceback.extract_tb(exc.__traceback__)
                ],
            )
        else:
            if job["state"] != "failed":
                job.update(stage_failures=0, error="")
        job["lease_until"] = 0
        self.save(job)
        return {"job_id": job_id, "done": job["state"] in TERMINAL}
