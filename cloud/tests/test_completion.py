"""Completion events follow the documented DashScope CloudEvent/result shapes."""

import copy

import pytest
import test_pipeline
from test_pipeline import RAW, SHA, new_job

from transcript_cloud.models import AudioRegistration, NewJob
from transcript_cloud.provider import SubmissionRejected
from transcript_cloud.storage import Conflict


@pytest.fixture
def service():
    return test_pipeline.service.__wrapped__()


def event(job, index=0, status="SUCCEEDED", event_id=None, task_id=None):
    attempt = job["submissions"][index]
    tid = task_id or attempt.get("task_id") or f"lost-{index}"
    output = {
        "task_id": tid,
        "task_status": status,
        "results": [
            {
                "file_url": attempt["source_url"],
                "subtask_status": status,
                "transcription_url": "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/test.json",
            }
        ],
    }
    return {
        "specversion": "1.0",
        "id": event_id or f"event-{tid}",
        "source": "acs.dashscope",
        "type": "dashscope:System:AsyncTaskFinish",
        "data": {
            "task_id": tid,
            "task_status": status,
            "contain_result": True,
            "output_result": {"output": output},
            "api_key_id": "test",
        },
    }


def submit(service):
    service.artifacts.url.side_effect = lambda key, **kw: (
        "https://test.oss-cn-beijing.aliyuncs.com/" + key + "?signature=test"
    )
    job = new_job(service)
    service.step(job["id"])
    return service.require(job["id"])


def test_waiting_never_polls_or_times_out(service):
    job = submit(service)
    service.clock = lambda: 1000000
    for _ in range(4):
        assert service.step(job["id"])["done"]
    assert service.require(job["id"])["state"] == "waiting_result"
    service.provider.check.assert_not_called()
    service.provider.submit.assert_called_once()


def test_lost_submission_response_recovers_by_source_path(service):
    service.provider.submit.side_effect = TimeoutError("secret")
    job = submit(service)
    assert job["task_id"] is None
    result = service.receive_event(event(job))
    saved = service.require(job["id"])
    assert result["status"] == "processed"
    assert saved["state"] == "completed"
    assert saved["task_id"] == "lost-0"
    assert saved["winner_submission"] == job["submissions"][0]["id"]
    service.provider.check.assert_not_called()


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_two_successes_have_one_winner_and_preserved_late_result(service, order):
    service.provider.submit.side_effect = ["first-task", "second-task"]
    job = submit(service)
    service.retry(job["id"], request_id="manual-retry-1")
    service.step(job["id"])
    job = service.require(job["id"])
    service.receive_event(event(job, order[0]))
    first = service.require(job["id"])
    writes = service.artifacts.put.call_count
    service.receive_event(event(job, order[1]))
    final = service.require(job["id"])
    assert final["raw_key"] == first["raw_key"]
    assert final["outputs"] == first["outputs"]
    assert final["winner_submission"] == job["submissions"][order[0]]["id"]
    assert all(a["state"] == "succeeded" and a["raw_key"] for a in final["submissions"])
    assert final["remote_done"]
    assert service.artifacts.put.call_count == writes
    assert service.provider.submit.call_count == 2
    # The original manual command remains idempotent even after completion.
    service.retry(job["id"], request_id="manual-retry-1")
    assert len(service.require(job["id"])["submissions"]) == 2


def test_duplicate_events_do_not_download_or_export_again(service):
    job = submit(service)
    notification = event(job)
    service.receive_event(notification)
    writes = service.artifacts.put.call_count
    assert service.receive_event(notification)["status"] == "duplicate"
    service.receive_event(event(job, event_id="different-event-same-task"))
    service.provider.fetch.assert_called_once()
    assert service.artifacts.put.call_count == writes


def test_event_can_finish_before_submit_response_is_saved(service):
    def provider_submit(*_):
        job = list(service._all_jobs())[0]
        with pytest.raises(Conflict):
            service.receive_event(event(job, task_id="early-task"))
        return "early-task"

    service.provider.submit.side_effect = provider_submit
    job = submit(service)
    assert job["state"] == "completed"
    assert job["task_id"] == "early-task"
    assert job["submissions"][0]["state"] == "succeeded"


