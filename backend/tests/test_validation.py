"""The validation engine, its judge-reply readers, the downgrade adapter and the measured run record. Offline."""
try:
    import httpx2 as httpx          # what openai >= 3.4 ships; older ones used httpx
except ModuleNotFoundError:
    import httpx
import types

import openai
import pytest

from validation import judges, engine, Spec, Item, Candidate, validate, validate_many
from app.services import downgrade_refset, llm_client


# ── judge replies are read strictly ──────────────────────────────────────────────────────────────────────────────
def test_fit_reply_parsing():
    assert judges.parse_fit("KEPT - same decision") == (True, "same decision")
    assert judges.parse_fit("**BROKE** - changed the amount")[0] is False
    assert judges.parse_fit("Verdict: KEPT - fine")[0] is True
    # prose that merely contains the words is not a verdict; the verdict line decides
    assert judges.parse_fit("The candidate kept the tool but changed the amount.\nBROKE - amount 50 -> 100") == \
        (False, "amount 50 -> 100")
    assert judges.parse_fit("It broke nothing material.")[0] is None           # no verdict: the vote abstains
    assert judges.parse_fit("") == (None, "no verdict in the judge's reply")
    assert judges.parse_fit("EQUIVALENT - same decision and identifier") == (True, "same decision and identifier")
    assert judges.parse_fit("VARIATION - another valid option") == (True, "acceptable: another valid option")
    assert judges.parse_fit("**DRIFT** - claims an unstated policy") == (False, "claims an unstated policy")
    assert judges.parse_fit("UNSURE - output is truncated") == (None, "unclear: output is truncated")


def test_coherence_reply_parsing():
    assert judges.parse_coherence("CONSISTENT 4/5\nDIVERGENT 2\n2: changed the amount", 5) == (4, {2}, {2: "changed the amount"})
    assert judges.parse_coherence("CONSISTENT 5/5\nDIVERGENT none", 5) == (5, set(), {})
    assert judges.parse_coherence("CONSISTENT 3/5", 5) == (3, set(), {})
    assert judges.parse_coherence("CONSISTENT 4/5\nDIVERGENT: output 1\n1: says MFA is missing", 5)[:2] == (4, {1})
    assert judges.parse_coherence("DIVERGENT 2\n3: a reason", 5)[:2] == (4, {2})   # the list stays on its own line
    assert judges.parse_coherence("", 5) is None                                     # unreadable -> unknown, never 5/5
    assert judges.parse_coherence("I cannot assess this.", 5) is None


# ── the engine ───────────────────────────────────────────────────────────────────────────────────────────────────
def _trace(user="refund order 1"):
    return {"input_messages": [{"role": "system", "content": "Billing agent."}, {"role": "user", "content": user}],
            "usage": {"input_tokens": 100, "output_tokens": 20, "cached_tokens": 0}, "runtime_ms": 900}


def _run(trace, model):
    if model == "broken-model":
        raise RuntimeError("404 model not found")
    return {"output": "%s says ok" % model, "usage": {"input": 100, "output": 20, "cache_read": 0, "cache_write": 0},
            "latency_ms": 10, "model": model, "stop_reason": "end_turn", "degraded": False}


def _judges(monkeypatch, kept_if=lambda cand: True, agree=5):
    monkeypatch.setattr(engine.judges, "fit", lambda ref, cand, req, spec: (kept_if(cand), "why", 0.001))
    monkeypatch.setattr(engine.judges, "coherence",
                        lambda req, outs, spec: {"agree": agree, "of": len(outs), "divergent": set(), "reasons": {},
                                                 "cost_usd": 0.002})


def _item(candidates=("claude-haiku-4-5",), recorded="recorded answer"):
    return Item(id="r1", request=_trace(), model="claude-sonnet-5", recorded=recorded,
                candidates=[Candidate("c%d" % i, m) for i, m in enumerate(candidates)])


def test_within_with_measured_runs(monkeypatch):
    _judges(monkeypatch)
    r = validate(_item(), Spec(), _run)
    c = r["candidates"][0]
    assert (c["verdict"], c["kept"], c["of"], c["fit_rate"]) == ("within", 3, 3, 1.0)     # 3 clear passes: no more runs
    assert r["reference"]["of"] == 5 and r["reference"]["consistency"] == 1.0 and r["reference"]["runs"][0]["recorded"] is True
    assert c["runs"][0]["latency_ms"] == 10 and c["runs"][0]["cost_usd"] > 0 and c["runs"][0]["votes"] == "1/1"
    assert c["latency_ms"] == 10 and r["spend_usd"] > 0 and c["judge_reason"] == "why"


def test_rates_not_counts(monkeypatch):
    _judges(monkeypatch)                                               # 3/3 candidate runs vs a 5/5 reference set
    c = validate(_item(), Spec(candidate_runs=3), _run)["candidates"][0]
    assert (c["verdict"], c["kept"], c["of"]) == ("within", 3, 3)      # the old count arithmetic would have failed this


