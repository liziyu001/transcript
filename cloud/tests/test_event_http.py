"""Opt-in real HTTP provider simulation; no Alibaba credentials or paid calls.

Run Postman transcription.sim.yaml on 4900, then set
TC_TEST_SIM_URL=http://127.0.0.1:4900/dashscope and run this module.
"""

import os

import httpx
import pytest
import test_pipeline
from fastapi.testclient import TestClient

from transcript_cloud.api import create_app
from transcript_cloud.models import NewJob, ParseOptions
from transcript_cloud.provider import DashScope

SIM = os.getenv("TC_TEST_SIM_URL")
pytestmark = pytest.mark.skipif(not SIM, reason="Requires the local Postman simulation")


class ResultTransport(httpx.HTTPTransport):
    def handle_request(self, request):
        # Only the test redirects the documented result hostname to the local mock.
        if request.url.host == "dashscope-result-bj.oss-cn-beijing.aliyuncs.com":
            request.url = httpx.URL(SIM + request.url.path)
        return super().handle_request(request)


@pytest.mark.parametrize("language", ["en", "zh"])
def test_event_http_recovers_known_and_lost_submission_response(language):
    service = test_pipeline.service.__wrapped__()
    stored = {}
    service.artifacts.put_json.side_effect = lambda key, value: stored.update({key: value})
    service.artifacts.get_json.side_effect = stored.__getitem__
    service.artifacts.url.side_effect = lambda key, **kw: (
        "https://test.oss-cn-beijing.aliyuncs.com/" + key
    )
    with httpx.Client(transport=ResultTransport(), timeout=5) as provider_client:
        service.provider = DashScope("local-test-key", provider_client, base_url=SIM + "/api/v1")
        job = service.create(
            NewJob(
                audio_id=test_pipeline.SHA,
                request_id="http-event-test",
                options=ParseOptions(language=language),
            )
        )
        service.step(job["id"])
        pending = service.require(job["id"])
        assert pending["state"] == "waiting_result"
        assert bool(pending["task_id"]) == (language == "en")
        probe = httpx.get(SIM + "/test/latest").json()
        before = probe["queries"]
        client = TestClient(create_app(service, service.settings))
        headers = {"x-eventbridge-signature-token": service.settings.panel_token}
        response = client.post("/api/events/dashscope", json=probe["event"], headers=headers)
        assert response.status_code == 200, response.text
        assert service.require(job["id"])["state"] == "completed"
        raw = stored[service.require(job["id"])["raw_key"]]
        assert raw["transcripts"][0]["sentences"][0]["text"] == "Event-driven result"
        assert httpx.get(SIM + "/test/latest").json()["queries"] == before
        duplicate = client.post("/api/events/dashscope", json=probe["event"], headers=headers)
        assert duplicate.json()[0]["status"] == "duplicate"
