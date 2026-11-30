"""The public API (model audits of sent requests), its jobs, workers and pages. Offline: the engine is replaced and workers are driven by hand
(`_work`); the tables live in the test DB (SQLite by default, Postgres when TEST_DATABASE_URL is set)."""
import pytest
from fastapi.testclient import TestClient

from app.web.server import app
from modules.models import audits
from validation import jobs



def _item(i, candidates=(("router-a", "gpt-5.4-mini"), ("router-b", "gpt-5.4-nano"))):
    return {"id": "req-%d" % i,
            "request": {"model": "gpt-5.4", "messages": [{"role": "system", "content": "Billing agent."},
                                                         {"role": "user", "content": "refund order %d" % i}],
                        "max_tokens": 256},
            "response": {"id": "c%d" % i, "model": "gpt-5.4", "choices": [{"message": {"content": "Refunded."}}],
                         "usage": {"prompt_tokens": 40, "completion_tokens": 5}},
            "candidates": [{"label": l, "model": m} for l, m in candidates]}


def _fake_engine(items, spec, run=None):
    """One engine result per item: router-a within, router-b outside; every item costs $1."""
    out = []
    for it in items:
        cands = []                                     # the original's fresh runs cost $0.01 each, at 300 ms
        for c in it.candidates:
            ok = c.label == "router-a"
            cands.append({"label": c.label, "model": c.model, "kept": 5 if ok else 1, "of": 5,
                          "verdict": "within" if ok else "outside", "reason": "r", "latency_ms": 100 if ok else 50,
                          "cost_usd": 0.002 if ok else 0.001,
                          "runs": [{"output": "o", "model": c.model, "latency_ms": 100, "cost_usd": 0.002, "kept": ok,
                                    "usage": {"input": 40, "output": 6, "cache_read": 0, "cache_write": 0, "reasoning": 2}, "stop_reason": "length",
                                    "votes": "3/3", "reason": "r", "judges": [], "error": None, "degraded": False}]})
        out.append({"id": it.id, "model": it.model, "spend_usd": 1.0, "candidates": cands,
                    "reference": {"agree": 5, "of": 5, "runs": [
                        {"output": it.recorded, "recorded": True, "agrees": True, "reason": "", "latency_ms": None,
                         "cost_usd": 0.01},
                        {"output": "x", "recorded": False, "agrees": True, "reason": "", "latency_ms": 300,
                         "cost_usd": 0.01, "model": it.model,
                         "usage": {"input": 40, "output": 5, "cache_read": 0, "cache_write": 0, "reasoning": 0}}]}})
    return out


@pytest.fixture(autouse=True)
def _empty_queue():
    """Each test starts with no jobs. On a slow database (Postgres over a WAN) a whole run takes minutes, so an
    earlier test's unfinished group goes stale and would be claimable in a later test."""
    with jobs._engine().begin() as c:
        for t in (jobs._callbacks, jobs._cells, jobs._items, jobs._jobs, audits.audits):
            c.execute(t.delete())


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(jobs, "validate_many", _fake_engine)
    return TestClient(app)                                                # no `with`: no in-process workers


def _work(worker="w1"):
    """Act as a worker until nothing is left to claim."""
    while (got := jobs.claim(worker)):
        jobs.run_group(*got)


def _audit(payload):
    """The old batch shape ({items: [...]}) as an audit of sent requests."""
    out = dict(payload)
    if "items" in out:
        out["requests"] = out.pop("items")
    return out


def _post(client, payload):
    r = client.post("/api/audit/models", json=_audit(payload))
    assert r.status_code == 202, r.text
    return r.json()["audits"][0]["id"]


def test_bad_batches_are_refused_whole(client):
    assert client.post("/api/audit/models", json=_audit({"items": []})).status_code == 422
    assert client.post("/api/audit/models", json=_audit({"items": [_item(i) for i in range(1001)]})).status_code == 422
    no_cands = dict(_item(1), candidates=[])
    assert client.post("/api/audit/models", json=_audit({"items": [no_cands]})).status_code == 422
    dup = _item(1, candidates=(("a", "m1"), ("a", "m2")))
    no_user = dict(_item(2), request={"model": "gpt-5.4", "messages": [{"role": "system", "content": "s"}]})
    reserved = _item(3, candidates=(("original", "m1"),))
    r = client.post("/api/audit/models", json=_audit({"items": [dup, no_user, reserved]}))
    assert r.status_code == 422
    assert r.json()["detail"] == ["req-1: candidate labels must be unique", "req-2: request.messages needs a user message",
                                  "req-3: candidate label 'original' is reserved for the original model"]