def test_unverified_cases(monkeypatch):
    _judges(monkeypatch, agree=None)
    assert validate(_item(), Spec(), _run)["candidates"][0]["verdict"] == "unverified"       # unreadable coherence
    _judges(monkeypatch, agree=2)
    c = validate(_item(), Spec(), _run)["candidates"][0]
    assert c["verdict"] == "unverified" and "2/5 consistent" in c["reason"]                  # below the floor
    def too_large(*a):
        raise RuntimeError("400 prompt is too long: 1204331 tokens > 1000000 maximum")
    monkeypatch.setattr(engine.judges, "fit", too_large)
    c = validate(_item(), Spec(), _run)["candidates"][0]                                    # never judged on a cut
    assert c["verdict"] == "unverified" and "too large for the judge" in c["reason"]
    _judges(monkeypatch)
    c = validate(_item(candidates=("broken-model",)), Spec(), _run)["candidates"][0]
    assert c["verdict"] == "unverified" and "5 of 5 candidate calls failed" in c["reason"]
    assert c["runs"][0]["error"].startswith("404")


def test_outside_and_no_recorded(monkeypatch):
    _judges(monkeypatch, kept_if=lambda cand: "haiku" in cand, agree=4)
    r = validate(_item(candidates=("claude-haiku-4-5", "gpt-5"), recorded=None), Spec(), _run)
    assert len(r["reference"]["runs"]) == 5 and not any(x.get("recorded") for x in r["reference"]["runs"])
    by = {c["label"]: c for c in r["candidates"]}
    assert by["c0"]["verdict"] == "within" and by["c1"]["verdict"] == "outside"
    assert by["c0"]["model"] == "claude-haiku-4-5" and by["c1"]["model"] == "gpt-5"


def test_many_items_keep_order(monkeypatch):
    _judges(monkeypatch)
    items = [Item(id="a", request=_trace("a"), model="claude-sonnet-5", recorded="x", candidates=[Candidate("k", "claude-haiku-4-5")]),
             Item(id="b", request=_trace("b"), model="claude-sonnet-5", recorded="y", candidates=[])]
    out = validate_many(items, Spec(candidate_runs=2, votes=1), _run)
    assert [o["id"] for o in out] == ["a", "b"] and out[1]["candidates"] == []


# ── the downgrade adapter: report rows + call-site roll-up ───────────────────────────────────────────────────────
def test_downgrade_rollup(monkeypatch):
    def fake(items, spec, run=None):
        return [{"id": it.id, "model": it.model, "spend_usd": 0.01,
                 "reference": {"agree": 5, "of": 5, "runs": [{"output": "o", "agrees": True, "reason": ""}]},
                 "candidates": [{"label": "cheaper", "model": "claude-haiku-4-5", "kept": 4, "of": 5,
                                 "verdict": "within" if int(it.id) < 4 else "outside", "reason": "r",
                                 "latency_ms": 10, "cost_usd": 0.001,
                                 "runs": [{"output": "c", "kept": True, "votes": "3/3", "judges": [], "reason": "r",
                                           "latency_ms": 10, "cost_usd": 0.001}]}]} for it in items]
    monkeypatch.setattr(downgrade_refset, "validate_many", fake)
    sample = [_trace("t%d" % i) for i in range(5)]
    rows, node, safe = downgrade_refset.prove_transform_refset(sample, "claude-haiku-4-5", "claude-sonnet-5")
    assert (node, safe) == ("SAFE", 4) and rows[4]["verdict"] == "NOT-SAFE"        # 4 of 5 inputs -> SAFE
    assert rows[0]["self_rate"] == "5/5" and rows[0]["samples"][0]["votes"] == "3/3"
    rows, node, safe = downgrade_refset.prove_transform_refset(sample[:3], "claude-haiku-4-5", "claude-sonnet-5")
    assert (node, safe) == ("SAFE", 3)
    monkeypatch.setattr(downgrade_refset, "validate_many",
                        lambda items, spec, run=None: [dict(r, candidates=[dict(r["candidates"][0], verdict="unverified")])
                                                       for r in fake(items, spec)])
    assert downgrade_refset.prove_transform_refset(sample[:2], "claude-haiku-4-5", "claude-sonnet-5")[1] == "NOT-SAFE"


# ── the model call returns a measured record, and only a 400 degrades the request ────────────────────────────────
def _resp(text="hi", tool_calls=None):
    msg = types.SimpleNamespace(content=text, tool_calls=tool_calls)
    return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg, finish_reason="stop")],
                                 model="claude-haiku-4-5-20251001",
                                 usage=types.SimpleNamespace(prompt_tokens=50, completion_tokens=5))


def _client(create):
    return types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))


def test_run_records_usage_and_degrades_only_on_400(monkeypatch):
    seen = []
    monkeypatch.setattr(llm_client, "_complete_raw", lambda **kw: (seen.append(kw), _resp())[1])
    r = llm_client.run(model="claude-haiku-4-5", messages=[{"role": "user", "content": "x"}], max_tokens=10)
    assert r["text"] == "hi" and r["usage"]["input"] == 50 and r["model"] == "claude-haiku-4-5-20251001"
    assert r["latency_ms"] >= 0 and r["stop_reason"] == "stop" and r["degraded"] is False
    assert seen[0]["messages"] == [{"role": "user", "content": "x"}] and seen[0]["max_tokens"] == 10

    call = types.SimpleNamespace(function=types.SimpleNamespace(name="refund", arguments='{"amount": 50}'))
    monkeypatch.setattr(llm_client, "_complete_raw", lambda **kw: _resp(None, [call]))
    r = llm_client.run(model="m", messages=[], max_tokens=10)
    assert (r["text"], r["tool_calls"]) == ("", [{"name": "refund", "args": {"amount": 50}}])

    bad = openai.BadRequestError.__new__(openai.BadRequestError)                  # the target rejects the request
    calls = []
    def flaky(**kw):
        calls.append(kw)
        if "reasoning_effort" in kw or "temperature" in kw:
            raise bad
        return _resp()
    monkeypatch.setattr(llm_client, "_complete_raw", flaky)
    r = llm_client.run(model="m", messages=[], max_tokens=10, reasoning=True,
                       params={"temperature": 0.2, "stop": ["END"], "response_format": {"type": "json_object"}})
    assert r["degraded"] is True and len(calls) == 2
    assert calls[0]["temperature"] == 0.2 and not {"reasoning_effort", "temperature", "stop"} & set(calls[1])
    assert calls[1]["response_format"] == {"type": "json_object"}               # what the answer must look like stays

    monkeypatch.setattr(llm_client, "_complete_raw", lambda **kw: (_ for _ in ()).throw(RuntimeError("network")))
    try:
        llm_client.run(model="m", messages=[], max_tokens=10, reasoning=True)
        raise AssertionError("a non-400 failure must propagate, not silently change the request")
    except RuntimeError:
        pass


