# Failure-injection experiments (M-35), 2026-12-11

Run by `deploy/scripts/chaos.py` on the test stack (`teststack.sh up --observability`): scripted model (400 ms per call unless an experiment changes it), keyword search, one agent process with 8 run slots, model timeout 15 s, 2 attempts per call, circuit opens after 5 consecutive failures for 30 s.

| experiment | verdict | time |
|---|---|---|
| Database outage | held | 148 s |
| Vector store outage | held | 14 s |
| Model errors (30% 503) | held | 24 s |
| Model hang (timeout) | held | 87 s |
| Worker crash (SIGKILL) | held | 137 s |
| Stream drop and resume (SSE) | held | 18 s |
| Duplicate requests | held | 7 s |

## Database outage: held

**Hypothesis.** Postgres stopped for 20 s while runs are in flight: the APIs answer quickly with an error (no hang), liveness stays up, readiness reports the database; after it returns, new runs work without restarting anything, and the in-flight runs end (completed, or failed with a message) rather than staying `running`.

**Observed.**

```json
{
 "during outage (HTTP status)": {
  "POST /runs": 500,
  "agent /health": 200,
  "agent /health/deps (HTTP, body status)": [
   200,
   "degraded"
  ],
  "brain /ready": 503
 },
 "error response time (s)": 8.07,
 "seconds from restart to runs accepted": 1.3,
 "in-flight runs": {
  "45": [
   "completed",
   ""
  ],
  "46": [
   "completed",
   ""
  ],
  "47": [
   "completed",
   ""
  ]
 },
 "new run after recovery": "completed"
}
```

## Vector store outage: held

**Hypothesis.** Qdrant stopped: Brain's readiness reports it, liveness stays up, and agent runs still complete because keyword search does not touch Qdrant (graceful degradation). Readiness recovers when it returns.

**Observed.**

```json
{
 "brain /ready": [
  503,
  {
   "postgres": "ok",
   "qdrant": "error: ResponseHandlingException",
   "storage": "ok"
  }
 ],
 "brain /health": 200,
 "agent run during outage": "completed",
 "seconds until ready again": 2.2
}
```

## Model errors (30% 503): held

**Hypothesis.** The model returns 503 on 30% of requests: transient errors are retried, most runs complete, and any that fail end with a clear provider error, never a hang.

**Observed.**

```json
{
 "runs": {
  "completed": 9,
  "failed": 1
 },
 "transient model errors seen (Prometheus)": 16,
 "failure messages": [
  "Reached the step limit (4 steps)."
 ]
}
```

## Model hang (timeout): held

**Hypothesis.** The model hangs past the 15 s timeout: each call gives up at the timeout and is retried once, the run fails with a timeout message in about two timeouts, the circuit opens after 5 consecutive failures so later runs fail fast instead of waiting, and once the model is back (and the 30 s reset passes) runs complete again.

**Observed.**

```json
{
 "3 concurrent runs against a hung model": [
  [
   "failed",
   "Gave up after 3 consecutive failures: LLM temporarily unavailable: ollama is fai"
  ],
  [
   "failed",
   "Gave up after 3 consecutive failures: LLM temporarily unavailable: ollama is fai"
  ],
  [
   "failed",
   "Gave up after 3 consecutive failures: LLM temporarily unavailable: ollama is fai"
  ]
 ],
 "seconds until all 3 ended": 47.0,
 "next run (circuit open?)": [
  "failed",
  "Gave up after 3 consecutive failures: LLM temporarily unavailable: ollama is failing repeatedly; not"
 ],
 "seconds for that run to end": 1.2,
 "run after recovery": "completed"
}
```

## Worker crash (SIGKILL): held

**Hypothesis.** The agent process is SIGKILLed mid-run (no graceful shutdown): after it restarts, the interrupted trial runs are resumed from their trace and complete within the lease expiry (120 s) plus a reaper interval (30 s in the test stack); none stays `running`.

**Observed.**

```json
{
 "status when killed": {
  "70": "running",
  "71": "running",
  "72": "running"
 },
 "after restart": {
  "70": [
   "completed",
   ""
  ],
  "71": [
   "completed",
   ""
  ],
  "72": [
   "completed",
   ""
  ]
 },
 "seconds from restart until all ended": 122.5,
 "elapsed": 122.6
}
```

## Stream drop and resume (SSE): held

**Hypothesis.** A client watching a run drops its connection (twice mid-stream, and once before reading anything), then reconnects with Last-Event-ID: it gets every step exactly once and the final result, and no stream slot is left held.

**Observed.**

```json
{
 "step ids received across 3 connections": [
  0,
  1,
  2,
  3
 ],
 "steps in the run": 4,
 "duplicates": 0,
 "got the final event": true,
 "open streams afterwards (gauge)": 0.0
}
```

## Duplicate requests: held

**Hypothesis.** Duplicate requests: a double-submitted goal (same identity, same body, 20 ms apart, as from a double click or a client retry) starts ONE run when the client sends the same Idempotency-Key; five concurrent cancels of one run all succeed and the run is cancelled once.

**Observed.**

```json
{
 "with the same Idempotency-Key": {
  "HTTP": [
   202,
   202
  ],
  "runs created": [
   76
  ]
 },
 "without a key": {
  "HTTP": [
   202,
   202
  ],
  "runs created": 2
 },
 "5 concurrent cancels (HTTP)": [
  200,
  200,
  200,
  200,
  200
 ],
 "final status": "cancelled",
 "cancel steps recorded": 0
}
```
