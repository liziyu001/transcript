"""Submission attempts and idempotent event-driven completion.

The job is the user's logical task. Each paid submission has a separate identity.
The first saved successful result wins; later successes remain in its history.
"""

import hashlib
import json
import re
import uuid
from contextlib import contextmanager
from urllib.parse import unquote, urlparse

from .storage import Conflict

WAITING = {"waiting_result", "running", "needs_attention"}


class Completion:
    @contextmanager
    def job_lock(self, job_id):
        """Fence result writes, manual controls and cleanup for one FC invocation."""
        owner = uuid.uuid4().hex

        def claim(job):
            if job.get("lease_until", 0) > self.clock():
                raise Conflict("Worker is still active; retry after its lease expires")
            job.update(lease_until=self.clock() + 300, lease_owner=owner)

        self.change_job(job_id, claim)
        try:
            yield
        finally:

            def release(job):
                if job.get("lease_owner") == owner:
                    job["lease_until"] = 0

            self.change_job(job_id, release)

    def change_job(self, job_id, update):
        for _ in range(8):
            job = self.require(job_id)
            update(job)
            try:
                return self.save(job)
            except Conflict:
                continue
        raise Conflict("任务正在更新，请刷新后重试。")

    def submissions(self, job):
        """Represent pre-event-driven jobs without resubmitting them."""
        if "submissions" not in job:
            job["submissions"] = []
            if job.get("task_id") or job["state"] in WAITING | {"submitting"}:
                job["submissions"].append(
                    {
                        "id": "legacy",
                        "state": "waiting_result",
                        "task_id": job.get("task_id"),
                        "started": job.get("updated", job["created"]),
                    }
                )
        return job["submissions"]

    def new_submission(self, job, request_id):
        sid = uuid.uuid4().hex
        self.submissions(job).append(
            {"id": sid, "request_id": request_id, "state": "queued", "task_id": None}
        )
        job.update(
            current_submission=sid,
            task_id=None,
            state="queued",
            error="",
            remote_done=False,
            lease_until=0,
            stage_failures=0,
        )

    def retry(self, job_id, task_id=None, request_id=None):
        """Manual only. Replaying a request ID never creates another paid attempt."""

        def update(job):
            attempts = self.submissions(job)
            if request_id and any(a.get("request_id") == request_id for a in attempts):
                return
            if job.get("results_deleted"):
                raise ValueError("转录结果已删除，请从资源库创建新的解析任务。")
            if job["state"] not in WAITING | {"failed", "submitting"}:
                raise ValueError("Only failed or waiting jobs can be retried")
            if task_id:
                current = next(
                    (
                        a
                        for a in reversed(attempts)
                        if a["state"] in {"waiting_result", "submitting"} and not a.get("task_id")
                    ),
                    None,
                )
                if current is None:
                    raise ValueError("没有等待结果的提交。")
                current["task_id"] = task_id
                current["state"] = "waiting_result"
                job.update(task_id=task_id, state="waiting_result", error="")
                return
            if not job.get("raw_key") and not request_id:
                raise ValueError("重新提交需要 request_id，以避免重复点击创建多次付费任务。")
            self.reserve_media(
                job["audio_id"],
                job_id,
                job["attempt"] + 1,
                require_audio=not bool(job.get("raw_key")),
                exclusive=not bool(job.get("raw_key")),
            )
            job["attempt"] += 1
            if job.get("raw_key"):
                job.update(state="exporting", error="", lease_until=0, stage_failures=0)
            else:
                self.new_submission(job, request_id)

        with self.job_lock(job_id):
            job = self.change_job(job_id, update)
        if task_id:
            self.replay_events(task_id)
            return self.require(job_id)
        if job["state"] in {"queued", "exporting"}:
            self.flows.start(job)
        return self.require(job_id)

    def query(self, job_id, submission_id=None):
        """One user-requested provider query. Never schedules polling."""
        job = self.require(job_id)
        attempts = self.submissions(job)
        attempt = next(
            (a for a in reversed(attempts) if not submission_id or a["id"] == submission_id),
            None,
        )
        if not attempt or not attempt.get("task_id"):
            raise ValueError("没有已保存的提供方任务 ID，正在等待完成通知。")
        if attempt["state"] not in {"succeeded", "failed"}:
            output = self.provider.check(attempt["task_id"])
            self.accept_result(job_id, attempt["id"], output)
        self.step(job_id)
        return self.require(job_id)

    def accept_result(self, job_id, sid, output, raw=None):
        """Safe across callback/query races, redelivery, and competing successes."""
        with self.job_lock(job_id):
            self._accept_result(job_id, sid, output, raw)

    def _accept_result(self, job_id, sid, output, raw=None):
        job = self.require(job_id)
        attempt = next(a for a in self.submissions(job) if a["id"] == sid)
        if attempt["state"] in {"succeeded", "failed", "abandoned", "superseded"}:
            return
        task_id = output.get("task_id") or attempt.get("task_id")
        if attempt.get("task_id") and task_id != attempt["task_id"]:
            raise ValueError("Provider task identity does not match this attempt")
        status = output.get("task_status")
        parts = output.get("results") or [output.get("result", {})]
        if status == "SUCCEEDED" and any(
            p.get("subtask_status") in {"FAILED", "CANCELED", "CANCELLED"} for p in parts
        ):
            status = "FAILED"
        for part in parts:
            if (
                part.get("file_url")
                and attempt.get("source_url")
                and (
                    self.source_identity(part["file_url"])
                    != self.source_identity(attempt["source_url"])
                )
            ):
                raise ValueError("Provider result belongs to a different source")
        if status == "SUCCEEDED":
            raw = raw if raw is not None else self.provider.fetch(output, job["options"]["model"])
            if (
                raw.get("file_url")
                and attempt.get("source_url")
                and self.source_identity(raw["file_url"])
                != self.source_identity(attempt["source_url"])
            ):
                raise ValueError("Provider transcript belongs to a different source")
            key = f"results/{job_id}/submissions/{sid}/raw.json"
            # Write before the atomic winner decision. Every attempt has its own path.
            self.artifacts.put_json(key, raw)
        elif status not in {"FAILED", "CANCELED", "CANCELLED"}:
            # UNKNOWN is not evidence of rejection (e.g. expired provider retention).
            def checked(current):
                a = next(a for a in self.submissions(current) if a["id"] == sid)
                a.update(last_checked=self.clock(), provider_status=status)

            self.change_job(job_id, checked)
            return

        def finish(current):
            attempts = self.submissions(current)
            a = next(a for a in attempts if a["id"] == sid)
            if a["state"] in {"succeeded", "failed", "abandoned", "superseded"}:
                return
            a.update(
                state="succeeded" if status == "SUCCEEDED" else "failed",
                task_id=task_id,
                finished=self.clock(),
                provider_status=status,
            )
            if status == "SUCCEEDED":
                a["raw_key"] = key
                if not current.get("raw_key") and not current.get("results_deleted"):
                    for other in attempts:
                        if other["id"] != sid and other["state"] == "queued":
                            other.update(state="superseded", finished=self.clock())
                    current.update(
                        winner_submission=sid,
                        raw_key=key,
                        state="exporting",
                        error="",
                        stage_failures=0,
                    )
            if current.get("current_submission", sid) == sid:
                current["task_id"] = task_id
            pending = any(
                a["state"] in {"queued", "submitting", "waiting_result"} for a in attempts
            )
            current["remote_done"] = not pending
            if not current.get("raw_key") and current["state"] != "dismissed":
                current["state"] = "waiting_result" if pending else "failed"
                current["error"] = "" if pending else "提供方任务失败；可手动重新提交。"

        self.change_job(job_id, finish)

    def _all_jobs(self):
        cursor = None
        while True:
            page = self.records.list("job", cursor)
            yield from page["items"]
            cursor = page.get("cursor")
            if not cursor:
                return

    @staticmethod
    def source_identity(url):
        parsed = urlparse(url)
        return parsed.hostname, unquote(parsed.path)

    def receive_event(self, event):
        """Authenticated CloudEvent inbox; acknowledge only after durable processing.

        Unknown task IDs stay in the inbox. If the event raced the submit response,
        the submitter replays the inbox after saving its task ID.
        """
        if (
            event.get("source") != "acs.dashscope"
            or event.get("type") != "dashscope:System:AsyncTaskFinish"
        ):
            return {"status": "ignored"}
        data = event.get("data")
        if (
            not isinstance(data, dict)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,200}", str(data.get("task_id", "")))
            or not event.get("id")
        ):
            raise ValueError("Invalid DashScope completion event")
        eid = hashlib.sha256((event["source"] + ":" + str(event["id"])).encode()).hexdigest()
        receipt = self.records.get("event", eid)
        if receipt is None:
            try:
                receipt = self.records.put(
                    "event", eid, {"event": event, "state": "received", "created": self.clock()}
                )
            except Conflict:
                receipt = self.records.get("event", eid)
        if receipt["state"] == "processed":
            return {"status": "duplicate"}
        # Persisted content is authoritative if the same event ID is replayed.
        data = receipt["event"]["data"]
        output = data.get("output_result") or {}
        if isinstance(output, str):
            output = json.loads(output)
        output = output.get("output", output)
        output = {
            **output,
            "task_id": data["task_id"],
            "task_status": data.get("task_status", output.get("task_status")),
        }
        if not data.get("contain_result") and not (output.get("results") or output.get("result")):
            # One fetch triggered by this notification, including lost-response recovery.
            output = self.provider.check(data["task_id"])
            output = {**output, "task_id": data["task_id"]}
        match = None
        jobs = list(self._all_jobs())
        for job in jobs:
            for a in self.submissions(job):
                if a.get("task_id") == data["task_id"]:
                    match = job, a
                    break
            if match:
                break
        raw = None
        if match is None:
            # Result URLs can identify an attempt even when its submit response was lost.
            urls = [r.get("file_url") for r in output.get("results", [])]
            if output.get("task_status") == "SUCCEEDED" and not any(urls):
                # Qwen3 puts file_url in the downloaded transcript, not the task output.
                if output.get("result", {}).get("transcription_url"):
                    raw = self.provider.fetch(output, "qwen3-asr-flash-filetrans")
                    urls.append(raw.get("file_url"))
            identities = {self.source_identity(u) for u in urls if isinstance(u, str)}
            matches = [
                (job, a)
                for job in jobs
                for a in self.submissions(job)
                if a.get("source_url") and self.source_identity(a["source_url"]) in identities
            ]
            if len(matches) == 1:
                match = matches[0]
        if match is None:
            self._receipt_state(eid, "unmatched")
            return {"status": "unmatched"}
        job, attempt = match
        self.accept_result(job["id"], attempt["id"], output, raw)
        current = self.require(job["id"])
        if current["state"] == "failed" and current.get("raw_key") and not current.get("outputs"):
            self.change_job(job["id"], lambda j: j.update(state="exporting"))
        self.step(job["id"])
        current = self.require(job["id"])
        if current["state"] == "exporting" or (
            current["state"] == "failed" and current.get("raw_key") and not current.get("outputs")
        ):
            # Let EventBridge retry transient export failures; no paid resubmission.
            raise Conflict("结果已保存，导出尚未完成，请重投完成事件。")
        self._receipt_state(eid, "processed", job["id"])
        return {"status": "processed", "job_id": job["id"]}

    def _receipt_state(self, eid, state, job_id=None):
        for _ in range(8):
            current = self.records.get("event", eid)
            if current["state"] == "processed":
                return
            try:
                self.records.put(
                    "event",
                    eid,
                    {**current, "state": state, "job_id": job_id},
                    current["revision"],
                )
                return
            except Conflict:
                continue
        raise Conflict("Completion receipt changed")

    def replay_events(self, task_id):
        cursor = None
        while True:
            page = self.records.list("event", cursor)
            for receipt in page["items"]:
                if (
                    receipt["state"] != "processed"
                    and receipt["event"]["data"]["task_id"] == task_id
                ):
                    self.receive_event(receipt["event"])
            cursor = page.get("cursor")
            if not cursor:
                return