def test_gateway_is_one_setting_and_skips_its_cache_and_log(monkeypatch):
    from app import registry
    with pytest.raises(llm_client.Refused):                   # no gateway: every call would fail, so the job stops
        llm_client.client()
    monkeypatch.setattr(registry, "_gateway", lambda: ("http://gw.test:4000", "sk-gw"))
    c = llm_client.client()                                   # the registry's (url, key) is what we send through
    assert str(c.base_url) == "http://gw.test:4000/v1/" and c.api_key == "sk-gw"

    sent = []
    monkeypatch.setattr(llm_client, "client", lambda: _client(lambda **kw: (sent.append(kw), _resp())[1]))
    monkeypatch.setattr(registry, "serving_name", lambda m: m)
    llm_client._complete_raw(model="gpt-5.4-mini", messages=[], max_tokens=5)
    assert sent[0]["extra_body"] == {"cache": {"no-cache": True}, "no-log": True}   # fresh answer, not logged as traffic

    r = llm_client.complete(model="gpt-5.4-mini", max_tokens=5, system="be brief",
                            messages=[{"role": "user", "content": [llm_client.cache_block("long prefix")]}])
    assert sent[1]["messages"] == [{"role": "system", "content": "be brief"},
                                   {"role": "user", "content": [{"type": "text", "text": "long prefix"}]}]
    assert "system" not in sent[1] and llm_client.text(r) == "hi"   # cache_control only goes to Claude


def test_unreachable_endpoint_is_raised_not_recorded(monkeypatch):
    monkeypatch.setattr(llm_client.time, "sleep", lambda s: None)
    def refused(**kw):
        raise openai.APIConnectionError(request=httpx.Request("POST", "http://gw.test"))
    monkeypatch.setattr(llm_client, "client", lambda: _client(refused))
    for call in (lambda: llm_client._complete_raw(model="m", messages=[], max_tokens=5),            # after its retries
                 lambda: validate(_item(), Spec(), lambda trace, model: llm_client._complete_raw(model=model))):
        try:
            call()
            raise AssertionError("an unreachable endpoint must not become a failed run")
        except llm_client.Unreachable:
            pass