def test_failed_old_attempt_does_not_fail_pending_retry(service):
    service.provider.submit.side_effect = ["first-task", "second-task"]
    job = submit(service)
    service.retry(job["id"], request_id="manual-retry-1")
    service.step(job["id"])
    job = service.require(job["id"])
    service.receive_event(event(job, 0, status="FAILED"))
    assert service.require(job["id"])["state"] == "waiting_result"
    service.receive_event(event(job, 1))
    service.receive_event(event(job, 0, status="FAILED", event_id="late-failure"))
    assert service.require(job["id"])["state"] == "completed"


def test_retry_failure_can_still_be_resolved_by_original_success(service):
    service.provider.submit.side_effect = ["first-task", SubmissionRejected("rejected")]
    job = submit(service)
    service.retry(job["id"], request_id="manual-retry-1")
    service.step(job["id"])
    assert service.require(job["id"])["state"] == "waiting_result"
    service.receive_event(event(job))
    assert service.require(job["id"])["state"] == "completed"


def test_definite_rejection_is_failed_and_never_retried(service):
    service.provider.submit.side_effect = SubmissionRejected("rejected")
    job = submit(service)
    assert job["state"] == "failed"
    service.step(job["id"])
    service.provider.submit.assert_called_once()


def test_only_same_audio_is_blocked(service):
    job = submit(service)
    with pytest.raises(Conflict):
        service.create(NewJob(audio_id=SHA, request_id="another-job"))
    other = "b" * 64
    service.register(
        AudioRegistration(
            sha256=other,
            key=f"audio/{other}/source.m4a",
            title="other",
            size=10,
        )
    )
    second = service.create(NewJob(audio_id=other, request_id="another-job"))
    service.step(second["id"])
    assert service.require(second["id"])["state"] == "waiting_result"
    assert service.require(job["id"])["state"] == "waiting_result"


def test_manual_query_only_queries_selected_attempt(service):
    job = submit(service)
    service.provider.check.return_value = {"task_status": "RUNNING"}
    service.query(job["id"])
    service.provider.check.assert_called_once_with("task-1")
    service.step(job["id"])
    assert service.provider.check.call_count == 1
    service.provider.check.return_value = {"task_status": "SUCCEEDED"}
    assert service.query(job["id"])["state"] == "completed"


def test_qwen3_lost_response_correlates_downloaded_file_url(service):
    service.provider.submit.side_effect = TimeoutError()
    job = submit(service)
    notification = event(job)
    output = notification["data"]["output_result"]["output"]
    result = output.pop("results")[0]
    output["result"] = {"transcription_url": result["transcription_url"]}
    service.provider.fetch.return_value = {**RAW, "file_url": result["file_url"]}
    service.receive_event(notification)
    assert service.require(job["id"])["state"] == "completed"
    service.provider.fetch.assert_called_once()


def test_unmatched_event_is_saved_and_replayed_when_id_attached(service):
    service.provider.submit.side_effect = TimeoutError()
    job = submit(service)
    notification = event(job, status="FAILED")
    notification["data"]["output_result"]["output"].pop("results")
    assert service.receive_event(notification)["status"] == "unmatched"
    service.retry(job["id"], task_id="lost-0")
    assert service.require(job["id"])["state"] == "failed"
    assert service.records.list("event")["items"][0]["state"] == "processed"


def test_unrelated_source_url_cannot_complete_job(service):
    service.provider.submit.side_effect = TimeoutError()
    job = submit(service)
    notification = event(job)
    notification["data"]["output_result"]["output"]["results"][0]["file_url"] = (
        "https://another-bucket.oss-cn-beijing.aliyuncs.com/" + job["submissions"][0]["source_key"]
    )
    assert service.receive_event(notification)["status"] == "unmatched"
    assert service.require(job["id"])["state"] == "waiting_result"


def test_export_failure_is_recoverable_on_event_redelivery(service):
    job = submit(service)
    notification = event(job)
    service.artifacts.put.side_effect = OSError()
    with pytest.raises(Conflict):
        service.receive_event(notification)
    assert service.records.list("event")["items"][0]["state"] != "processed"
    service.artifacts.put.side_effect = None
    service.receive_event(notification)
    assert service.require(job["id"])["state"] == "completed"
    service.provider.submit.assert_called_once()
    service.provider.fetch.assert_called_once()