def test_job_runs_and_reports(client):
    job_id = _post(client, {"items": [_item(1), _item(2)], "judge_model": "claude-sonnet-5-5"})
    assert client.get("/api/audit/models/" + job_id).json()["status"] == "queued"
    _work()
    j = client.get("/api/audit/models/" + job_id).json()
    assert (j["status"], j["items_done"], j["items_total"], j["judge_model"]) == ("done", 2, 2, "claude-sonnet-5-5")
    assert j["spend_usd"] == 2.0 and "results" not in j and "items" not in j and j["routing"] == []
    by = {s["label"]: s for s in j["summary"]}
    assert (by["router-a"]["within"], by["router-b"]["outside"]) == (2, 2)
    assert by["router-a"]["avg_latency_ms"] == 100 and by["original"]["avg_latency_ms"] == 300
    assert (by["router-a"]["avg_fit_rate"], by["router-b"]["avg_fit_rate"], by["original"]["avg_consistency"]) == (1.0, 0.2, 1.0)
    res = client.get(j["results_url"]).json()
    assert res["total"] == 2 and [r["id"] for r in res["results"]] == ["req-1", "req-2"]
    assert job_id in [x["id"] for x in client.get("/api/audit/models").json()]
    # cost is compared at list price from the tokens (40 in, 6 out on gpt-5.4-mini vs 40 in, 5 out on gpt-5.4), not
    # by what the runs were billed ($0.002 vs $0.01)
    assert by["router-a"]["within_rate"] == 1.0 and by["router-a"]["cost_vs_original_pct"] == -67
    assert by["router-a"]["comparison"]["cost"]["compared"] == 2 and by["router-a"]["comparison"]["latency"]["pct"] == -67
    assert client.get("/api/audit/models/%s/results?show=split" % job_id).json()["total"] == 2


def test_one_request_and_the_downloads(client):
    job_id = _post(client, {"items": [_item(1), _item(2)]})
    _work()
    assert client.get("/", follow_redirects=False).headers["location"] == "/app/"   # the web UI
    one = client.get("/api/audit/models/%s/results/req-2" % job_id).json()
    assert "refund order 2" in one["request"]["messages"][1]["content"]       # what was sent comes with the result
    assert client.get("/api/audit/models/%s/results/req-2" % job_id).json()["id"] == "req-2"
    assert client.get("/api/audit/models/%s/results/nope" % job_id).status_code == 404
    csv_rows = client.get("/api/audit/models/%s/results.csv" % job_id).text.strip().splitlines()
    assert len(csv_rows) == 1 + 2 * 2
    assert csv_rows[1].startswith("req-1,gpt-5.4,5/5,300,0.01,router-a,gpt-5.4-mini,gpt-5.4-mini,within,5/5,1.0,100,0.002")
    head, first = (r.split(",") for r in csv_rows[:2])                        # tokens per call: the original's, then its own
    cols = dict(zip(head, first))
    assert (cols["original_avg_output_tokens"], cols["avg_output_tokens"], cols["avg_reasoning_tokens"],
            cols["avg_output_chars"]) == ("5.0", "6.0", "2.0", "1.0")
    summ = {s["label"]: s for s in client.get("/api/audit/models/" + job_id).json()["summary"]}
    assert summ["original"]["avg_reasoning_tokens"] == 0 and summ["router-a"]["output_tokens_vs_original_pct"] == 20
    assert summ["router-a"]["cut_off"] == 2 and "2 of 10 answers cut off at the output cap" in summ["router-a"]["flags"][0]
    assert any("reasoning is 33% of its output, 0% on the baseline" in f for f in summ["router-a"]["flags"])
    assert client.get("/api/audit/models/%s/results.json" % job_id).json()["id"] == job_id
    assert client.get("/api/audit/models/aud_missing/results.csv").status_code == 404


def test_budget_stops_between_chunks(client):
    items = [_item(i, candidates=(("router-a", "gpt-5.4-mini"),)) for i in range(12)]
    job_id = _post(client, {"items": items, "max_budget_usd": 3})
    _work()
    j = client.get("/api/audit/models/" + job_id).json()
    assert j["status"] == "stopped" and j["items_done"] == 5 and "budget of $3.00" in j["stop_reason"]


def _age(token):
    """Let a group's heartbeat go stale, as if its worker died."""
    import datetime
    from sqlalchemy import update
    with jobs._engine().begin() as c:
        c.execute(update(jobs._items).where(jobs._items.c.claim == token).values(
            claimed_at=jobs._now() - datetime.timedelta(seconds=jobs.STALE_S + 1)))


def test_free_workers_share_one_big_job(client):
    job_id = _post(client, {"items": [_item(i) for i in range(12)]})
    a, b, c = jobs.claim("a"), jobs.claim("b"), jobs.claim("c")
    assert a[0] == b[0] == c[0] == job_id                                     # the same job, three workers
    assert [s for s, _ in a[2]] == [0, 1, 2, 3, 4] and [s for s, _ in b[2]] == [5, 6, 7, 8, 9]
    assert [s for s, _ in c[2]] == [10, 11] and jobs.claim("d") is None      # nothing left unheld
    assert jobs.get(job_id)["workers"] == 3 and jobs.get(job_id)["status"] == "running"
    for got in (a, b, c):
        jobs.run_group(*got)
    assert jobs.claim("a") is None and jobs.get(job_id)["status"] == "done"


def test_dead_workers_group_is_taken_over_and_it_cannot_write_late(client):
    job_id = _post(client, {"items": [_item(i) for i in range(7)]})
    dead = jobs.claim("a")                                                    # a takes requests 0-4 ... and dies
    other = jobs.claim("b")
    assert [s for s, _ in other[2]] == [5, 6]                                 # b only gets what a doesn't hold
    jobs.run_group(*other)
    assert jobs.claim("c") is None                                            # a's group is not stale yet
    _age(dead[1])
    again = jobs.claim("c")
    assert [s for s, _ in again[2]] == [0, 1, 2, 3, 4]                        # a's group, now c's
    jobs.run_group(*again)
    assert jobs.run_group(*dead) == 0                                         # a comes back: writes nothing
    assert jobs.claim("a") is None
    j = client.get("/api/audit/models/" + job_id).json()
    res = client.get("/api/audit/models/%s/results" % job_id).json()
    assert (j["status"], j["items_done"], res["total"]) == ("done", 7, 7)
    assert [r["id"] for r in res["results"]] == ["req-%d" % i for i in range(7)]
    assert sum(s["requests"] for s in j["summary"] if s["label"] == "original") == 7      # no request counted twice