def test_a_logged_request_is_re_sent_as_it_was(monkeypatch):
    from app.services import audit
    from connectors.bigquery.source import to_trace
    seen = []
    monkeypatch.setattr(llm_client, "_complete_raw", lambda **kw: (seen.append(kw), _resp())[1])
    msgs = [{"role": "system", "content": "Billing agent."}, {"role": "user", "content": "refund 1"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function",
                                                                    "function": {"name": "lookup", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "order 1: $50"}]
    body = {"model": "gpt-5.4", "messages": msgs, "max_tokens": 32768, "temperature": 0.2, "stream": True,
            "response_format": {"type": "json_object"}, "metadata": {"team": "x"}, "user": "u1",
            "thinking": {"type": "enabled", "budget_tokens": 4000}, "verbosity": "low", "some_new_option": {"a": 1}}
    audit.replay(to_trace(body, {}, "api"), "gpt-5.4-mini")
    assert seen[0]["messages"] == msgs and seen[0]["max_tokens"] == 32768           # no conversion, no 21k cap
    assert (seen[0]["model"], seen[0]["temperature"], seen[0]["response_format"]) == \
        ("gpt-5.4-mini", 0.2, {"type": "json_object"})
    # every logged field goes, the ones we have never heard of too; only transport, identity and per-run fields stay
    assert (seen[0]["thinking"], seen[0]["verbosity"], seen[0]["some_new_option"]) == \
        ({"type": "enabled", "budget_tokens": 4000}, "low", {"a": 1})
    assert not {"stream", "metadata", "user"} & set(seen[0])

    seen.clear()                                              # messages that aren't OpenAI chat: rebuilt from the trace
    audit.replay(to_trace({"model": "gpt-5.4", "messages": "just a prompt"}, {}, "api"), "gpt-5.4-mini")
    assert seen[0]["messages"] == [{"role": "user", "content": "just a prompt"}]


def test_out_of_credit_is_raised_at_once_not_recorded(monkeypatch):
    calls = []
    monkeypatch.setattr(llm_client.time, "sleep", lambda s: None)
    for status, body in ((429, "Budget has been exceeded! Key=token-auditor Current cost: 25.0"),     # LiteLLM budget
                         (429, "{'error': {'message': 'You exceeded your current quota, please check your plan', "
                               "'type': 'insufficient_quota', 'code': 'insufficient_quota'}}"),       # OpenAI
                         (400, "Your credit balance is too low to access the Anthropic API"),         # Anthropic
                         (401, "invalid x-api-key")):
        def refused(**kw):
            calls.append(1)
            raise openai.APIStatusError(body, response=httpx.Response(status, request=httpx.Request("POST", "http://gw")),
                                        body=None)
        monkeypatch.setattr(llm_client, "client", lambda: _client(refused))
        calls.clear()
        with pytest.raises(llm_client.Refused):
            llm_client._complete_raw(model="m", messages=[], max_tokens=5)
        assert len(calls) == 1                                     # not retried
        with pytest.raises(llm_client.Refused):                    # a model call raises it, not an unverified run
            validate(_item(), Spec(), lambda trace, model: llm_client._complete_raw(model=model))
    for status, body in ((401, "key not allowed to access model. This key can only access models=['gpt-5.4']"),
                         (403, "Request blocked by content policy"),
                         (429, "Quota exceeded for metric: generate_content requests per minute. "
                               "You exceeded your current quota")):                  # one model / request / a rate limit
        e = openai.APIStatusError(body, response=httpx.Response(status, request=httpx.Request("POST", "http://gw")),
                                  body=None)
        assert not llm_client._refused(e), body


def test_a_timeout_is_one_slow_call_not_an_unreachable_endpoint(monkeypatch):
    monkeypatch.setattr(llm_client.time, "sleep", lambda s: None)
    def slow(**kw):
        raise openai.APITimeoutError(request=httpx.Request("POST", "http://gw.test"))
    monkeypatch.setattr(llm_client, "client", lambda: _client(slow))
    with pytest.raises(openai.APITimeoutError):
        llm_client._complete_raw(model="m", messages=[], max_tokens=5)
    _judges(monkeypatch)
    c = validate(_item(), Spec(), lambda trace, model: llm_client._complete_raw(model=model))["candidates"][0]
    assert c["verdict"] == "unverified"                          # that request, not the whole job


def test_a_failed_judge_call_leaves_the_request_unverified(monkeypatch):
    _judges(monkeypatch)
    def blocked(*a):
        raise RuntimeError("400 output blocked by content filter")
    monkeypatch.setattr(engine.judges, "fit", blocked)
    c = validate(_item(), Spec(), _run)["candidates"][0]
    assert (c["verdict"], c["reason"]) == ("unverified", "a judge call failed: 400 output blocked by content filter")
    _judges(monkeypatch)
    monkeypatch.setattr(engine.judges, "coherence", blocked)
    c = validate(_item(), Spec(), _run)["candidates"][0]
    assert c["verdict"] == "unverified" and c["reason"].startswith("a judge call failed")



def test_unsure_votes_abstain(monkeypatch):
    _judges(monkeypatch)
    # in order: each answer's first vote, then two more for each answer whose first vote wasn't a pass
    votes = iter([(None, "unsure: truncated", 0.0)] * 3 + [(True, "same", 0.0)] * 6)
    monkeypatch.setattr(engine.judges, "fit", lambda *a: next(votes))
    one_at_a_time = Spec(max_parallel=1, candidate_runs=3)       # votes reach runs in order; 3 runs, no more
    c = validate(_item(), one_at_a_time, _run)["candidates"][0]
    assert (c["verdict"], c["kept"]) == ("within", 3)            # 2 of 3 decided, both kept: one unsure vote is fine
    votes = iter([(None, "unsure: truncated", 0.0)] * 3 + [(None, "unsure: truncated", 0.0), (True, "same", 0.0)] * 3)
    c = validate(_item(), one_at_a_time, _run)["candidates"][0]
    assert (c["verdict"], c["reason"]) == ("unverified", "unsure: truncated")   # most abstained: not judged


def test_each_answer_is_judged_match_acceptable_drift_or_unclear(monkeypatch):
    _judges(monkeypatch)
    votes = iter([(True, "same", 0.0), (True, "acceptable: another valid option", 0.0),         # first votes: match,
                  (False, "changed the amount", 0.0), (None, "unclear: truncated", 0.0),          # acceptable, drift,
                  (True, "same", 0.0)] +                                                         # unclear, match
                 [(False, "changed the amount", 0.0)] * 2 +                                       # drift: 2 more
                 [(None, "unclear: truncated", 0.0), (True, "same", 0.0)])                        # unclear: 2 more
    monkeypatch.setattr(engine.judges, "fit", lambda *a: next(votes))
    c = validate(_item(), Spec(max_parallel=1, first_runs=5), _run)["candidates"][0]      # all 5 at once
    assert [r["category"] for r in c["runs"]] == ["match", "acceptable", "drift", "unclear", "match"]
    assert c["answers"] == {"match": 2, "acceptable": 1, "drift": 1, "unclear": 1}


def test_the_first_call_per_prompt_runs_before_the_rest():
    # calls sharing a prompt prefix wait for the first one, so they read the provider's cache instead of all writing it
    order = []
    items = [("a", 1), ("a", 2), ("b", 1), ("b", 2), ("a", 3)]
    out = engine._pmap_warm(lambda x: order.append(x) or x[1] * 10, items, lambda x: x[0], 4)
    assert set(order[:2]) == {("a", 1), ("b", 1)}
    assert out == [10, 20, 10, 20, 30]                       # results stay in the input's order


def test_a_pass_takes_one_vote_a_drift_three(monkeypatch):
    calls = []
    for kept, want in ((True, 3), (False, 15)):
        calls.clear()
        _judges(monkeypatch)
        monkeypatch.setattr(engine.judges, "fit", lambda *a, kept=kept: calls.append(1) or (kept, "why", 0.0))
        validate(_item(), Spec(), _run)
        assert len(calls) == want                 # 3 passes: 1 vote each; drift: 3 votes each on 3 runs, then 2 more runs


def test_a_candidate_answers_three_times_and_more_only_when_one_isnt_a_pass(monkeypatch):
    for kept, want in ((True, 3), (False, 5)):
        calls = []
        _judges(monkeypatch)
        monkeypatch.setattr(engine.judges, "fit", lambda *a, kept=kept: (kept, "why", 0.0))
        counted = lambda trace, model: calls.append(model) or _run(trace, model)
        c = validate(_item(), Spec(), counted)["candidates"][0]
        assert calls.count("claude-haiku-4-5") == want and c["of"] == want


def test_an_exact_copy_of_the_originals_answer_needs_no_judge(monkeypatch):
    _judges(monkeypatch)
    monkeypatch.setattr(engine.judges, "fit", lambda *a: pytest.fail("a copy was sent to the judge"))
    same = lambda trace, model: {**_run(trace, model), "output": " refunded order 1 \n"}
    c = validate(_item(recorded="refunded order 1"), Spec(), same)["candidates"][0]
    assert c["verdict"] == "within" and c["answers"]["match"] == 3
    assert c["runs"][0]["reason"] == "identical to one of the original's answers" and c["runs"][0]["votes"] == ""


def test_the_judge_reads_the_whole_request():
    long_doc = "clause " * 60000                                  # 420k characters: never cut
    sent = {"messages": [
        {"role": "system", "content": "Support agent."},
        {"role": "user", "content": [{"type": "text", "text": "Where is order 12? " + long_doc}]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "lookup_order", "arguments": '{"order": 12}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "order 12: shipped 2026-10-07"},
        {"role": "user", "content": "And when does it arrive?"}],
        "tools": [{"type": "function", "function": {"name": "lookup_order", "parameters": {
            "type": "object", "properties": {"order": {"type": "integer"}}, "required": ["order"]}}}]}
    text = engine.request_text({"input_messages": [], "logged_request": sent})
    assert len(text) > len(long_doc) and text.endswith("USER:\nAnd when does it arrive?")    # the latest turn kept
    assert text.index("SYSTEM:") < text.index("TOOLS the model could call:") < text.index("USER:")
    assert '"required": ["order"]' in text and '[calls lookup_order({"order": 12})]' in text
    assert "TOOL RESULT:\norder 12: shipped 2026-10-07" in text
    old = engine.request_text({"input_messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}],
                               "tools_defined": [["t", '{"name": "t"}']]})                # no logged request
    assert old == 'SYSTEM:\nS\n\nTOOLS the model could call:\n{"name": "t"}\n\nUSER:\nU'


def test_a_timeout_is_not_retried_when_the_caller_says_so(monkeypatch):
    """The grouping loop's calls: one timeout raises at once (no four 3-minute waits); others keep the retries."""
    import openai
    from app.services import llm_client
    tries = []

    class Stub:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    tries.append(1)
                    raise openai.APITimeoutError(request=httpx.Request("POST", "http://x"))
    monkeypatch.setattr(llm_client, "client", lambda: Stub)
    monkeypatch.setattr(llm_client.time, "sleep", lambda s: None)
    with pytest.raises(openai.APITimeoutError):
        llm_client._complete_raw(model="m", messages=[], max_tokens=5, retry_timeout=False)
    assert len(tries) == 1
    with pytest.raises(openai.APITimeoutError):
        llm_client._complete_raw(model="m", messages=[], max_tokens=5)
    assert len(tries) == 5


def test_judge_off_measures_without_a_verdict_and_the_cap_reaches_every_run(monkeypatch):
    """judge off: no judge call, first_runs answers per candidate, verdict not_judged. A set output cap is what every
    re-run is sent with, each model's own maximum at most."""
    from validation import engine
    monkeypatch.setattr(judges, "coherence", lambda *a, **k: 1 / 0)
    monkeypatch.setattr(judges, "fit", lambda *a, **k: 1 / 0)
    item = Item(id="r", request={"input_messages": []}, model="gpt-5.4", candidates=[Candidate("c", "gpt-5.4-mini")])
    spec = Spec(reference_runs=2, first_runs=3, candidate_runs=5, judge=False)
    r = engine.validate_many([item], spec, run=lambda t, m: {"output": "x", "usage": None, "latency_ms": 1})[0]
    c = r["candidates"][0]
    assert (c["verdict"], c["of"], c["fit_rate"], r["reference"]["agree"]) == ("not_judged", 3, None, None)

    sent = []
    import app.services.audit as audit
    monkeypatch.setattr(audit, "replay", lambda t, m, max_tokens=None: sent.append(max_tokens) or {"output": "x", "usage": None})
    monkeypatch.setattr("app.registry.max_output", lambda m: 64000)
    engine.validate_many([item], Spec(reference_runs=1, first_runs=1, judge=False, max_output_tokens=100000))
    assert sent and set(sent) == {64000}
    sent.clear()
    engine.validate_many([item], Spec(reference_runs=1, first_runs=1, judge=False))
    assert set(sent) == {None}                                           # no cap set: each request's own


def test_fields_the_client_has_no_argument_for_travel_in_the_body(monkeypatch):
    """`thinking` is not an OpenAI client argument: passed as one it would raise before any call. It goes in the body,
    beside our own no-cache and no-log."""
    sent = []
    monkeypatch.setattr(llm_client, "client", lambda: _client(lambda **kw: (sent.append(kw), _resp())[1]))
    llm_client.run(model="claude-sonnet-5", messages=[{"role": "user", "content": "hi"}], max_tokens=100,
                   params={"thinking": {"type": "adaptive"}, "temperature": 0.3})
    assert sent[0]["temperature"] == 0.3 and "thinking" not in sent[0]
    assert sent[0]["extra_body"] == {"thinking": {"type": "adaptive"}, "cache": {"no-cache": True}, "no-log": True}


def test_a_refused_request_is_retried_bare_and_says_what_it_left_out(monkeypatch):
    calls = []

    def create(**kw):
        calls.append(kw)
        if len(calls) == 1:
            raise openai.BadRequestError("thinking.budget_tokens is not supported for this model",
                                         response=httpx.Response(400, request=httpx.Request("POST", "http://gw")), body=None)
        return _resp()
    monkeypatch.setattr(llm_client, "client", lambda: _client(create))
    r = llm_client.run(model="claude-opus-5-5", messages=[{"role": "user", "content": "hi"}], max_tokens=100,
                       params={"thinking": {"type": "enabled", "budget_tokens": 4000}, "tool_choice": "required",
                               "response_format": {"type": "json_object"}})
    assert (r["degraded"], r["dropped"]) == (True, ["thinking", "tool_choice"])
    assert "tool_choice" not in calls[1] and "thinking" not in calls[1]["extra_body"]
    assert calls[1]["response_format"] == {"type": "json_object"}            # the core of the request stays


def test_a_candidate_runs_with_its_own_settings_on_top_of_the_logged_request(monkeypatch):
    """Settings belong to the candidate: its re-runs get them on top of the logged request (None removes a logged
    field), the original's re-runs stay as logged, and the same model can be tried twice with different settings."""
    from connectors.bigquery.source import to_trace
    seen = []
    monkeypatch.setattr(llm_client, "_complete_raw", lambda **kw: (seen.append(kw), _resp())[1])
    body = {"model": "claude-opus-4-8", "max_tokens": 1000, "temperature": 0.2, "thinking": {"type": "adaptive"},
            "messages": [{"role": "user", "content": "refund 1"}]}
    item = Item(id="r", request=to_trace(body, {}, "api"), model="claude-opus-4-8", candidates=[
        Candidate("low", "claude-opus-5", {"reasoning_effort": "low", "thinking": None}),
        Candidate("off", "claude-opus-5", {"thinking": {"type": "disabled"}})])
    r = validate_many([item], Spec(reference_runs=1, first_runs=1, judge=False))[0]
    by = {}
    for kw in seen:
        by.setdefault((kw["model"], kw.get("reasoning_effort"), str(kw.get("thinking"))), kw)
    assert ("claude-opus-4-8", None, "{'type': 'adaptive'}") in by                 # the original: as logged
    assert ("claude-opus-5", "low", "None") in by                                  # effort set, logged thinking removed
    assert ("claude-opus-5", None, "{'type': 'disabled'}") in by
    assert all(kw["temperature"] == 0.2 for kw in seen)                            # the rest of the request untouched
    assert [c["settings"] for c in r["candidates"]] == [{"reasoning_effort": "low", "thinking": None},
                                                        {"thinking": {"type": "disabled"}}]


def test_a_request_logged_in_anthropic_format_is_re_run_on_the_matching_endpoint(monkeypatch):
    """A body with a top-level system, output_config and content blocks goes to /v1/messages as it was logged: the
    system prompt is never lost. Its answer and usage are read in that format, and the judge sees the system prompt."""
    from app.services import audit
    from connectors.bigquery.source import to_trace
    sent, chat = [], []
    monkeypatch.setattr(llm_client, "_complete_raw", lambda **kw: chat.append(kw))
    monkeypatch.setattr(llm_client, "_messages_raw", lambda **body: (sent.append(body), {
        "model": "claude-opus-5-5", "stop_reason": "max_tokens",
        "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": "Refunding."},
                    {"type": "tool_use", "name": "refund", "input": {"order": 17}}],
        "usage": {"input_tokens": 40, "cache_read_input_tokens": 10, "output_tokens": 30,
                  "output_tokens_details": {"thinking_tokens": 12}}})[1])
    body = {"model": "claude-opus-4-8", "max_tokens": 2000, "stream": True, "metadata": {"user_id": "u"},
            "system": [{"type": "text", "text": "You are a billing agent.", "cache_control": {"type": "ephemeral"}}],
            "output_config": {"effort": "medium"}, "thinking": {"type": "adaptive"},
            "tools": [{"name": "refund", "description": "refund an order", "input_schema": {"type": "object"}}],
            "messages": [{"role": "user", "content": "refund order 17"},
                         {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "lookup", "input": {"order": 17}}]},
                         {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "order 17: $50"}]}]}
    logged_answer = {"content": [{"type": "text", "text": "Done."}, {"type": "tool_use", "name": "refund", "input": {"order": 17}}],
                     "usage": {"input_tokens": 40, "output_tokens": 9}, "model": "claude-opus-4-8"}
    trace = to_trace(body, logged_answer, "api")
    assert trace["logged_format"] == "anthropic" and trace["output"] == 'Done.\n[calls refund({"order": 17})]'
    r = audit.replay(trace, "claude-opus-5-5")
    assert not chat and len(sent) == 1                                  # never the OpenAI endpoint
    assert sent[0]["system"] == body["system"] and sent[0]["output_config"] == {"effort": "medium"}
    assert sent[0]["thinking"] == {"type": "adaptive"} and sent[0]["messages"] == body["messages"]
    assert (sent[0]["model"], sent[0]["max_tokens"]) == ("claude-opus-5-5", 2000) and "stream" not in sent[0]
    assert r["output"] == 'Refunding.\n[calls refund({"order": 17})]' and r["stop_reason"] == "max_tokens"
    assert r["usage"] == {"input": 40, "output": 30, "cache_read": 10, "cache_write": 0, "reasoning": 12}
    text = engine.request_text(trace)                                   # what the judge reads
    assert text.startswith("SYSTEM:\nYou are a billing agent.") and "[tool result] order 17: $50" in text
    assert '[calls lookup({"order": 17})]' in text

    sent.clear()                                                        # a candidate's effort: this format's own field
    audit.replay({**trace, "candidate_settings": {"reasoning_effort": "low", "thinking": None}}, "claude-opus-5-5")
    assert sent[0]["output_config"] == {"effort": "low"} and "thinking" not in sent[0] and "reasoning_effort" not in sent[0]

    assert to_trace({"model": "gpt-5.4", "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]},
                    {}, "api")["logged_format"] == "openai"


def test_an_anthropic_format_request_refused_as_logged_keeps_its_system_prompt(monkeypatch):
    calls = []

    def post(path, body, cast_to):
        calls.append(body)
        if len(calls) == 1:
            raise openai.BadRequestError("output_config.effort: not supported",
                                         response=httpx.Response(400, request=httpx.Request("POST", "http://gw")), body=None)
        return {"model": "m", "content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 1, "output_tokens": 1}}
    monkeypatch.setattr(llm_client, "client", lambda: types.SimpleNamespace(post=post))
    r = llm_client.run_messages(model="claude-haiku-4-5", max_tokens=100, body={
        "system": "Be brief.", "output_config": {"effort": "low"}, "thinking": {"type": "adaptive"},
        "messages": [{"role": "user", "content": "hi"}]})
    assert r["dropped"] == ["output_config", "thinking"] and r["degraded"]
    assert calls[1]["system"] == "Be brief." and "output_config" not in calls[1]
    assert calls[0]["no-log"] is True and calls[0]["cache"] == {"no-cache": True}       # kept out of the log and the cache


def test_rerun_sets_no_output_limit_the_original_did_not_set(monkeypatch):
    from app.services import audit
    seen = []
    monkeypatch.setattr(llm_client, "_complete_raw", lambda **kw: (seen.append(kw), _resp())[1])
    logged = {"messages": [{"role": "user", "content": "x"}]}
    audit.replay({"logged_request": logged, "output": "a long answer", "usage": {"output_tokens": 900}}, "claude-haiku-4-5")
    audit.replay({"logged_request": logged, "max_output_tokens": 300}, "claude-haiku-4-5")
    assert "max_tokens" not in seen[0] and seen[1]["max_tokens"] == 300


def test_a_comparison_is_over_the_requests_both_sides_have():
    """The original has no price on two of three requests: they drop out of BOTH sides. Averaging each side over its
    own requests showed the candidate 51% cheaper when it is 34% dearer on the request both have."""
    from validation.compare import compare
    pairs = [(13.4, 10.0), (1.0, None), (1.2, None)]
    got = compare(pairs)
    assert (got["compared"], got["candidate"], got["original"]) == (1, 13.4, 10.0)
    assert got["pct"] is None and got["note"] == "only 1 of 3 requests have this figure on both sides"
    got = compare([(13.4, 10.0)] * 9 + [(1.0, None)])                         # 90% comparable: a percentage
    assert (got["pct"], got["compared"], got["requests"]) == (34, 9, 10)
    assert compare([(1.0, 0.0)])["note"] == "the original's figure is zero"
    assert compare([(None, 1.0)])["note"] == "no request has this figure on both sides"


def test_cost_is_compared_at_list_price_and_priced_by_exact_name_only(monkeypatch):
    from app import registry
    from validation.pricing import cost_of, list_cost
    per_tok = lambda d: {"input_cost_per_token": d[0] / 1e6, "output_cost_per_token": d[1] / 1e6}
    monkeypatch.setattr(registry, "_gateway", lambda: ("https://gw.example", "k"))
    monkeypatch.setattr(registry, "_fetch_model_info", lambda b, k: [
        {"model_name": "claude-opus-4-6_standard-us", "underlying": "anthropic/claude-opus-4-6", "model_info": per_tok((5, 25))},
        {"model_name": "eu-sonnet", "underlying": "bedrock/claude-sonnet-5", "model_info": per_tok((3, 15))},
        {"model_name": "us-sonnet", "underlying": "anthropic/claude-sonnet-5", "model_info": per_tok((4, 15))},
        {"model_name": "free-model", "underlying": "openai/free-model", "model_info": {}}])
    registry.refresh()
    assert registry.exact_price("claude-opus-4-6_standard-us")[0]["input"] == 5
    assert registry.exact_price("claude-opus-4-6")[0]["output"] == 25             # its underlying id, exactly
    assert registry.exact_price("claude-opus-4-6-20260101") == (None, "the gateway has no price for claude-opus-4-6-20260101")
    assert registry.exact_price("claude-sonnet-5") == (None, "the gateway lists claude-sonnet-5 at more than one price")
    assert registry.price_gaps(["free-model", "eu-sonnet"]) == {"free-model": "the gateway has no price for free-model"}
    usage = {"input": 100, "cache_read": 900, "cache_write": 0, "output": 50}
    assert cost_of("eu-sonnet", usage) == round((100 * 3 + 900 * 0.3 + 50 * 15) / 1e6, 9)      # billed: the cache read cheap
    assert list_cost("eu-sonnet", 1000, 50) == round((1000 * 3 + 50 * 15) / 1e6, 9)             # compared: all input at list
    assert list_cost("free-model", 1000, 50) is None and list_cost("eu-sonnet", None, 50) is None


def test_a_candidate_that_is_the_original_is_not_run_or_compared(monkeypatch):
    _judges(monkeypatch)
    sent = []
    run = lambda trace, model: (sent.append(model), _run(trace, model))[1]
    mixed = Item(id="a", request=_trace(), model="claude-sonnet-5", recorded="x",
                 candidates=[Candidate("sonnet", "claude-sonnet-5"), Candidate("haiku", "claude-haiku-4-5"),
                             Candidate("sonnet low", "claude-sonnet-5", {"reasoning_effort": "low"})])
    alone = Item(id="b", request=_trace(), model="claude-sonnet-5", recorded="x",
                 candidates=[Candidate("sonnet", "claude-sonnet-5")])
    a, b = validate_many([mixed, alone], Spec(), run)
    same, haiku, low = a["candidates"]
    assert (same["verdict"], same["of"], same["runs"], same["fit_rate"]) == ("same_model", 0, [], None)
    assert same["reason"] == "the candidate is the original's own model (claude-sonnet-5): not compared, nothing was run"
    assert haiku["verdict"] == low["verdict"] == "within"              # its own settings make it another candidate
    assert sent.count("claude-sonnet-5") == 4 + 3 and sent.count("claude-haiku-4-5") == 3   # 4 re-runs + "sonnet low"
    assert b["candidates"][0]["verdict"] == "same_model" and len(b["reference"]["runs"]) == 1 and b["spend_usd"] == 0


def test_the_saving_counts_only_the_requests_that_hold_up(monkeypatch):
    """Four requests the original pays 10 for; the candidate 2, 4, 5 and 1.2, judged within, within, outside and
    unverified. Saved where it holds: (8 + 6) / 40 = 35%; with the unverified one too: 22.8 / 40 = 57%."""
    from validation import jobs
    monkeypatch.setattr(jobs, "figures", lambda cell: {"cost": cell["cost"]})
    reqs = {n: {"original": {"cost": 10.0}, "c": {"cost": c, "verdict": v}}
            for n, (c, v) in enumerate([(2, "within"), (4, "within"), (5, "outside"), (1.2, "unverified")])}
    reqs[4] = {"original": {"cost": 10.0}, "c": {"cost": None, "verdict": "same_model"}}      # in no figure
    got = jobs.savings_of(reqs)["c"]
    assert (got["saving_pct"], got["saving_pct_max"]) == (35, 57)
    assert got["saving_by_verdict"]["outside"] == {"requests": 1, "original_share_pct": 25, "saving_pct": 50}
    assert got["saving_by_verdict"]["within"] == {"requests": 2, "original_share_pct": 50, "saving_pct": 70}
    reqs[5] = {"original": {"cost": None}, "c": {"cost": 1.0, "verdict": "within"}}         # 4 of 5 priced: under 90%
    assert jobs.savings_of(reqs)["c"]["saving_pct"] is None
    measured = {0: {"original": {"cost": 10.0}, "c": {"cost": 2.0, "verdict": "not_judged"}}}
    assert jobs.savings_of(measured)["c"]["saving_pct"] is None                              # not 0%: never judged


def test_an_original_that_disagrees_with_itself_is_judged_on_quality_when_switched_on(monkeypatch):
    _judges(monkeypatch, agree=2)                                     # 2 of 5 agree: under the 0.6 floor
    item = lambda: _item(candidates=("claude-haiku-4-5", "bad-model"))
    off = validate(item(), Spec(), _run)                              # off (the default): unverified, as before
    assert {c["verdict"] for c in off["candidates"]} == {"unverified"} and off["candidates"][0]["basis"] == "agreement"
    monkeypatch.setattr(engine.judges, "fit", lambda *a: pytest.fail("an unstable request gets no fit judge"))
    seen = []
    def quality(req, answer, spec):
        seen.append(answer)
        return (False, "invents a refund", 0.001) if "bad" in answer else (True, "answers it", 0.001)
    monkeypatch.setattr(engine.judges, "quality", quality)
    r = validate(item(), Spec(quality_judge=True), _run)
    good, bad = r["candidates"]
    assert (good["verdict"], good["basis"], good["kept"], good["of"]) == ("within", "quality", 3, 3)
    assert good["reason"].endswith("(3/3 acceptable vs original 5/5)")
    assert (bad["verdict"], bad["kept"], bad["runs"][0]["category"]) == ("outside", 0, "drift")
    assert r["reference"]["basis"] == "quality" and r["reference"]["acceptable"] == 5
    assert len(seen) == 5 + 3 + 3                                     # the original's 5 answers, each candidate's 3
    monkeypatch.setattr(engine.judges, "quality", lambda req, answer, spec: (None, "unclear: can't tell", 0.0))
    unsure = validate(item(), Spec(quality_judge=True), _run)["candidates"][0]
    assert unsure["verdict"] == "unverified" and "only 0 of them could be judged" in unsure["reason"]
