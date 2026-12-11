from .inspection import Segment, choose, integer, utility


def evaluate(query, records, policy, context):
    reel = query.get("reel")
    if not isinstance(reel, str) or not reel:
        raise ValueError("须指定原卷编号")
    now = integer(query.get("day"), "当日序号", 0, 100000)
    budget = integer(query.get("seconds"), "可用检查秒数", 1, 600)
    limit = integer(query.get("limit", 3), "最多切段数", 1, 6)
    candidates, bad = [], 0
    for record in records:
        if record.get("reel") != reel or record.get("state") != "pending":
            continue
        try:
            segment = Segment.parse(record)
            if segment.duration <= budget:
                candidates.append(segment)
        except (ValueError, KeyError, TypeError):
            bad += 1
    chosen, spent, score = choose(candidates, budget, limit, now, policy)
    items = [{"id": item.id, "reel": item.reel, "start_seconds": item.start,
              "inspection_seconds": item.duration, "mechanism": item.mechanism,
              "deadline_day": item.deadline, "risk_priority": utility(item, now, policy["urgency_window"])} for item in chosen]
    return {"items": items, "used_seconds": spent, "selection_utility": score,
            "mechanisms": sorted({item.mechanism for item in chosen}), "malformed_segments": bad}
