// Load test (M-36), run by deploy/loadtest/run.py inside the test stack's
// network (k6 container), so Windows/WSL port forwarding is not measured.
//
//   WORKLOAD=agent  each VU is a student: start a goal, poll it to the end
//                   (as the UI does, 1 s), think 1-3 s, repeat. Every run
//                   goes agent -> scripted model -> knowledge_search -> Brain.
//   WORKLOAD=brain  each VU searches the knowledge base (keyword mode) with
//                   the service key, think 0.5-1.5 s.
//
// Env: WORKLOAD, VUS, DURATION, AGENT (http://agent:8000), BRAIN
// (http://brain:8000), SERVICE_KEY.
import http from "k6/http";
import { check, sleep } from "k6";
import { Counter, Trend } from "k6/metrics";

const WORKLOAD = __ENV.WORKLOAD || "agent";
const AGENT = __ENV.AGENT || "http://agent:8000";
const BRAIN = __ENV.BRAIN || "http://brain:8000";

export const options = {
  scenarios: {
    main: {
      executor: "constant-vus",
      vus: Number(__ENV.VUS || 10),
      duration: __ENV.DURATION || "60s",
      gracefulStop: "60s", // let in-flight runs finish and be measured
    },
  },
  summaryTrendStats: ["avg", "med", "p(90)", "p(95)", "p(99)", "max"],
  // Always-true thresholds: k6 only reports per-endpoint figures in the
  // summary for sub-metrics that have one.
  thresholds: {
    "http_req_duration{name:POST /runs}": ["max>=0"],
    "http_req_duration{name:GET /runs/{id}}": ["max>=0"],
    "http_req_duration{name:POST /search}": ["max>=0"],
    "http_req_failed{name:POST /runs}": ["rate>=0"],
    "http_req_failed{name:GET /runs/{id}}": ["rate>=0"],
    "http_req_failed{name:POST /search}": ["rate>=0"],
  },
};

const runSeconds = new Trend("run_seconds", true);         // created -> terminal, ms
const runsCompleted = new Counter("runs_completed");
const runsFailed = new Counter("runs_failed");
const runsRejected = new Counter("runs_rejected");         // 429/503 at admission
const runsTimedOut = new Counter("runs_not_finished");     // still going after 120 s

const GOALS = [
  "What is the hostel curfew and what happens if a student returns late?",
  "How many classes can a student miss before attendance becomes a problem?",
  "What is the policy on using phones during exams?",
  "Who should a student contact about a scholarship question?",
  "What are the library opening hours during exam week?",
];
const QUERIES = ["hostel curfew", "attendance policy", "exam rules", "scholarship", "library hours",
                 "fee payment", "leave application", "mess timings"];

let identity = null;

function agentJourney() {
  if (identity === null) {
    const r = http.get(`${AGENT}/api/v1/identity`, { tags: { name: "GET /identity" } });
    identity = r.json("token");
  }
  const headers = { "Content-Type": "application/json", "X-Identity": identity };
  const goal = GOALS[(__VU + __ITER) % GOALS.length];
  const started = Date.now();
  const res = http.post(`${AGENT}/api/v1/runs`, JSON.stringify({ goal }),
                        { headers, tags: { name: "POST /runs" } });
  if (res.status === 429 || res.status === 503) {
    runsRejected.add(1);
    sleep(2);
    return;
  }
  check(res, { "run accepted": (r) => r.status === 202 });
  if (res.status !== 202) return;
  const id = res.json("run_id");
  for (let i = 0; i < 120; i++) {
    sleep(1);
    const s = http.get(`${AGENT}/api/v1/runs/${id}`, { headers, tags: { name: "GET /runs/{id}" } });
    const status = s.status === 200 ? s.json("status") : null;
    if (status === "completed" || status === "failed" || status === "cancelled") {
      runSeconds.add(Date.now() - started);
      (status === "completed" ? runsCompleted : runsFailed).add(1);
      sleep(1 + Math.random() * 2);
      return;
    }
  }
  runsTimedOut.add(1);
}

function brainJourney() {
  const q = QUERIES[(__VU * 7 + __ITER) % QUERIES.length];
  const r = http.post(`${BRAIN}/api/v1/search`, JSON.stringify({ query: q, mode: "keyword", top_k: 5 }),
                      { headers: { "Content-Type": "application/json", "X-API-Key": __ENV.SERVICE_KEY },
                        tags: { name: "POST /search" } });
  check(r, { "search ok": (x) => x.status === 200 });
  sleep(0.5 + Math.random());
}

export default function () {
  if (WORKLOAD === "brain") brainJourney();
  else agentJourney();
}
