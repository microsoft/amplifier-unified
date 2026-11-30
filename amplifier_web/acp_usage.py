"""Map observed execution usage to the pinned ACP prompt response."""

from math import isfinite

from acp.schema import Cost, Usage, UsageUpdate


def observed_counts(usage):
    """Allow only measured token counts across the attachment boundary."""
    return {key: count for key, count in (usage or {}).items()
            if key in {"inputTokens", "outputTokens", "totalTokens", "grossTotalTokens",
                       "cacheReadTokens", "cacheWriteTokens", "reasoningTokens"}
            and type(count) is int and count >= 0}


def prompt_usage(calls):
    """Return a turn summary only when ACP's required counts are known."""
    calls = tuple(calls)
    if not calls:
        return None
    fields = {
        "input_tokens": "inputTokens",
        "output_tokens": "outputTokens",
        "total_tokens": "totalTokens",
        "cached_read_tokens": "cacheReadTokens",
        "cached_write_tokens": "cacheWriteTokens",
        "thought_tokens": "reasoningTokens",
    }
    totals = {}
    for field, source in fields.items():
        counts = [call.get(source) for call in calls]
        if all(type(count) is int and count >= 0 for count in counts):
            totals[field] = sum(counts)
    if not {"input_tokens", "output_tokens", "total_tokens"} <= totals.keys():
        return None
    return Usage(**totals)


def context_usage(update):
    """Select the public fields from a cumulative ACP usage update."""
    used, size = update.get("used"), update.get("size")
    if type(used) is not int or used < 0 or type(size) is not int or size <= 0:
        return None
    result = {"used": used, "size": size}
    cost = update.get("cost")
    if isinstance(cost, dict):
        amount, currency = cost.get("amount"), cost.get("currency")
        if (type(amount) in (int, float) and isfinite(amount) and amount >= 0
                and isinstance(currency, str) and len(currency) == 3
                and currency.isascii() and currency.isalpha() and currency.isupper()):
            result["cost"] = {"amount": amount, "currency": currency}
    return result


def response_usage(usage):
    """Serialize only the standardized token counters from a prompt result."""
    if usage is None:
        return None
    return usage.model_dump(by_alias=True, exclude_none=True, exclude={"field_meta"})


def usage_update(event, estimated_cost):
    """Project measured occupancy for one foreground provider request."""
    if (event.get("phase") not in {"completed", "error", "cancelled", "interrupted"}
            or event.get("label") != "Model call"):
        return None
    usage = event.get("usage") or {}
    # Core totals count this call only. Gross totals include the separate
    # cache-write bucket and already include cache reads and reasoning.
    counts = (usage.get("inputTokens"), usage.get("outputTokens"))
    if not all(type(count) is int and count >= 0 for count in counts):
        return None
    used = usage.get("grossTotalTokens")
    size = event.get("modelWindowTokens")
    if type(used) is not int or used < 0 or type(size) is not int or size <= 0:
        return None
    cost = None
    if type(estimated_cost) in (int, float) and isfinite(estimated_cost) and estimated_cost >= 0:
        cost = Cost(amount=estimated_cost, currency="USD")
    return UsageUpdate(used=used, size=size, cost=cost)