def test_released_group_is_claimable_at_once(client):
    job_id = _post(client, {"items": [_item(1), _item(2)]})
    got = jobs.claim("a")
    assert jobs.claim("b") is None
    jobs.release(got[1])                                                      # a shuts down cleanly
    assert jobs.claim("b")[0] == job_id


def test_engine_crash_fails_the_job_and_frees_the_group(client, monkeypatch):
    job_id = _post(client, {"items": [_item(1)]})
    monkeypatch.setattr(jobs, "validate_many", lambda *a, **k: 1 / 0)
    _work()
    j = jobs.get(job_id)
    assert j["status"] == "failed" and "division by zero" in j["error"] and j["workers"] == 0


def test_unknown_job_is_404(client):
    assert client.get("/api/audit/models/nope").status_code == 404
    assert client.get("/api/audit/models/nope/results").status_code == 404


def test_parallel_workers_run_each_request_exactly_once(client, monkeypatch):
    import threading
    from collections import Counter
    job_ids = [_post(client, {"items": [_item(i), _item(i + 100)]}) for i in range(10)]
    calls, lock = Counter(), threading.Lock()

    def counted(items, spec, run=None):
        with lock:
            calls.update((it.id, it.request["input_messages"][-1]["content"]) for it in items)
        return _fake_engine(items, spec)
    monkeypatch.setattr(jobs, "validate_many", counted)
    workers = [threading.Thread(target=_work, args=("w%d" % n,)) for n in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(timeout=60)
    assert all(jobs.get(j)["status"] == "done" for j in job_ids)
    assert sum(calls.values()) == 20 and set(calls.values()) == {1}      # 20 requests, none run twice


def test_parallel_workers_split_one_big_job(client, monkeypatch):
    import threading
    from collections import Counter
    from sqlalchemy import select
    job_id = _post(client, {"items": [_item(i, candidates=(("router-a", "gpt-5.4-mini"),)) for i in range(40)],
                            "max_budget_usd": 100})                          # $1 per request in the fake engine
    calls, lock = Counter(), threading.Lock()

    def counted(items, spec, run=None):
        with lock:
            calls.update(it.id for it in items)
        return _fake_engine(items, spec)
    monkeypatch.setattr(jobs, "validate_many", counted)
    workers = [threading.Thread(target=_work, args=("w%d" % n,)) for n in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(timeout=60)
    assert jobs.get(job_id)["status"] == "done" and sum(calls.values()) == 40 and set(calls.values()) == {1}
    with jobs._engine().connect() as c:
        who = set(c.execute(select(jobs._items.c.worker).where(jobs._items.c.job_id == job_id)).scalars())
    assert len(who) > 1                                                       # one job, several workers


def test_callback_is_posted_once_when_the_job_ends(client, monkeypatch):
    from sqlalchemy import select
    sent = []
    monkeypatch.setattr(jobs, "_deliver", lambda url, body: sent.append((url, body)))
    assert client.post("/api/audit/models", json=_audit({"items": [_item(1)], "callback_url": "ftp://x"})).status_code == 422
    job_id = _post(client, {"items": [_item(1)], "callback_url": "https://hooks.example/ta"})
    _work()                                                                 # the last poll sees it done and posts
    jobs.claim("w2")                                                        # later polls never post it again
    mine = [b for u, b in sent if b["id"] == job_id]
    assert len(mine) == 1 and sent[0][0] == "https://hooks.example/ta"
    assert mine[0]["status"] == "done" and mine[0]["results_url"] == "/api/audit/models/%s/results" % job_id
    assert {s["label"] for s in mine[0]["summary"]} == {"original", "router-a", "router-b"}

    monkeypatch.setattr(jobs, "RETRY_S", (0, 0))
    monkeypatch.setattr(jobs, "_deliver", lambda url, body: (_ for _ in ()).throw(OSError("connection refused")))
    job_id = _post(client, {"items": [_item(2)], "callback_url": "https://hooks.example/ta"})
    _work()
    with jobs._engine().connect() as c:                                     # receiver down: the error is kept
        assert "refused" in c.execute(select(jobs._callbacks.c.error).where(jobs._callbacks.c.job_id == job_id)).scalar()


def test_unreachable_gateway_leaves_the_requests_queued(client, monkeypatch):
    from app.services.llm_client import Unreachable
    job_id = _post(client, {"items": [_item(1)]})
    monkeypatch.setattr(jobs, "validate_many", lambda *a, **k: (_ for _ in ()).throw(Unreachable("Connection error.")))
    got = jobs.claim("w1")
    assert got[0] == job_id
    with pytest.raises(Unreachable):
        jobs.run_group(*got)
    j = jobs.get(job_id)
    assert (j["status"], j["items_done"], j["workers"]) == ("running", 0, 0)                     # waiting, not failed
    assert j["error"].startswith("Waiting: the model endpoint has been unreachable since")
    assert client.get("/api/audit/models/" + job_id).json()["error"].startswith("Waiting:")
    monkeypatch.setattr(jobs, "validate_many", _fake_engine)                                    # the gateway is back
    _work()
    j = jobs.get(job_id)
    assert (j["status"], j["error"]) == ("done", None)


def test_results_are_paged_filtered_and_searchable(client, monkeypatch):
    def half(items, spec, run=None):                      # router-b is within on req-0..5, outside on req-6..11
        out = _fake_engine(items, spec)
        for r in out:
            if int(r["id"].split("-")[1]) < 6:
                r["candidates"][1]["verdict"] = "within"
        return out
    monkeypatch.setattr(jobs, "validate_many", half)
    job_id = _post(client, {"items": [_item(i) for i in range(12)]})
    _work()
    get = lambda q: client.get("/api/audit/models/%s/results?%s" % (job_id, q)).json()
    p3 = get("page=3&per_page=5")
    assert (p3["total"], [r["id"] for r in p3["results"]]) == (12, ["req-10", "req-11"])
    outside = get("label=router-b&verdict=outside")
    assert [r["id"] for r in outside["results"]] == ["req-%d" % i for i in range(6, 12)]   # per request, not per job
    assert get("label=router-a&verdict=outside")["total"] == 0 and get("verdict=within")["total"] == 12
    assert get("show=problems")["total"] == get("show=split")["total"] == 6
    assert get("q=REQ-1")["total"] == 3                                     # req-1, req-10, req-11; any case
    assert client.get("/api/audit/models/%s/results?verdict=bad" % job_id).status_code == 422
    assert (get("q=req-1&show=problems")["total"], get("q=req-1&show=all")["total"]) == (2, 3)    # counts per filter
    assert len(client.get("/api/audit/models?per_page=1").json()) == 1


def test_status_polling_says_unchanged_and_shows_router_choices(client, monkeypatch):
    def routed(items, spec, run=None):                    # router-a answers with nano or mini, request by request
        out = _fake_engine(items, spec)
        for n, r in enumerate(out):
            for x in r["candidates"][0]["runs"]:
                x["model"] = "gpt-5.4-nano" if n % 2 else "gpt-5.4-mini"
        return out
    monkeypatch.setattr(jobs, "validate_many", routed)
    job_id = _post(client, {"items": [_item(i) for i in range(4)]})
    first = client.get("/api/audit/models/" + job_id)
    tag = first.headers["etag"]
    assert client.get("/api/audit/models/" + job_id, headers={"If-None-Match": tag}).status_code == 304
    _work()
    done = client.get("/api/audit/models/" + job_id, headers={"If-None-Match": tag})
    assert done.status_code == 200 and done.json()["status"] == "done"
    routing = {(x["label"], x["served_model"]): x["requests"] for x in done.json()["routing"]}
    assert routing == {("router-a", "gpt-5.4-mini"): 2, ("router-a", "gpt-5.4-nano"): 2}   # router-b used one model


def test_a_worker_thread_survives_an_unexpected_error(monkeypatch):
    import threading
    from validation import worker
    stop, calls = threading.Event(), []

    def claim(w):
        calls.append(w)
        if len(calls) == 1:
            raise RuntimeError("server closed the connection unexpectedly")
        stop.set()
    monkeypatch.setattr(jobs, "claim", claim)
    monkeypatch.setattr(worker.schedule, "tick", lambda: [])     # offline: no scheduled job, no task
    monkeypatch.setattr(worker.tasks, "claim", lambda w: None)
    monkeypatch.setattr(worker, "ERROR_WAIT_S", 0)
    worker.loop("w1", stop)                                      # returns only because it carried on and claimed again
    assert len(calls) == 2


def test_the_migrations_build_exactly_the_tables_in_the_code():
    """A table or column changed in the code without a migration fails here (alembic revision --autogenerate)."""
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from app.services import db
    with db.ready().connect() as c:
        assert compare_metadata(MigrationContext.configure(c), db.load_tables()) == []


def test_a_database_from_before_migrations_is_refused(tmp_path):
    import pytest
    from sqlalchemy import create_engine, text
    from app.services import db
    eng = create_engine("sqlite:///%s" % (tmp_path / "old.db"))
    with eng.begin() as c:
        c.execute(text("CREATE TABLE callsites (site TEXT PRIMARY KEY)"))
    with pytest.raises(RuntimeError, match="before migrations"):
        db.migrate(eng)
    db.migrate(create_engine("sqlite:///%s" % (tmp_path / "new.db")))           # an empty one is migrated


def test_a_failed_job_resumes_where_it_stopped(client, monkeypatch):
    job_id = _post(client, {"items": [_item(i) for i in range(7)], "callback_url": "https://hooks.example/ta",
                            "max_budget_usd": 1.5})
    sent = []
    monkeypatch.setattr(jobs, "_deliver", lambda url, body: sent.append(body["status"]))
    _work()                                                      # $1 per item: stops after the first group of 5
    assert jobs.get(job_id)["status"] == "stopped" and sent == ["stopped"]
    assert client.post("/api/audit/models/%s/resume" % job_id).status_code == 409   # budget already spent
    assert client.post("/api/audit/models/%s/resume" % job_id, json={"max_budget_usd": 50}).json()["status"] == "queued"
    _work()
    j = jobs.get(job_id)
    assert (j["status"], j["items_done"], j["stop_reason"], j["max_budget_usd"]) == ("done", 7, None, 50)
    assert sent == ["stopped", "done"]                           # told again when it ends
    assert client.post("/api/audit/models/%s/resume" % job_id).status_code == 409   # only failed / stopped


def test_a_dropped_connection_while_recording_does_not_lose_the_group(client, monkeypatch):
    from sqlalchemy import exc
    job_id = _post(client, {"items": [_item(1)]})
    real, calls = jobs._record, []

    def flaky(*a):
        calls.append(1)
        if len(calls) == 1:
            raise exc.OperationalError("UPDATE validation_items", {}, Exception("server closed the connection"))
        return real(*a)
    monkeypatch.setattr(jobs, "_record", flaky)
    monkeypatch.setattr(jobs, "RETRY_S", (0, 0))
    _work()
    assert jobs.get(job_id)["status"] == "done" and len(calls) == 2


def _bigquery(monkeypatch, rows):
    from connectors.bigquery import source
    from core.ledger import bq
    asked = []
    monkeypatch.setattr(bq, "configured", lambda: True)
    monkeypatch.setattr(source, "lookup", lambda ids: asked.append(sorted(ids)) or
                        {i: rows[i] for i in ids if i in rows})
    return asked


def test_items_can_name_logged_calls_by_request_id(client, monkeypatch):
    tools = [{"type": "function", "function": {"name": "refund", "parameters": {"type": "object"}}}]
    asked = _bigquery(monkeypatch, {
        "chatcmpl-1": ({"model": "gpt-5.4-2026-03-05", "max_tokens": 300, "tools": tools, "tool_choice": "required",
                        "messages": [{"role": "system", "content": "Billing agent."},
                                     {"role": "user", "content": "refund order 1"}]},
                       {"id": "chatcmpl-1", "model": "gpt-5.4-2026-03-05",
                        "choices": [{"message": {"content": "Refunded."}}], "usage": {"prompt_tokens": 40}}),
        "chatcmpl-failed": ({"model": "gpt-5.4", "messages": [{"role": "user", "content": "x"}]}, None)})
    cands = [{"label": "router-a", "model": "gpt-5.4-mini"}]
    r = client.post("/api/audit/models", json={"requests": [
        {"request_id": "chatcmpl-1", "candidates": cands}, {"request_id": "chatcmpl-nope", "candidates": cands},
        {"request_id": "chatcmpl-failed", "candidates": cands}, {"candidates": cands}]})
    assert r.status_code == 422 and r.json()["detail"] == [
        "chatcmpl-nope: request_id not found in the log's last 30 days", "chatcmpl-failed: the logged call has no response (it failed)",
        "item 4: send request (and response) or request_id"]
    job_id = _post(client, {"items": [{"request_id": "chatcmpl-1", "candidates": cands},     # mixed with a full item
                                      dict(_item(2), candidates=cands)]})
    assert asked[-1] == ["chatcmpl-1"]                           # one lookup per batch, only for the id-only items
    p, _ = jobs.request(job_id, "chatcmpl-1")                    # the id defaults to the request_id
    assert p["model"] == "gpt-5.4-2026-03-05" and p["recorded"] == "Refunded."
    assert (p["request"]["max_output_tokens"], p["request"]["tool_choice"]) == (300, "required")
    assert [t[0] for t in p["request"]["tools_defined"]] == ["refund"]
    _work()
    assert jobs.get(job_id)["status"] == "done"


def test_request_ids_need_bigquery(client, monkeypatch):
    from core.ledger import bq
    monkeypatch.setattr(bq, "configured", lambda: False)
    r = client.post("/api/audit/models", json={"requests": [
        {"request_id": "chatcmpl-1", "candidates": [{"label": "a", "model": "m"}]}]})
    assert r.status_code == 422 and "need BigQuery" in r.json()["detail"][0]


def test_without_a_budget_a_job_runs_to_the_end(client):
    job_id = _post(client, {"items": [_item(i) for i in range(12)]})     # $1 per item, no budget given
    _work()
    j = jobs.get(job_id)
    assert (j["status"], j["items_done"], j["max_budget_usd"], j["stop_reason"]) == ("done", 12, None, None)
    assert client.get("/api/audit/models/" + job_id).json()["max_budget_usd"] is None


def test_a_refused_account_stops_the_job_until_resumed(client, monkeypatch):
    from app.services.llm_client import Refused
    job_id = _post(client, {"items": [_item(i) for i in range(7)]})
    monkeypatch.setattr(jobs, "validate_many", lambda *a, **k: (_ for _ in ()).throw(Refused("insufficient_quota")))
    _work()
    j = jobs.get(job_id)
    assert (j["status"], j["items_done"], j["workers"]) == ("stopped", 0, 0)
    assert "refused the account (insufficient_quota)" in j["stop_reason"]
    monkeypatch.setattr(jobs, "validate_many", _fake_engine)                      # credit added
    client.post("/api/audit/models/%s/resume" % job_id)
    _work()
    assert jobs.get(job_id)["status"] == "done"


def test_a_model_that_is_not_a_name_is_refused_at_submit(client):
    bad = dict(_item(1), request={"model": ["gpt-5.4"], "messages": [{"role": "user", "content": "x"}]})
    long = dict(_item(2), request={"model": "m" * 121, "messages": [{"role": "user", "content": "x"}]})
    r = client.post("/api/audit/models", json=_audit({"items": [bad, long]}))
    assert r.status_code == 422 and r.json()["detail"] == [
        "req-1: request.model must be a model name of at most 120 characters",
        "req-2: request.model must be a model name of at most 120 characters"]


def test_the_callback_waits_for_groups_still_running(client, monkeypatch):
    job_id = _post(client, {"items": [_item(i) for i in range(10)], "max_budget_usd": 1.5,
                            "callback_url": "https://hooks.example/ta"})
    sent = []
    monkeypatch.setattr(jobs, "_deliver", lambda url, body: sent.append((body["status"], body["items_done"])))
    first = jobs.claim("w1")                                     # w1 holds requests 0-4 for now
    jobs.run_group(*jobs.claim("w2"))                            # w2 spends $5: over the $1.50 budget
    assert jobs.claim("w2") is None and jobs.get(job_id)["status"] == "stopped" and sent == []   # w1 still running
    jobs.run_group(*first)
    jobs.claim("w1")
    j = jobs.get(job_id)
    assert (j["status"], j["items_done"], j["stop_reason"]) == ("done", 10, None) and sent == [("done", 10)]


def test_job_list_shows_each_candidates_result(client):
    job_id = _post(client, {"items": [_item(i) for i in range(2)]})
    _work()
    assert "summary" not in client.get("/api/audit/models").json()[0]
    got = client.get("/api/audit/models?with_summary=1").json()[0]
    assert got["id"] == job_id
    assert [(s["label"], s.get("within_rate"), s.get("cost_vs_original_pct")) for s in got["summary"]] == [
        ("original", None, None), ("router-a", 1.0, -67), ("router-b", 0.0, -91)]


def test_a_batch_counts_each_labels_answers(client, monkeypatch):
    def counted(items, spec, run=None):
        out = _fake_engine(items, spec)
        for r in out:
            r["candidates"][0]["answers"] = {"match": 3, "acceptable": 1, "drift": 1, "unclear": 0}
        return out
    monkeypatch.setattr(jobs, "validate_many", counted)
    job_id = _post(client, {"items": [_item(i) for i in range(3)]})
    _work()
    by = {s["label"]: s.get("answers") for s in jobs.summary(job_id)}
    assert by == {"original": None, "router-a": {"match": 9, "acceptable": 3, "drift": 3, "unclear": 0},
                  "router-b": None}                              # router-b's results carry no counts (older results)


def test_the_api_reference_matches_what_the_api_returns(client, monkeypatch):
    """/openapi.json documents the public /api calls only (model audits), with the key as their auth, and every documented response model
    takes a real response (the real engine, fake model calls) with no field missing or undocumented."""
    from app.web import public as v
    from validation import engine

    def run(trace, model):                                       # router-a answers req-2 with another model
        served = "gpt-5.4-nano" if model == "gpt-5.4-mini" and "2" in trace["input_messages"][-1]["content"] else model
        return {"output": "%s ok" % served, "usage": {"input": 10, "output": 2, "cache_read": 0, "cache_write": 0},
                "latency_ms": 5, "model": served, "stop_reason": "stop", "degraded": False}
    monkeypatch.setattr(engine.judges, "fit", lambda ref, cand, req, spec: (True, "same", 0.001))
    monkeypatch.setattr(engine.judges, "coherence", lambda req, outs, spec: {
        "agree": len(outs), "of": len(outs), "divergent": set(), "reasons": {}, "cost_usd": 0.001})
    monkeypatch.setattr(jobs, "validate_many", lambda items, spec: engine.validate_many(items, spec, run))
    monkeypatch.setattr(jobs, "_deliver", lambda url, body: None)
    r = client.post("/api/audit/models", json=_audit({"items": [_item(1), _item(2)], "callback_url": "http://cb/x"}))
    v.Submitted.model_validate(r.json())
    assert v.Submitted.model_validate(r.json())
    job_id = r.json()["audits"][0]["id"]
    _work()
    got = v.Status.model_validate(client.get("/api/audit/models/" + job_id).json())
    assert got.status == "done" and got.routing and got.callback.sent_at and got.summary[1].answers.match == 6   # 2 requests x 3 clear passes
    page = v.ResultsPage.model_validate(client.get("/api/audit/models/%s/results" % job_id).json())
    assert page.total == 2 and page.results[0].candidates[0].runs[0].judges[0].kept is True
    one = v.Result.model_validate(client.get("/api/audit/models/%s/results/req-1" % job_id).json())
    assert [m.role for m in one.request.messages] == ["system", "user"] and one.request.tools == []
    for q in ("", "?with_summary=1"):
        [v.Listed.model_validate(x) for x in client.get("/api/audit/models" + q).json()]
    basis = v.CostBasis.model_validate(client.get("/api/audit/models/%s/cost" % job_id).json())
    by = {m.model: m for m in basis.models}
    assert by["gpt-5.4"].roles == ["original"] and by["gpt-5.4"].calls == by["gpt-5.4"].priced_calls == 8   # 2 x 4 re-runs
    assert "router-a" in by["gpt-5.4-nano"].roles and by["claude-sonnet-5"].roles == ["judge"]
    assert (by["gpt-5.4"].source, by["gpt-5.4"].reason) == ("catalog", None)                              # no gateway here
    assert basis.unpriced_calls == 0 and basis.comparisons["router-a"]["cost"].compared == 2

    spec = client.get("/openapi.json").json()
    assert set(spec["paths"]) == {"/api/audit/models", "/api/audit/models/{audit_id}", "/api/audit/models/{audit_id}/resume",
                                  "/api/audit/models/{audit_id}/results", "/api/audit/models/{audit_id}/results/{request_id}",
                                  "/api/audit/models/strategies", "/api/audit/models/estimate", "/api/audit/models/preview",
                                  "/api/audit/models/{audit_id}/cost"}
    assert spec["paths"]["/api/audit/models/{audit_id}"]["get"]["responses"]["200"]["content"]["application/json"][
        "schema"] == {"$ref": "#/components/schemas/Status"}
    assert client.get("/docs").status_code == 200


def test_no_database_url_stops_the_app_unless_dev(monkeypatch):
    import credentials
    from app.services import db
    settings = {}
    monkeypatch.setattr(credentials, "get_config", lambda name, default=None, **kw: settings.get(name, default))
    with pytest.raises(RuntimeError):
        with TestClient(app):
            pass
    settings["APP_ENV"] = "prod"
    with pytest.raises(RuntimeError):
        db.url()
    settings["APP_ENV"] = "dev"
    assert db.url().startswith("sqlite:")
    settings["DATABASE_URL"] = "postgresql+psycopg://h/d"
    assert db.url() == "postgresql+psycopg://h/d"


def test_the_web_ui_is_served_under_app(client, monkeypatch, tmp_path):
    from app.web import server
    assert client.get("/app/validations").status_code in (200, 503)      # 503 until `npm run build` has run
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<div id=root></div>")
    (tmp_path / "assets" / "index-abc.js").write_text("console.log(1)")
    monkeypatch.setattr(server, "_DIST", str(tmp_path))
    r = client.get("/app/validations/val_1/requests/a/b")                  # any page route -> the app's index.html
    assert r.status_code == 200 and "root" in r.text and r.headers["cache-control"] == "no-cache"
    r = client.get("/app/assets/index-abc.js")
    assert r.text == "console.log(1)" and "immutable" in r.headers["cache-control"]
    assert "root" in client.get("/app/..%2f..%2fcredentials.py").text      # never a file outside the build
    assert client.get("/app", follow_redirects=False).headers["location"] == "/app/"


def test_one_scope_and_the_audits_models_stand_in_for_missing_candidates(client):
    req = {k: v for k, v in _item(1).items() if k != "candidates"}
    assert client.post("/api/audit/models", json={}).status_code == 422                     # no scope
    two = {"requests": [req], "usecases": ["uc-x"], "models": ["gpt-5.4-mini"]}
    assert client.post("/api/audit/models", json=two).status_code == 422                    # two scopes
    assert client.post("/api/audit/models", json={"requests": [req]}).status_code == 422   # no models
    aid = _post(client, {"requests": [req], "models": ["gpt-5.4-mini"]})
    p, _ = jobs.request(aid, "req-1")
    assert p["candidates"] == [{"label": "gpt-5.4-mini", "model": "gpt-5.4-mini"}]                       # labels are models
    a = client.get("/api/audit/models/" + aid).json()
    assert (a["scope"], a["strategy"], a["models"], list(a["samples"])) == ("requests", "manual", ["gpt-5.4-mini"], [""])


def test_a_candidate_with_settings_gets_a_plain_label():
    from app.web.public import CandidateIn, candidate
    assert candidate(CandidateIn(model="claude-opus-5")) == {"label": "claude-opus-5", "model": "claude-opus-5"}
    low = candidate(CandidateIn(model="claude-opus-5", settings={"reasoning_effort": "low", "thinking": None}))
    assert low["label"] == "claude-opus-5 · effort low" and low["settings"] == {"reasoning_effort": "low", "thinking": None}
    assert candidate(CandidateIn(model="claude-opus-5", settings={"thinking": {"type": "disabled"}}))["label"] == \
        "claude-opus-5 · thinking off"
    assert candidate(CandidateIn(label="mine", model="m", settings={"top_p": 0.5}))["label"] == "mine"


def test_one_unreadable_request_is_named_and_the_others_still_checked(client, monkeypatch):
    from connectors.bigquery import source
    real = source.to_trace
    monkeypatch.setattr(source, "to_trace", lambda req, resp, agent: (_ for _ in ()).throw(RuntimeError("bad block"))
                        if "order 2" in str(req) else real(req, resp, agent))
    dup = _item(3, candidates=(("a", "m1"), ("a", "m2")))
    r = client.post("/api/audit/models", json=_audit({"items": [_item(1), _item(2), dup]}))
    assert r.status_code == 422
    assert r.json()["detail"] == ["req-2: the request could not be read: bad block",
                                  "req-3: candidate labels must be unique"]


def test_an_unexpected_error_is_json_with_an_error_id(monkeypatch):
    from app.web import model_audits
    monkeypatch.setattr(model_audits.audits, "STRATEGIES", None)          # strategies() then fails on it
    r = TestClient(app, raise_server_exceptions=False).get("/api/audit/models/strategies")
    assert r.status_code == 500
    body = r.json()
    assert body["detail"] == "the server could not process this request" and body["error_id"].startswith("err_")


def test_a_request_with_images_is_noted_and_a_model_refusing_them_says_why(client, monkeypatch):
    from app.web import public as v
    from validation import engine
    item = _item(1, candidates=(("text-only", "gpt-5.4-nano"),))
    item["request"]["messages"][1]["content"] = [{"type": "text", "text": "what is on this receipt?"},
                                                 {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]

    def run(trace, model):
        if model == "gpt-5.4-nano":
            raise RuntimeError("Invalid content type. image_url is only supported by certain models.")
        return {"output": "a receipt", "usage": {"input": 10, "output": 2, "cache_read": 0, "cache_write": 0},
                "latency_ms": 5, "model": model, "stop_reason": "stop", "degraded": False}
    monkeypatch.setattr(engine.judges, "coherence", lambda req, outs, spec: {
        "agree": len(outs), "of": len(outs), "divergent": set(), "reasons": {}, "cost_usd": 0.0})
    monkeypatch.setattr(jobs, "validate_many", lambda items, spec: engine.validate_many(items, spec, run))
    job_id = _post(client, {"items": [item]})
    assert client.get("/api/audit/models/" + job_id).json()["samples"][""][0]["notes"] == ["carries 1 image"]
    _work()
    one = v.Result.model_validate(client.get("/api/audit/models/%s/results/req-1" % job_id).json())
    assert one.notes == ["carries 1 image"] and "[image]" in one.request.messages[1].content
    cand = one.candidates[0]
    assert (cand.verdict, cand.reason) == ("unverified", "this model does not accept the 1 image this request carries")


def test_a_rebuilt_rerun_never_drops_the_media_it_carries(monkeypatch):
    from app.services import audit, llm_client
    monkeypatch.setattr(llm_client, "run", lambda **kw: pytest.fail("must not call the model"))
    trace = {"input_messages": [{"role": "user", "content": "[image]\nwhat is this?"}], "logged_request": None,
             "media": {"image": 1}}
    with pytest.raises(ValueError, match="carries 1 image, which a re-run rebuilt from its text cannot send"):
        audit.replay(trace, "gpt-5.4")


def test_a_same_model_request_is_counted_apart_and_in_no_rate(client, monkeypatch):
    from validation import engine
    run = lambda trace, model: {"output": "ok", "usage": {"input": 10, "output": 2, "cache_read": 0, "cache_write": 0},
                                "latency_ms": 5, "model": model, "stop_reason": "stop", "degraded": False}
    monkeypatch.setattr(engine.judges, "fit", lambda ref, cand, req, spec: (True, "same", 0.0))
    monkeypatch.setattr(engine.judges, "coherence", lambda req, outs, spec: {
        "agree": len(outs), "of": len(outs), "divergent": set(), "reasons": {}, "cost_usd": 0.0})
    monkeypatch.setattr(jobs, "validate_many", lambda items, spec: engine.validate_many(items, spec, run))
    own = dict(_item(3, candidates=(("new", "gpt-5.4-mini"),)))
    own["request"] = dict(own["request"], model="gpt-5.4-mini")          # this one was answered by the candidate itself
    job_id = _post(client, {"items": [_item(1, candidates=(("new", "gpt-5.4-mini"),)),
                                      _item(2, candidates=(("new", "gpt-5.4-mini"),)), own]})
    _work()
    from app.web import public as v
    got = client.get("/api/audit/models/" + job_id).json()
    assert v.Status.model_validate(got).verdicts[""]["new"].verdict == "passes"     # on the 2 requests compared
    by = {s["label"]: s for s in got["summary"]}
    assert (by["new"]["requests"], by["new"]["within"], by["new"]["same_model"], by["new"]["within_rate"]) == (3, 2, 1, 1.0)
    assert by["new"]["comparison"]["cost"]["requests"] == 2                # the same-model request isn't compared
    assert client.get("/api/audit/models/%s/results?show=problems" % job_id).json()["total"] == 0
    one = client.get("/api/audit/models/%s/results/req-3" % job_id).json()
    assert one["candidates"][0]["verdict"] == "same_model" and one["comparison"]["new"]["cost"]["requests"] == 0


def test_the_audit_list_costs_the_same_queries_for_any_number_of_audits(client):
    """The list read a few queries per audit (181 for 30 audits); now its queries don't grow with the audits."""
    from sqlalchemy import event
    from app.services import db

    def queries():
        n = [0]
        def seen(*a):
            n[0] += 1
        event.listen(db.ready(), "before_cursor_execute", seen)
        try:
            assert client.get("/api/audit/models?with_summary=1").status_code == 200
        finally:
            event.remove(db.ready(), "before_cursor_execute", seen)
        return n[0]
    _post(client, {"items": [_item(1)]})
    _work()
    client.get("/api/audit/models")                       # the first read writes the finished audit's verdicts
    few = queries()
    for i in range(4):
        _post(client, {"items": [_item(i)]})
    _work()
    client.get("/api/audit/models")
    assert 0 < few and queries() == few
