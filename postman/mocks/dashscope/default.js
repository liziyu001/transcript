// Local-only contract simulation. Shapes come from Alibaba's transcription and
// AsyncTaskFinish documentation; /test/* routes are simulation controls.
const http = require("http");
const tasks = new Map();
let sequence = 0;
let queries = 0;
const resultHost = "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com";
function output(task) {
  return {task_id: task.id, task_status: "SUCCEEDED", results: [{
    file_url: task.url, subtask_status: "SUCCEEDED",
    transcription_url: `${resultHost}/results/${task.id}.json`,
  }]};
}
http.createServer(async (req, res) => {
  const respond = (code, body) => {
    res.writeHead(code, {"content-type": "application/json"});
    res.end(JSON.stringify(body));
  };
  const path = req.url.split("?")[0];
  if (req.method === "POST" && path === "/api/v1/services/audio/asr/transcription") {
    let text = "";
    for await (const chunk of req) text += chunk;
    const body = JSON.parse(text || "{}");
    const url = body.input?.file_urls?.[0] || body.input?.file_url;
    if (!url || req.headers["x-dashscope-async"] !== "enable") return respond(400, {code: "InvalidParameter"});
    const id = `sim-${++sequence}`;
    const task = {id, url};
    tasks.set(id, task);
    // Simulate provider acceptance followed by a lost submission response.
    if (body.parameters?.language_hints?.includes("zh")) return req.socket.destroy();
    return respond(200, {request_id: `request-${id}`, output: {task_id: id, task_status: "PENDING"}});
  }
  if (path === "/test/latest") {
    const task = tasks.get(`sim-${sequence}`);
    return respond(200, {queries, event: {
      specversion: "1.0", source: "acs.dashscope",
      type: "dashscope:System:AsyncTaskFinish", id: `event-${task.id}`,
      data: {task_id: task.id, task_status: "SUCCEEDED", contain_result: true,
        output_result: {output: output(task)}},
    }});
  }
  if (path.startsWith("/api/v1/tasks/")) {
    queries++;
    const task = tasks.get(path.split("/").pop());
    return task ? respond(200, {output: output(task)}) : respond(404, {code: "NotFound"});
  }
  if (path.startsWith("/results/")) {
    const task = tasks.get(path.split("/").pop().replace(".json", ""));
    return respond(200, {file_url: task.url, transcripts: [{sentences: [
      {begin_time: 0, end_time: 1000, text: "Event-driven result"}
    ]}]});
  }
  respond(501, {code: "EndpointNotModeled"});
}).listen(process.env.PORT);
