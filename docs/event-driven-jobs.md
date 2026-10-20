# Event-driven transcription

The logical job contains a history of submission attempts. Each manual retry is
a separate, potentially billable provider task. No timeout, refresh, workflow
restart or notification retry automatically submits another transcription.

## Lifecycle and controls

- Persist the attempt and its unique OSS source path before sending the request.
- A successful response or an ambiguous transport failure enters `waiting_result`.
  A definitive provider rejection enters `failed` unless another attempt is pending.
- EventBridge completion saves the raw result and generates exports. Waiting ends
  the CloudFlow execution; it does not schedule provider polling.
- The panel shows rough elapsed time whenever task data is rendered. A pending
  attempt with a saved task ID has a **Query status** control, which performs one
  provider request. The panel's existing refresh of our own job records remains.
- **Resubmit** requires an explicit user action and warns about duplicate charges.
  Its request ID makes replay of that action idempotent. It preserves older attempts.
- Only the same audio is blocked by a pending logical job. Other audio proceeds.
- **Dismiss** abandons pending attempts locally. It does not cancel provider work.
  Later events for abandoned attempts cannot restore results.

The first successfully persisted raw result wins. Both initial and retry attempts
can succeed in either order: exports continue to use the winner, while the other
raw result is stored separately and shown as an additional success in history.
Repeated events do not create another export or overwrite the winner. Conditional
writes and leases serialize callbacks, manual controls and cleanup. Pending
attempts prevent cleanup even when the logical job already has a winning result;
dismiss those attempts explicitly before cleaning their files.

## Lost response correlation and remaining limits

Each attempt receives a separate OSS object path under
`audio/<hash>/submissions/<attempt-id>.<extension>`. The original source is copied
within OSS; these objects are included in audio cleanup. Matching ignores signed
query parameters but requires the same host and decoded path.

A notification first matches by provider task ID. If the response was lost,
the returned source URL can identify the attempt. The default model includes
`file_url` in task results; Qwen3 can include it in the downloaded transcript.
When a completion event omits its result, the handler performs one
notification-triggered task query. This is retrieval, not a polling loop.

This removes the blocking “uncertain” UI state, not uncertainty in the network.
If neither a saved ID nor a returned source URL is available (especially a failed
task whose submission response was lost), automatic correlation is impossible.
The event remains in a durable inbox as `unmatched`; the job remains waiting.
The user can attach a provider ID, manually retry, or dismiss it. Legacy attempts
without a unique source URL require their saved or manually recovered task ID.
No event and no manual action means the task can remain waiting indefinitely.

Authenticated maintenance routes:

- `GET /api/events`: receipt summaries without signed result/source URLs.
- `POST /api/events/<receipt-id>/replay`: retry a stored event after repair.
- `POST /api/jobs/<job-id>/query`: optional `submission_id` selects an attempt.
- `POST /api/jobs/<job-id>/retry`: `request_id` creates a new attempt, or `task_id`
  attaches a recovered ID and replays matching inbox events.

## Deployment and delivery

The app stack includes an EventBridge rule on the default bus for
`acs.dashscope` / `dashscope:System:AsyncTaskFinish`, an HTTPS callback target,
and an MNS dead-letter queue. Enable EventBridge and its required service
authorization and verify DashScope events reach the default bus in the deployed
region. The supplied provider endpoint and model target Beijing.

The callback `/api/events/dashscope` accepts individual events or batches and
checks `x-eventbridge-signature-token` against the configured panel token over
HTTPS. API and worker functions both need the DashScope key: the API retrieves
event results and serves explicit status queries. The local panel never receives it.

The inbox is saved before processing. Temporary failures return an error so
EventBridge can redeliver. The target uses exponential delivery retry and a
seven-day dead-letter queue. Inspect and replay dead letters promptly: provider
result URLs have limited retention (documented as 24 hours), so durable notification
delivery alone cannot guarantee retrieval after a prolonged outage. The queue
belongs to the app stack; drain it and finish jobs before taking that stack down.
Inbox records currently need operational retention management at larger scale.

## Validation

Offline tests cover response loss, duplicate events, early callbacks, both success
orders, manual queries, rejection, failed subtasks, same-audio blocking, cleanup
and concurrent controls. A local Postman simulation also exercises the real HTTP
client and callback with both normal and dropped submission responses.

Run the optional HTTP check:

```powershell
postman simulation run postman/simulations/transcription.sim.yaml --port 4900 --output ndjson --no-history
# In another terminal:
$env:TC_TEST_SIM_URL='http://127.0.0.1:4900/dashscope'
.\cloud\.venv\Scripts\python.exe -m pytest cloud/tests/test_event_http.py -q
```

The mock is based on provider documentation; it is not a recorded live event.
Deployment, account permissions, actual model URL echo and end-to-end EventBridge
delivery must still be verified in the target account.

Provider references: [asynchronous tasks](https://help.aliyun.com/zh/model-studio/async-task-api),
[Qwen ASR](https://help.aliyun.com/zh/model-studio/qwen-asr-api-reference),
[EventBridge target parameters](https://help.aliyun.com/zh/eventbridge/user-guide/event-target-parameters).
