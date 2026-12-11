# Telemetry check (M-34), 2026-12-11T16:49:40Z

Run by `deploy/scripts/check_telemetry.py` on the test stack (`teststack.sh up --observability`):
scripted model, keyword search, no provider key.

Run 5, trace `5d36f9ce87dca308c2b6c1c9c60ba0e2`:

```
POST /api/v1/runs  [campusagent, 114.9 ms]
  POST /api/v1/runs http receive  [campusagent, 0.0 ms]
  connect  [campusagent, 0.7 ms]
  SELECT campusagent  [campusagent, 0.8 ms]
  SELECT campusagent  [campusagent, 1.5 ms]
  SELECT campusagent  [campusagent, 1.7 ms]
  SELECT campusagent  [campusagent, 1.5 ms]
  INSERT campusagent  [campusagent, 2.6 ms]
  connect  [campusagent, 1.0 ms]
  SELECT campusagent  [campusagent, 2.8 ms]
  POST /api/v1/runs http send  [campusagent, 0.1 ms]
  POST /api/v1/runs http send  [campusagent, 0.0 ms]
  POST /api/v1/runs http send  [campusagent, 0.0 ms]
  connect  [campusagent, 0.7 ms]
  SELECT campusagent  [campusagent, 1.8 ms]
  UPDATE campusagent  [campusagent, 1.5 ms]
  agent.run  [campusagent, 1446.5 ms]
    connect  [campusagent, 0.9 ms]
    SELECT campusagent  [campusagent, 2.4 ms]
    UPDATE campusagent  [campusagent, 7.0 ms]
    connect  [campusagent, 0.8 ms]
    SELECT campusagent  [campusagent, 8.1 ms]
    UPDATE campusagent  [campusagent, 2.5 ms]
    connect  [campusagent, 1.3 ms]
    SELECT campusagent  [campusagent, 4.0 ms]
    SELECT campusagent  [campusagent, 2.7 ms]
    llm.complete  [campusagent, 408.0 ms]
    UPDATE campusagent  [campusagent, 1.2 ms]
    INSERT campusagent  [campusagent, 2.1 ms]
    agent.tool knowledge_search  [campusagent, 36.0 ms]
      POST /api/v1/search  [campusbrain, 31.9 ms]
        POST /api/v1/search http receive  [campusbrain, 0.1 ms]
        connect  [campusbrain, 0.9 ms]
        SELECT campusbrain  [campusbrain, 1.7 ms]
        SELECT campusbrain  [campusbrain, 0.9 ms]
        brain.search  [campusbrain, 8.7 ms]
          brain.retrieve.keyword  [campusbrain, 8.6 ms]
            SELECT campusbrain  [campusbrain, 4.2 ms]
            SELECT campusbrain  [campusbrain, 3.0 ms]
        INSERT campusbrain  [campusbrain, 0.8 ms]
        POST /api/v1/search http send  [campusbrain, 0.1 ms]
        POST /api/v1/search http send  [campusbrain, 0.0 ms]
        POST /api/v1/search http send  [campusbrain, 0.0 ms]
    connect  [campusagent, 0.7 ms]
    UPDATE campusagent  [campusagent, 1.8 ms]
    INSERT campusagent  [campusagent, 3.5 ms]
    connect  [campusagent, 0.7 ms]
    SELECT campusagent  [campusagent, 1.0 ms]
    llm.complete  [campusagent, 320.7 ms]
    UPDATE campusagent  [campusagent, 1.5 ms]
    INSERT campusagent  [campusagent, 1.8 ms]
    connect  [campusagent, 1.6 ms]
    SELECT campusagent  [campusagent, 3.5 ms]
    llm.complete  [campusagent, 478.2 ms]
    UPDATE campusagent  [campusagent, 1.9 ms]
    INSERT campusagent  [campusagent, 1.7 ms]
    connect  [campusagent, 1.5 ms]
    UPDATE campusagent  [campusagent, 2.9 ms]
    connect  [campusagent, 1.0 ms]
    SELECT campusagent  [campusagent, 1.8 ms]
    SELECT campusagent  [campusagent, 2.5 ms]
    SELECT campusagent  [campusagent, 1.9 ms]
```

| check | result | detail |
|---|---|---|
| one trace spans both services | ok | ['campusagent', 'campusbrain'] |
| span agent.run | ok |  |
| span llm.complete | ok |  |
| span agent.tool knowledge_search | ok |  |
| span brain.search | ok |  |
| span brain.retrieve.keyword | ok |  |
| Brain server span for the search | ok |  |
| SQL spans | ok |  |
| no query text on spans | ok |  |
| Prometheus scrapes campusagent | ok |  |
| Prometheus scrapes campusbrain | ok |  |
| Brain HTTP series carry a tenant | ok | ['2'] |
| agent run counter | ok |  |
| model call counter | ok |  |
| search counter with tenant | ok |  |
| Grafana dashboard provisioned | ok | 14 panels |
| every panel query is valid PromQL | ok |  |
| panels with data | ok | 12 of 14; no data yet: ['5xx responses per second', 'Chat refusal rate, by tenant'] |
