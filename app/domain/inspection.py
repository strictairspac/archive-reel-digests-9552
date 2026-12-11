from dataclasses import dataclass


def integer(value, field, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{field}超出整数范围")
    return value


@dataclass(frozen=True)
class Segment:
    id: str
    reel: str
    start: int
    duration: int
    deadline: int
    splice_risk: int
    mechanism: str

    @classmethod
    def parse(cls, row):
        mechanism = row["mechanism"]
        if mechanism not in {"splice", "shrinkage", "perforation", "emulsion"}:
            raise ValueError("损伤类别无效")
        return cls(row["id"], row["reel"], integer(row["start"], "起始秒", 0, 100000),
                   integer(row["duration"], "检查秒数", 1, 3600), integer(row["deadline"], "检查期限", 0, 100000),
                   integer(row["splice_risk"], "接片风险", 0, 100), mechanism)


def utility(segment, now, urgency_window):
    due = max(0, urgency_window - max(0, segment.deadline - now))
    return segment.splice_risk * 10 + due * 3


def choose(segments, budget, limit, now, policy):
    # Bounded 0/1 knapsack: each damage mechanism is a bit, so a new one earns a first-use bonus.
    mechanisms = {"splice": 1, "shrinkage": 2, "perforation": 4, "emulsion": 8}
    states = {(0, 0, 0): (0, ())}
    by_id = {segment.id: segment for segment in segments}
    for segment in sorted(segments, key=lambda entry: entry.id):
        for (spent, count, used), (score, sequence) in list(states.items()):
            cost = spent + segment.duration
            if cost > budget or count == limit:
                continue
            flag = mechanisms[segment.mechanism]
            gain = utility(segment, now, policy["urgency_window"])
            if not used & flag:
                gain += policy["diversity_bonus"]
            key = (cost, count + 1, used | flag)
            proposal = (score + gain, sequence + (segment.id,))
            previous = states.get(key)
            if previous is None or proposal[0] > previous[0] or proposal[0] == previous[0] and proposal[1] < previous[1]:
                states[key] = proposal
    (spent, _, _), (score, ids) = min(states.items(), key=lambda pair: (-pair[1][0], pair[0][0], pair[1][1]))
    selected = sorted((by_id[key] for key in ids), key=lambda item: (-utility(item, now, policy["urgency_window"]), item.deadline, item.id))
    return selected, spent, score
