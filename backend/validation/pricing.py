"""Dollar cost of one model call: measured tokens x the price (app/registry.exact_price).

cost_of    what the call was billed: cache reads and writes at their own prices. What an audit spent.
list_cost  the same tokens at list price, every input token at the input price: the figure models are COMPARED by.
           A cache hit depends on what else ran on the account just before (call order, the original's live traffic),
           not on the model, so it never moves a comparison.
"""


def _rates(model):
    """The four $/1M prices of `model`, cache ones defaulting to x0.1 (read) and x1.25 (write) of input; None when it
    has no price."""
    from app import registry
    p, _ = registry.exact_price(model)
    if not p:
        return None
    return {"input": p["input"], "output": p["output"], "cache_read": p.get("cache_read") or p["input"] * 0.1,
            "cache_write": p.get("cache_write") or p["input"] * 1.25}


def cost_of(model, usage):
    """`usage` is llm_client.usage's shape {input, output, cache_read, cache_write}. None when the model has no price."""
    r = _rates(model)
    if not r or not usage:
        return None
    return round(sum(usage.get(k, 0) * r[k] for k in ("input", "output", "cache_read", "cache_write")) / 1e6, 9)


def list_cost(model, input_tokens, output_tokens):
    """Tokens at list price: `input_tokens` is the whole prompt (cache included). None when there is no price or count."""
    r = _rates(model)
    if not r or input_tokens is None or output_tokens is None:
        return None
    return round((input_tokens * r["input"] + output_tokens * r["output"]) / 1e6, 9)
