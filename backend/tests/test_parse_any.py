"""Any logged request and response is read without raising: a production call of a shape we never saw must not 500.
Seeded, so a failure reproduces."""
import json
import random

from connectors.bigquery.source import media_of, media_notes, to_trace
from contract.trace import norm_content
from validation.engine import request_text

_KEYS = ["role", "content", "type", "text", "messages", "system", "tools", "tool_choice", "choices", "message",
         "usage", "model", "id", "image_url", "source", "input", "name", "function", "arguments", "tool_calls",
         "max_tokens", "prompt_tokens", "completion_tokens", "prompt_tokens_details", "cached_tokens", "title",
         "filename", "file", "data", "url", "output_config", "thinking", "tool_use_id", "is_error"]
_TYPES = ["text", "image", "image_url", "tool_use", "tool_result", "document", "thinking", "input_audio", "file",
          "server_tool_use", "web_search_tool_result", "mcp_tool_result", "search_result", "video", "weird", None]
_ROLES = ["system", "user", "assistant", "tool", "developer", "function", "model", "", None, 3]


def _value(r, depth):
    k = r.random()
    if depth > 3 or k < 0.25:
        return r.choice([None, True, 0, -1, 7, 1.5, 1e300, "", "x", "hello world", "data:image/png;base64,AAAA", [], {}])
    if k < 0.55:
        return [_value(r, depth + 1) for _ in range(r.randint(0, 4))]
    return _block(r, depth + 1)


def _block(r, depth):
    b = {r.choice(_KEYS): _value(r, depth + 1) for _ in range(r.randint(0, 4))}
    if r.random() < 0.7:
        b["type"] = r.choice(_TYPES)
    if r.random() < 0.5:
        b["content"] = _value(r, depth + 1)
    return b


def _message(r):
    m = _block(r, 1) if r.random() < 0.9 else _value(r, 1)
    if isinstance(m, dict) and r.random() < 0.8:
        m["role"] = r.choice(_ROLES)
    return m


def _request(r):
    shape = r.random()
    if shape < 0.1:
        return _value(r, 0)                                     # not even a dict
    body = {k: _value(r, 1) for k in r.sample(_KEYS, r.randint(0, 5))}
    if shape < 0.9:
        body["messages"] = [_message(r) for _ in range(r.randint(0, 5))]
    if r.random() < 0.3:
        body["system"] = r.choice(["be brief", [{"type": "text", "text": "be brief"}], _value(r, 1)])
    if r.random() < 0.5:
        body["model"] = r.choice(["claude-sonnet-5", "gpt-5.4", "", None, 5, "x" * 300])
    return body


def _response(r):
    if r.random() < 0.15:
        return _value(r, 0)
    resp = {k: _value(r, 1) for k in r.sample(_KEYS, r.randint(0, 4))}
    if r.random() < 0.5:
        resp["choices"] = r.choice([[{"message": _message(r)}], [], [None], {"message": "x"}, _value(r, 1)])
    if r.random() < 0.3:
        resp["content"] = [_block(r, 1) for _ in range(r.randint(0, 3))]
    if r.random() < 0.4:
        resp["usage"] = r.choice([{"prompt_tokens": 10, "completion_tokens": 3}, {"input_tokens": "x"}, [1], None,
                                  {"prompt_tokens": 1e300}, _value(r, 1)])
    return resp


def test_any_logged_call_is_read_without_raising():
    r = random.Random(20261130)
    for n in range(3000):
        req, resp = _request(r), _response(r)
        for request, response in ((req, resp), (json.dumps(req), json.dumps(resp))):
            try:
                t = to_trace(request, response, "fuzz")
                assert isinstance(t["output"], str)
                assert all(isinstance(m["content"], str) for m in t["input_messages"])
                request_text(t)
                media_notes(t["media"])
            except Exception as e:                              # name the case, so it can be added below
                raise AssertionError("case %d: %r on request=%s response=%s"
                                     % (n, e, json.dumps(req, default=str)[:300], json.dumps(resp, default=str)[:300]))


def test_a_tool_result_holding_an_image_reads_as_a_marker():
    shot = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo" * 50}}
    req = {"model": "claude-sonnet-5", "messages": [
        {"role": "user", "content": "check the screen"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "screenshot", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                      "content": [shot, {"type": "text", "text": "the login page"}]}]}]}
    t = to_trace(req, {"content": [{"type": "text", "text": "it shows a login page"}]}, "api")
    assert t["input_messages"][2]["content"] == "[image]\nthe login page"
    assert "iVBOR" not in json.dumps(t["input_messages"])
    assert t["media"] == {"image": 1} and media_notes(t["media"]) == ["carries 1 image"]
    assert t["logged_format"] == "anthropic"
    assert "iVBOR" not in request_text(t)


def test_media_markers_name_documents_and_count_every_kind():
    assert norm_content([{"type": "document", "title": "Q3 report", "source": {"type": "base64", "data": "JVBER"}},
                         {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                         {"type": "file", "file": {"filename": "a.csv", "file_data": "Zm9v"}},
                         {"type": "thinking", "thinking": "hidden"}, "plain"]) \
        == "[document: Q3 report]\n[image]\n[file: a.csv]\nplain"
    body = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}},
                                                      {"type": "image_url", "image_url": {"url": "y"}},
                                                      {"type": "input_audio", "input_audio": {"data": "z"}}]}]}
    assert media_of(body) == {"image": 2, "audio": 1}
    assert media_notes(media_of(body)) == ["carries 1 audio and 2 images"]
    assert media_of({"messages": "text"}) == {} and media_notes({}) == []
