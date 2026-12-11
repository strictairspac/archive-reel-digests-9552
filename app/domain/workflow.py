from .inspection import Segment, integer


def apply(command, payload, records, policy, context):
    index = {row["id"]: row for row in records}
    code = payload.get("segment")
    if not isinstance(code, str) or code not in index:
        raise ValueError("原卷切段不存在")
    row = index[code]
    segment = Segment.parse(row)
    revision = integer(payload.get("revision"), "记录版次", 1, 100000)
    if revision != row["revision"]:
        raise ValueError("原卷记录已变化")
    if command == "confirm_inspection":
        if row["state"] != "pending" or payload.get("finding") not in {"stable", "needs_conservation"}:
            raise ValueError("须核实未检查段与实际损伤结果")
        checked_day = integer(payload.get("day"), "完成日", 0, 100000)
        note = payload.get("note")
        if not isinstance(note, str) or len(note.strip()) < 3:
            raise ValueError("检查结果须附现场记录")
        updated = {**row, "state": "checked", "finding": payload["finding"], "checked_day": checked_day,
                   "note": note, "revision": revision + 1}
        return {"changes": [updated], "response": {"id": code, "state": "checked", "late": checked_day > segment.deadline}}
    if command == "reprioritize_segment":
        if row["state"] != "pending":
            raise ValueError("已检查段不得直接改排")
        risk = integer(payload.get("splice_risk"), "接片风险", 0, 100)
        deadline = integer(payload.get("deadline"), "期限", 0, 100000)
        return {"changes": [{**row, "splice_risk": risk, "deadline": deadline, "revision": revision + 1}],
                "response": {"id": code, "revision": revision + 1}}
    raise ValueError("未知原卷检查操作")