def test_completed_job_keeps_pending_attempt_guard_until_dismissed(service):
    from transcript_cloud.cleanup import stopped

    service.provider.submit.side_effect = ["first-task", "second-task"]
    job = submit(service)
    service.retry(job["id"], request_id="manual-retry-1")
    service.step(job["id"])
    job = service.require(job["id"])
    service.receive_event(event(job, 0))
    saved = service.require(job["id"])
    assert not stopped(saved, service.clock)
    service.dismiss(job["id"])
    saved = service.require(job["id"])
    assert saved["state"] == "completed" and stopped(saved, service.clock)
    before = copy.deepcopy(saved["outputs"])
    service.receive_event(event(job, 1))
    assert service.require(job["id"])["outputs"] == before
    service.provider.fetch.assert_called_once()


def test_callback_auth_batch_and_inbox_api(service):
    from fastapi.testclient import TestClient

    from transcript_cloud.api import create_app

    job = submit(service)
    client = TestClient(create_app(service, service.settings))
    notification = event(job)
    path = "/api/events/dashscope"
    assert client.post(path, json=notification).status_code == 401
    assert not service.records.list("event")["items"]
    headers = {"x-eventbridge-signature-token": service.settings.panel_token}
    response = client.post(path, json=[notification, notification], headers=headers)
    assert response.status_code == 200
    assert [r["status"] for r in response.json()] == ["processed", "duplicate"]
    assert client.get("/api/events").status_code == 401
    auth = {"Authorization": "Bearer " + service.settings.panel_token}
    inbox = client.get("/api/events", headers=auth).json()
    assert inbox["items"][0]["state"] == "processed"
    assert "event" not in inbox["items"][0]  # No signed source/result URLs in summaries.
    eid = inbox["items"][0]["id"]
    assert client.post(f"/api/events/{eid}/replay", headers=auth).json()["status"] == "duplicate"


def test_manual_retry_api_requires_identity_and_is_replayable(service):
    from fastapi.testclient import TestClient

    from transcript_cloud.api import create_app

    job = submit(service)
    client = TestClient(create_app(service, service.settings))
    auth = {"Authorization": "Bearer " + service.settings.panel_token}
    path = f"/api/jobs/{job['id']}/retry"
    assert client.post(path, json={}, headers=auth).status_code == 400
    body = {"request_id": "repeat-click"}
    assert client.post(path, json=body, headers=auth).status_code == 200
    assert client.post(path, json=body, headers=auth).status_code == 200
    assert len(service.require(job["id"])["submissions"]) == 2


def test_result_write_fences_manual_retry_and_cleanup(service):
    from transcript_cloud.cleanup import stopped

    job = submit(service)
    original = service.artifacts.put_json.side_effect

    def writing(*_):
        saved = service.require(job["id"])
        assert not stopped(saved, service.clock)
        with pytest.raises(Conflict):
            service.retry(job["id"], request_id="concurrent-retry")
        with pytest.raises(Conflict):
            service.dismiss(job["id"])

    service.artifacts.put_json.side_effect = writing
    service.receive_event(event(job))
    service.artifacts.put_json.side_effect = original
    assert service.require(job["id"])["state"] == "completed"


def test_unknown_status_does_not_fail_or_resubmit(service):
    job = submit(service)
    service.provider.check.return_value = {"task_status": "UNKNOWN"}
    service.query(job["id"])
    assert service.require(job["id"])["state"] == "waiting_result"
    service.provider.submit.assert_called_once()


def test_failed_subtask_is_terminal_without_downloading_result(service):
    job = submit(service)
    notification = event(job)
    notification["data"]["output_result"]["output"]["results"][0]["subtask_status"] = "FAILED"
    service.receive_event(notification)
    assert service.require(job["id"])["state"] == "failed"
    service.provider.fetch.assert_not_called()


def test_attach_id_after_interrupted_submission(service):
    job = submit(service)
    saved = service.require(job["id"])
    saved.update(state="submitting", task_id=None, lease_until=0)
    saved["submissions"][0].update(state="submitting", task_id=None)
    service.save(saved)
    recovered = service.retry(job["id"], task_id="recovered-task")
    assert recovered["state"] == "waiting_result"
    assert recovered["submissions"][0]["task_id"] == "recovered-task"
    service.provider.submit.assert_called_once()
