"""The validation engine: does a candidate model behave like the original on a request?

The original's recorded answer plus `reference_runs` fresh re-runs form the reference set, the range of behaviour the
original itself shows; one coherence judgement says how consistent it is. Each candidate output (`first_runs`, up to
`candidate_runs` when one isn't a pass)
is judged on whether it belongs to the set: an exact copy of a reference matches with no judge call; otherwise one
judge vote, and when it isn't a pass `votes` - 1 more, the majority deciding. The judge reads the whole request and
every output, never a cut. Verdict, relative to the original's consistency:

    not_judged  the spec's `judge` is off: the answers were only measured
    unverified  a call failed (one too large for the judge included), the coherence reply was unreadable, or the
                original agrees with itself less than `coherence_floor` of the time (nothing stable to certify against)
    within      fit rate >= original's consistency - margin
    outside     otherwise

No winner is picked: every run is reported with latency, tokens, served model and cost for the caller to rank.
"""
import json
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from contract.trace import MEDIA, media_marker
from validation import judges
from validation.pricing import cost_of


def _pmap(fn, items, width):
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=min(width, len(items))) as ex:
        return list(ex.map(fn, items))


def _pmap_warm(fn, items, key, width):
    """_pmap with the first item of each `key` run before the rest: calls that share a prompt prefix then read the
    provider's prompt cache instead of all writing it at once."""
    seen, first, rest = set(), [], []
    for n, x in enumerate(items):
        (rest if key(x) in seen else first).append(n)
        seen.add(key(x))
    out = [None] * len(items)
    for batch in (first, rest):
        for n, r in zip(batch, _pmap(lambda n: fn(items[n]), batch, width)):
            out[n] = r
    return out


def _said(content):
    """A message's content as text: parts joined, a part with no text named by its type."""
    if isinstance(content, list):
        def part(p):
            if not isinstance(p, dict):
                return str(p)
            if p.get("type") == "tool_use":                   # Anthropic's format: calls and results are blocks
                return "[calls %s(%s)]" % (p.get("name"), json.dumps(p.get("input") or {}, ensure_ascii=False))
            if p.get("type") == "tool_result":
                return "[tool result] " + _said(p.get("content"))
            if isinstance(p.get("type"), str) and p["type"] in MEDIA:
                return media_marker(p)
            return p["text"] if isinstance(p.get("text"), str) and p["text"] else "[%s]" % p.get("type", "part")
        return "\n".join(part(p) for p in content)
    return content if isinstance(content, str) else "" if content is None else json.dumps(content)


_ROLE = {"system": "SYSTEM", "developer": "SYSTEM", "user": "USER", "assistant": "ASSISTANT", "tool": "TOOL RESULT",
         "function": "TOOL RESULT"}


def request_text(trace):
    """The judge's view of the request, whole: every turn in order with its tool calls and results, the tool
    definitions after the instructions. The same in all of an item's judge calls, so cached."""
    sent = trace.get("logged_request") or {}
    msgs = sent.get("messages") or trace.get("input_messages") or []
    if sent.get("system") and sent.get("messages"):          # Anthropic's format keeps the system prompt beside them
        msgs = [{"role": "system", "content": sent["system"]}, *msgs]
    listed = sent.get("tools") if isinstance(sent.get("tools"), list) else []
    tools = ([json.dumps(t.get("function", t) if isinstance(t, dict) else t, ensure_ascii=False, default=str)
              for t in listed] if sent else [schema for _, schema in trace.get("tools_defined") or []])
    parts = []
    for m in msgs:
        fns = [c.get("function") if isinstance(c.get("function"), dict) else {} for c in
               (m.get("tool_calls") if isinstance(m.get("tool_calls"), list) else []) if isinstance(c, dict)]
        calls = "".join("\n[calls %s(%s)]" % (f.get("name"), f.get("arguments")) for f in fns)
        parts.append("%s:\n%s%s" % (_ROLE.get(m.get("role"), str(m.get("role")).upper()), _said(m.get("content")),
                                     calls))
    if tools:
        lead = next((n for n, m in enumerate(msgs) if m.get("role") not in ("system", "developer")), len(msgs))
        parts.insert(lead, "TOOLS the model could call:\n" + "\n".join(tools))
    return "\n\n".join(parts)


