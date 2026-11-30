"""The one comparison of a candidate with the original: on the SAME requests only.

Averaging each side over whatever requests it has a figure for compares different requests: a request the original
has no price for drops out of its side only, and a candidate that is dearer on every request can show as cheaper.
"""
from statistics import mean, median

MIN_COVERAGE = 0.9          # below this share of requests with the figure on both sides, no percentage is given
# per-request figures compared; latency by its median (one slow call shouldn't move it), the rest by their mean
MEASURES = {"cost": mean, "latency": median, "input_tokens": mean, "output_tokens": mean, "output_chars": mean}


def compare(pairs, stat=mean):
    """pairs: [(candidate figure, original figure)], one per request, None where that side has none ->
    {requests, compared, candidate, original, pct, note}. The two figures are over the compared requests only; `pct`
    is None, with a note saying why, when under MIN_COVERAGE of the requests could be compared or the original's
    figure is zero."""
    both = [(c, o) for c, o in pairs if c is not None and o is not None]
    out = {"requests": len(pairs), "compared": len(both), "candidate": None, "original": None, "pct": None, "note": None}
    if not both:
        out["note"] = "no request has this figure on both sides" if pairs else None
        return out
    c, o = stat([x for x, _ in both]), stat([y for _, y in both])
    out["candidate"], out["original"] = round(float(c), 9), round(float(o), 9)
    if len(both) < MIN_COVERAGE * len(pairs):
        out["note"] = "only %d of %d requests have this figure on both sides" % (len(both), len(pairs))
    elif o <= 0:
        out["note"] = "the original's figure is zero"
    else:
        out["pct"] = round((c - o) / o * 100)
    return out