def _default_run(trace, model, cap=0):
    from app import registry
    from app.services.audit import replay
    return replay(trace, model, max_tokens=min(cap, registry.max_output(model)) if cap else None)


def _call(run, trace, model):
    """One model call -> run record; a failure is a record too (the item becomes unverified). An unreachable endpoint
    or a refused account says nothing about the model, so it raises for the caller to wait or stop."""
    try:
        r = dict(run(trace, model))
    except Exception as e:
        from app.services.llm_client import Refused, Unreachable
        if isinstance(e, (Unreachable, Refused)):
            raise
        error = str(e)[:200]
        if trace.get("media") and _MEDIA_REFUSED.search(error.lower()):
            from connectors.bigquery.source import media_words
            error = "this model does not accept the %s this request carries" % media_words(trace["media"])
        return {"output": "", "error": error, "model": model, "usage": None, "latency_ms": None, "cost_usd": None}
    r.setdefault("model", model)
    r["cost_usd"] = cost_of(r.get("model"), r.get("usage"))
    return r


# a provider's refusal of the media a request carries, as its error words it
_MEDIA_REFUSED = re.compile(r"image|vision|multi-?modal|document|pdf|audio|video|media")
ANSWERS = ("match", "acceptable", "drift", "unclear")       # what each candidate answer was judged
_TOO_LARGE = ("context length", "context_length", "context window", "maximum context", "prompt is too long",
              "input is too long", "too many tokens")               # a judge call's error when the prompt doesn't fit


def _recorded_run(item):
    u = item.request.get("usage") or {}
    cached = u.get("cached_tokens", 0) or 0                    # the trace's input_tokens include the cached ones
    usage = {"input": max(0, (u.get("input_tokens", 0) or 0) - cached), "output": u.get("output_tokens", 0),
             "cache_read": cached, "cache_write": 0} if u else None
    return {"output": item.recorded, "recorded": True, "model": item.model, "usage": usage,
            "latency_ms": item.request.get("runtime_ms") or None, "cost_usd": cost_of(item.model, usage)}


def _verdict(kept, nruns, failed, coh, spec):
    if failed:
        return "unverified", "%d of %d candidate calls failed" % (failed, nruns)
    if coh["agree"] is None:
        return "unverified", "the original's consistency could not be read from the judge's reply"
    orig_rate, fit_rate = coh["agree"] / coh["of"], kept / nruns
    if orig_rate < spec.coherence_floor - 1e-9:
        return "unverified", ("the original gave different answers here (%d/%d consistent); no stable behaviour to "
                              "certify against" % (coh["agree"], coh["of"]))
    rates = "(%d/%d vs original %d/%d)" % (kept, nruns, coh["agree"], coh["of"])
    if fit_rate + 1e-9 >= orig_rate - spec.margin:
        return "within", "stays within the original's own range " + rates
    return "outside", "less consistent than the original " + rates


MIN_JUDGED = 3              # of the original's answers judged on quality, fewer than this certifies nothing


def _quality_verdict(kept, rows, failed, ref_q, spec):
    """The verdict when the original's own answers differ: the candidate's acceptable rate against the original's."""
    if failed:
        return "unverified", "%d of %d candidate calls failed" % (failed, len(rows))
    orig = [k for k, _, _ in ref_q if k is not None]
    if len(orig) < MIN_JUDGED:
        return "unverified", ("the original's answers differ, and only %d of them could be judged on their own "
                              "merits" % len(orig))
    mine = [x["kept"] for x in rows if x["category"] != "unclear"]
    if not mine:
        return "unverified", "none of the candidate's answers could be judged on their own merits"
    orig_rate, rate = sum(orig) / len(orig), sum(mine) / len(mine)
    rates = "(%d/%d acceptable vs original %d/%d)" % (sum(mine), len(mine), sum(orig), len(orig))
    if rate + 1e-9 >= orig_rate - spec.margin:
        return "within", "the original's answers differ; judged on their own merits, as acceptable as the original's " + rates
    return "outside", "the original's answers differ; judged on their own merits, less often acceptable " + rates


def _ok(votes, copy):
    """Whether a candidate run is kept: an exact copy of an original answer, or a majority of the decided votes."""
    decided = [k for k, _, _ in votes if k is not None]
    return copy or (len(decided) * 2 > len(votes) and sum(1 for k in decided if k) * 2 > len(decided))


def same_model(item, cand):
    """The candidate IS the original: its model by the same name, with no settings of its own. Nothing to compare."""
    return cand.model == item.model and not cand.settings


def validate_many(items, spec, run=None):
    """[Item] -> [result]. Pools across all items, every model call then every judge call, `max_parallel` wide. Each
    candidate answers `first_runs` times; only when one of those isn't a pass does it answer up to `candidate_runs`.
    A candidate that is the original's own model (same_model) is not run; when every candidate of a request is, the
    original isn't re-run either."""
    if run is None:
        run = (lambda t, m: _default_run(t, m, spec.max_output_tokens)) if spec.max_output_tokens else _default_run
    first = min(spec.first_runs, spec.candidate_runs)
    calls = []                                                  # (item index, "ref" | candidate index, model)
    idle = {i for i, it in enumerate(items) if it.candidates and all(same_model(it, c) for c in it.candidates)}
    for i, it in enumerate(items):
        if i in idle:
            continue
        calls += [(i, "ref", it.model)] * (spec.reference_runs + (0 if it.recorded else 1))
        for c, cand in enumerate(it.candidates):
            if not same_model(it, cand):
                calls += [(i, c, cand.model)] * first
    runs = defaultdict(list)
    # all at once, as production would send them: no order of ours gives one model's re-runs a cache discount
    def sent(i, who):
        """The request as this run sends it: the original's as logged, a candidate's with its own settings on top."""
        settings = None if who == "ref" else items[i].candidates[who].settings
        return {**items[i].request, "candidate_settings": settings} if settings else items[i].request
    for (i, who, _), r in zip(calls, _pmap(lambda x: _call(run, sent(x[0], x[1]), x[2]), calls, spec.max_parallel)):
        runs[(i, who)].append(r)
    reference = {i: ([_recorded_run(it)] if it.recorded else []) + runs[(i, "ref")] for i, it in enumerate(items)}
    reqs = {i: request_text(it.request) for i, it in enumerate(items)}
    ref_ok = {i: not any(r.get("error") for r in reference[i]) for i in range(len(items))}
    ref_texts = {i: {(x["output"] or "").strip() for x in reference[i]} for i in range(len(items))}
    copies = set()

    def note_copies(i, c, start):
        for j, r in enumerate(runs[(i, c)][start:], start):
            if not r.get("error") and (r["output"] or "").strip() in ref_texts[i]:
                copies.add((i, c, j))

    def fit_jobs(i, c, start):
        return [("fit", i, c, j) for j in range(start, len(runs[(i, c)]))
                if not runs[(i, c)][j].get("error") and (i, c, j) not in copies]
    for i, it in enumerate(items):
        for c in range(len(it.candidates)):
            note_copies(i, c, 0)
    jobs = [("coh", i, None, None) for i in range(len(items)) if ref_ok[i] and i not in idle] if spec.judge else []
    fits = [job for i, it in enumerate(items) if ref_ok[i] and spec.judge
            for c in range(len(it.candidates)) for job in fit_jobs(i, c, 0)]

    def judge(job):
        from app.services.llm_client import Refused, Unreachable
        kind, i, c, j = job
        ref_out = [r["output"] for r in reference[i]]
        try:
            if kind == "coh":
                return judges.coherence(reqs[i], ref_out, spec)
            if kind == "qref":
                return judges.quality(reqs[i], ref_out[j], spec)
            if kind == "qual":
                return judges.quality(reqs[i], runs[(i, c)][j]["output"], spec)
            return judges.fit(ref_out, runs[(i, c)][j]["output"], reqs[i], spec)
        except (Unreachable, Refused):
            raise
        except Exception as e:                                  # e.g. a content filter on this one request
            big = any(w in str(e).lower() for w in _TOO_LARGE)
            why = ("the request and its answers are too large for the judge (%s)" % spec.judge_model if big else
                   "a judge call failed: %s" % str(e)[:200])
            if kind == "coh":
                return {"agree": None, "of": len(ref_out), "divergent": set(), "reasons": {}, "cost_usd": 0.0,
                        "error": why}
            return None, why, 0.0                               # no vote: the run counts as not judged
    verdicts = defaultdict(list)                                # job -> its votes (coherence: its one reply)

    def judge_all(jobs):
        for job, v in zip(jobs, _pmap_warm(judge, jobs, lambda j: j[:2], spec.max_parallel)):     # one prefix per item
            verdicts[job].append(v)
        more = [job for job in jobs if job[0] == "fit" and verdicts[job][0][0] is not True for _ in range(spec.votes - 1)]
        for job, v in zip(more, _pmap(judge, more, spec.max_parallel)):    # not a pass: more votes, majority decides
            verdicts[job].append(v)
    unstable = set()                                            # judged on quality: the original's answers differ
    if spec.quality_judge:
        judge_all(jobs)                                         # coherence first: it decides which way each is judged
        for i in range(len(items)):
            coh = (verdicts.get(("coh", i, None, None)) or [{}])[0]
            if coh.get("agree") is not None and coh["agree"] / coh["of"] < spec.coherence_floor - 1e-9:
                unstable.add(i)
        jobs = [job for job in fits if job[1] not in unstable]
        for i in sorted(unstable):
            jobs += [("qref", i, None, n) for n, r in enumerate(reference[i]) if not r.get("error")]
            jobs += [("qual", i, c, j) for c in range(len(items[i].candidates))
                     for j, r in enumerate(runs[(i, c)]) if not r.get("error")]
    else:
        jobs += fits
    judge_all(jobs)

    # a candidate that didn't pass every first run answers again, up to candidate_runs, and those are judged too
    extra = [(i, c, cand.model) for i, it in enumerate(items) if ref_ok[i] and i not in unstable
             for c, cand in enumerate(it.candidates)
             if spec.judge and spec.candidate_runs > first and any(r.get("error") or not _ok(verdicts[("fit", i, c, j)], (i, c, j) in copies)
                                                    for j, r in enumerate(runs[(i, c)]))]
    if extra:
        calls = [x for x in extra for _ in range(spec.candidate_runs - first)]
        for (i, c, _), r in zip(calls, _pmap(lambda x: _call(run, sent(x[0], x[1]), x[2]), calls, spec.max_parallel)):
            runs[(i, c)].append(r)
        jobs2 = []
        for i, c, _ in extra:
            note_copies(i, c, first)
            jobs2 += fit_jobs(i, c, first)
        judge_all(jobs2)

    out = []
    for i, it in enumerate(items):
        ref = reference[i]
        coh = (verdicts[("coh", i, None, None)] or [{"agree": None, "of": len(ref), "divergent": set(), "reasons": {},
                                                "cost_usd": 0.0}])[0]
        spend = sum((r["cost_usd"] or 0) for r in ref if not r.get("recorded")) + coh["cost_usd"]
        quality = i in unstable
        ref_ok_q = [(verdicts[("qref", i, None, n)] or [(None, "", 0.0)])[0] for n in range(len(ref))] if quality else []
        spend += sum(cost for _, _, cost in ref_ok_q)
        cands = []
        for c, cand in enumerate(it.candidates):
            if same_model(it, cand):
                cands.append({"label": cand.label, "model": cand.model, "settings": None, "kept": 0, "of": 0,
                              "answers": {k: 0 for k in ANSWERS}, "fit_rate": None, "verdict": "same_model",
                              "reason": "the candidate is the original's own model (%s): not compared, nothing was "
                                        "run" % cand.model, "runs": [], "judge_reason": "", "latency_ms": None,
                              "cost_usd": None})
                continue
            cruns, rows, kept = runs[(i, c)], [], 0
            unjudged = None
            for j, r in enumerate(cruns):
                copy = (i, c, j) in copies and not quality
                votes = verdicts[("qual" if quality else "fit", i, c, j)]
                decided = [k for k, _, _ in votes if k is not None]      # unsure or failed votes abstain
                if votes and len(decided) * 2 <= len(votes):            # most abstained: this run isn't judged
                    unjudged = unjudged or next(w for k, w, _ in votes if k is None)
                yes = sum(1 for k in decided if k)
                ok = _ok(votes, copy)
                loose = sum(1 for k, w, _ in votes if k and (quality or w.startswith("acceptable:")))
                category = ("match" if copy else
                            "unclear" if r.get("error") or not votes or len(decided) * 2 <= len(votes) else
                            ("acceptable" if loose * 2 > yes else "match") if ok else "drift")
                kept += ok
                spend += (r["cost_usd"] or 0) + sum(cost for _, _, cost in votes)
                rows.append({**{k: r.get(k) for k in ("output", "model", "usage", "latency_ms", "cost_usd", "error",
                                                       "degraded", "dropped", "stop_reason")},
                             "kept": ok, "category": category,
                             "votes": "%d/%d" % (yes if ok else len(decided) - yes, len(decided)) if votes else "",
                             "reason": "identical to one of the original's answers" if copy else
                                       next((w for k, w, _ in votes if k == ok), votes[0][1] if votes else
                                            (r.get("error") or "")),
                             "judges": [{"kept": k, "reason": w} for k, w, _ in votes]})
            failed = sum(1 for r in cruns if r.get("error")) + (0 if ref_ok[i] else len(cruns))
            verdict, reason = (_quality_verdict(kept, rows, failed, ref_ok_q, spec) if quality else
                               _verdict(kept, len(cruns), failed, coh, spec))
            refused = next((r["error"] for r in cruns if (r.get("error") or "").startswith("this model does not accept")),
                           None)
            if refused and verdict == "unverified":             # the plain reason, not a count of failed calls
                reason = refused
            if ref_ok[i] and not quality and (coh.get("error") or unjudged):   # a judge call failed: nothing to certify
                verdict, reason = "unverified", coh.get("error") or unjudged
            if not spec.judge:
                verdict, reason = "not_judged", "the answers were measured, not judged"
            elif not ref_ok[i]:
                reason = "a reference re-run of the original failed: " + next(r["error"] for r in ref if r.get("error"))
            decisive = [x["reason"] for x in rows if x["reason"] and x["kept"] == (verdict == "within")]
            timed = [r["latency_ms"] for r in cruns if r.get("latency_ms")]
            priced = [r["cost_usd"] for r in cruns if r.get("cost_usd") is not None]
            answers = Counter(x["category"] for x in rows) if spec.judge else {}
            cands.append({"label": cand.label, "model": cand.model, "settings": cand.settings or None,
                          "basis": "quality" if quality else "agreement",
                          "kept": kept, "of": len(cruns),
                          "answers": {k: answers.get(k, 0) for k in ANSWERS},
                          "fit_rate": round(kept / len(cruns), 3) if cruns and spec.judge else None,
                          "verdict": verdict, "reason": reason, "runs": rows,
                          "judge_reason": Counter(decisive).most_common(1)[0][0] if decisive else "",
                          "latency_ms": round(sum(timed) / len(timed)) if timed else None,
                          "cost_usd": round(sum(priced) / len(priced), 6) if priced else None})
        out.append({"id": it.id, "model": it.model,
                    "reference": {"agree": coh["agree"], "of": len(ref), "basis": "quality" if quality else "agreement",
                                  "acceptable": sum(1 for k, _, _ in ref_ok_q if k) if quality else None,
                                  "consistency": round(coh["agree"] / len(ref), 3) if coh["agree"] is not None and ref
                                  else None,
                                  "runs": [{**{k: r.get(k) for k in ("output", "model", "usage", "latency_ms",
                                                                      "cost_usd", "error", "recorded", "stop_reason",
                                                                      "degraded", "dropped")},
                                            "agrees": (n + 1) not in coh["divergent"],
                                            "acceptable": ref_ok_q[n][0] if quality else None,
                                            "reason": (ref_ok_q[n][1] if quality and ref_ok_q[n][0] is False else
                                                       coh["reasons"].get(n + 1, ""))} for n, r in enumerate(ref)]},
                    "candidates": cands, "spend_usd": round(spend, 6)})
    return out


def validate(item, spec, run=None):
    return validate_many([item], spec, run)[0]
