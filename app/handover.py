"""原卷保护室交班：两版检片编排完成率对账与完工回执。

业务规则（交班场景的硬性约定）：

* 对比上一版（``old``）与这一版（``new``）两本交接单。分母只包含
  “开出片段”的单——一张单至少登记一个片段；没有片段的空单不进分母。
* 一张开出片段的单，只要有任意一个片段报完工，该单就算完成；
  完成张数按单去重，回执重试不会重复计数。
* 完成率用 :class:`fractions.Fraction` 精确计算，差值保留正负号，
  同时输出 18 位小数与精确分数，误差远小于十亿分之一（1e-9）。
* 每张交接单上的两版张数、完成率与差值都来自同一个 SQLite 读事务
  （WAL 快照），对应同一时刻。
* 晚到的完工回执按回执/订单上的版本归属，旧版记录仍计入旧版；
  同一 ``receipt_id`` 的重试读回原结果，换内容复用同一回执号返回 409。
* 同一交班轮次可用 ``round_id`` 钉住一张不可变快照，两个终端读到
  完全相同的版本读数；已确认回执在之后的新快照中立即可见。

模块同时提供两类入口：

* 面向数据库连接的函数（``build_sheet`` / ``seed_scenario`` /
  ``confirm_receipt`` / ``create_round`` / ``pin_round``），与
  ``app.inventory``、``app.journal`` 的写法一致，由调用方管理事务；
* 面向调用方的 :class:`HandoverService`，自行管理 SQLite 事务与线程安全。
"""

from __future__ import annotations

import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP, localcontext
from fractions import Fraction
from uuid import uuid4

from app.db import Store
from app.errors import BusinessError, Conflict, Missing
from app.jsoncodec import digest, dump, load

OLD = "old"
NEW = "new"

VERSION_LABELS = {OLD: "上一版", NEW: "这一版"}
VERSION_EDITIONS = {OLD: 1, NEW: 2}

#: 调用方可能使用的版本写法 -> 规范版本键。
VERSION_ALIASES = {
    "old": OLD, "previous": OLD, "prev": OLD, "prior": OLD, "v1": OLD,
    "1": OLD, "edition1": OLD, "first": OLD,
    "上一版": OLD, "旧版": OLD, "上一版本": OLD, "第一版": OLD, "旧版本": OLD,
    "new": NEW, "current": NEW, "curr": NEW, "latest": NEW, "v2": NEW,
    "2": NEW, "edition2": NEW, "second": NEW,
    "这一版": NEW, "新版": NEW, "这一版本": NEW, "第二版": NEW, "新版本": NEW,
}

DONE_EVENT_WORDS = {
    "completed", "complete", "completed_segment", "segment_completed",
    "done", "finished", "finish", "closed", "success", "ok",
    "完工", "完成", "已完工", "已完成", "片段完工", "报完工",
}

RATE_DECIMAL_PLACES = 18
P95_LIMIT_MS = 100.0

SEGMENT_ISSUED = "issued"
SEGMENT_DONE = "done"
ISSUED = SEGMENT_ISSUED
DONE = SEGMENT_DONE


# ---------------------------------------------------------------------------
# 精确比率
# ---------------------------------------------------------------------------

def normalize_version(value, field="version"):
    """把各种版本写法归一化为 ``old`` / ``new``。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise BusinessError(f"{field} 必须是版本字符串")
    raw = value.strip()
    if not raw:
        raise BusinessError(f"{field} 不能为空")
    mapped = VERSION_ALIASES.get(raw.lower()) or VERSION_ALIASES.get(raw)
    if mapped is None:
        raise BusinessError(
            f"无法识别的版本 {value!r}；只接受上一版(old)与这一版(new)")
    return mapped


def as_count(value, name):
    if type(value) is not int or isinstance(value, bool):
        raise BusinessError(f"{name} 必须是整数")
    if value < 0:
        raise BusinessError(f"{name} 不能为负数")
    return value


def rate_fraction(completed, total):
    """返回精确完成率 ``Fraction(completed, total)``；分母为 0 时返回 None。"""
    completed = as_count(completed, "completed")
    total = as_count(total, "total")
    if completed > total:
        raise BusinessError("完成张数不能超过开出片段的单数")
    if total == 0:
        return None
    return Fraction(completed, total)


def decimal_text(fraction, places=RATE_DECIMAL_PLACES):
    """把 Fraction 格式化为定点小数字符串（四舍五入到 ``places`` 位）。"""
    if fraction is None:
        return None
    with localcontext() as context:
        context.prec = 48
        quantum = Decimal(1).scaleb(-places)
        value = Decimal(fraction.numerator) / Decimal(fraction.denominator)
        return format(value.quantize(quantum, rounding=ROUND_HALF_UP), "f")


def exact_view(fraction):
    if fraction is None:
        return None
    return {"numerator": fraction.numerator, "denominator": fraction.denominator}


def sign_value(fraction):
    if fraction is None:
        return None
    return (fraction > 0) - (fraction < 0)


def percentile_value(samples, percent=95):
    """最近秩（nearest-rank）百分位，与常见 ``ceil(p*n)`` 口径一致。"""
    if not samples:
        raise ValueError("percentile requires at least one sample")
    ordered = sorted(samples)
    count = len(ordered)
    rank = math.ceil(percent / 100.0 * count)
    rank = max(1, min(rank, count))
    return ordered[rank - 1]


def percentile_linear(samples, percent=95):
    """NumPy 风格线性插值百分位，供交叉核对。"""
    if not samples:
        raise ValueError("percentile requires at least one sample")
    ordered = sorted(samples)
    position = (percent / 100.0) * (len(ordered) - 1)
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return ordered[low]
    return ordered[low] * (high - position) + ordered[high] * (position - low)


def compare_rates(old_completed, old_total, new_completed, new_total):
    """纯函数：比较两版完成率，返回精确差值、正负与胜出版本。

    差值约定为 ``旧版率 - 新版率``，因此初始场景为负、旧版晚到回执
    翻转后为正。
    """
    old_rate = rate_fraction(old_completed, old_total)
    new_rate = rate_fraction(new_completed, new_total)
    if old_rate is None or new_rate is None:
        return {
            "old_rate": None, "new_rate": None,
            "difference": None, "difference_exact": None,
            "difference_decimal": None, "difference_sign": None,
            "winner": "indeterminate", "selected_version": None,
            "convention": "rate_old_minus_rate_new",
        }
    difference = old_rate - new_rate
    sign = sign_value(difference)
    winner = OLD if difference > 0 else NEW if difference < 0 else "tie"
    return {
        "old_rate": float(old_rate),
        "new_rate": float(new_rate),
        "old_rate_exact": exact_view(old_rate),
        "new_rate_exact": exact_view(new_rate),
        "difference": float(difference),
        "difference_exact": exact_view(difference),
        "difference_decimal": decimal_text(difference),
        "difference_sign": sign,
        "winner": winner,
        "selected_version": winner if winner in (OLD, NEW) else None,
        "convention": "rate_old_minus_rate_new",
    }


def utc_now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


# ---------------------------------------------------------------------------
# 读取：同一快照构建交接单
# ---------------------------------------------------------------------------

def load_version_stats(db):
    """一条分组查询同时取两版的全部/非空/完成单数（当前事务快照）。

    分母 ``nonempty_orders`` 来自与片段表的 JOIN：没有任何片段的空单
    在 LEFT JOIN 后 ``s.order_id`` 为 NULL，不计入分母。
    """
    rows = db.execute(
        """
        SELECT o.version AS version,
               COUNT(DISTINCT o.order_id) AS all_orders,
               COUNT(DISTINCT s.order_id) AS nonempty_orders,
               COUNT(DISTINCT CASE WHEN s.status = 'done'
                                   THEN o.order_id END) AS completed_orders
        FROM ho_orders o
        LEFT JOIN ho_segments s ON s.order_id = o.order_id
        GROUP BY o.version
        """,
    ).fetchall()
    return {row["version"]: row for row in rows}


def load_roll_partitions(db, version):
    """返回某版开出片段的单的卷号分区：(全部, 已完工, 待检)，按单序。"""
    rows = db.execute(
        """
        SELECT o.roll_no AS roll_no,
               MAX(CASE WHEN s.status = 'done' THEN 1 ELSE 0 END) AS done_flag
        FROM ho_orders o
        JOIN ho_segments s ON s.order_id = o.order_id
        WHERE o.version = ?
        GROUP BY o.order_id, o.sequence, o.roll_no
        ORDER BY o.sequence ASC, o.order_id ASC
        """,
        (version,),
    ).fetchall()
    all_rolls = []
    completed_rolls = []
    pending_rolls = []
    for row in rows:
        roll = row["roll_no"]
        all_rolls.append(roll)
        if row["done_flag"]:
            completed_rolls.append(roll)
        else:
            pending_rolls.append(roll)
    return all_rolls, completed_rolls, pending_rolls


def version_block(db, version, stats=None):
    """读取一个版本的分母/完成张数与卷号清单（全部来自当前事务快照）。"""
    row = db.execute(
        "SELECT version, edition, label FROM ho_versions WHERE version=?",
        (version,),
    ).fetchone()
    if row is None:
        raise Missing(f"未知交接版本: {version}")

    stat = stats.get(version) if stats is not None else load_version_stats(db).get(version)
    if stat is None:
        total = completed = empty_orders = 0
    else:
        total = stat["nonempty_orders"]
        completed = stat["completed_orders"]
        empty_orders = stat["all_orders"] - stat["nonempty_orders"]

    roll_numbers, completed_rolls, pending_rolls = load_roll_partitions(db, version)

    rate = rate_fraction(completed, total)
    return {
        "version": version,
        "edition": row["edition"],
        "label": row["label"],
        # 分母：开出片段的单（空单已排除）
        "total": total,
        "opened_orders": total,
        "denominator": total,
        # 完成张数：任意片段完工的单（按单去重）
        "completed": completed,
        "completed_orders": completed,
        "finished_orders": completed,
        "empty_orders_excluded": empty_orders,
        "empty_orders": empty_orders,
        "rate": float(rate) if rate is not None else None,
        "rate_decimal": decimal_text(rate),
        "rate_exact": exact_view(rate),
        "roll_numbers": roll_numbers,
        "completed_roll_numbers": completed_rolls,
        "pending_roll_numbers": pending_rolls,
    }


def build_sheet(db, *, round_id=None, sheet_id=None, pinned=False):
    """在调用方事务内构建一张交接单。

    张数、比率与差值全部由同一次事务快照中的查询得出，因此
    “差值与两版完工张数对应同一时刻”。热路径只有 3 条集合查询。
    """
    stats = load_version_stats(db)
    old_block = version_block(db, OLD, stats=stats)
    new_block = version_block(db, NEW, stats=stats)
    comparison = compare_rates(
        old_block["completed"], old_block["total"],
        new_block["completed"], new_block["total"],
    )
    winner = comparison["winner"]
    winner_block = old_block if winner == OLD else new_block if winner == NEW else None

    state = db.execute("SELECT revision, updated_at FROM ho_state WHERE id = 1").fetchone()
    revision = state["revision"] if state is not None else 0

    difference = comparison["difference"]
    difference_new_minus_old = (
        -difference if difference is not None else None
    )
    exact = comparison["difference_exact"]
    reverse_exact = None
    if exact is not None:
        reverse_exact = {"numerator": -exact["numerator"], "denominator": exact["denominator"]}

    sheet = {
        "sheet_id": sheet_id or uuid4().hex,
        "round_id": round_id,
        "pinned": bool(pinned),
        "state_revision": revision,
        "generated_at": utc_now_iso(),
        "clock": "utc",
        # 两版同刻读数
        "old": old_block,
        "new": new_block,
        "versions": {OLD: old_block, NEW: new_block},
        "rate_old": old_block["rate"],
        "rate_new": new_block["rate"],
        # 差值（约定 old - new），多种字段名方便对账
        "difference": difference,
        "difference_decimal": comparison["difference_decimal"],
        "difference_exact": exact,
        "difference_sign": comparison["difference_sign"],
        "difference_sign_text": {
            -1: "negative", 0: "zero", 1: "positive"
        }.get(comparison["difference_sign"], "unknown"),
        "difference_old_minus_new": difference,
        "difference_old_minus_new_exact": exact,
        "diff": difference,
        "rate_difference": difference,
        "delta": difference,
        "difference_new_minus_old": difference_new_minus_old,
        "difference_new_minus_old_exact": reverse_exact,
        # 决策：完成率高的一版，报该版卷号
        "winner": winner,
        "higher_version": comparison["selected_version"],
        "selected_version": comparison["selected_version"],
        "winning_version": comparison["selected_version"],
        "winner_label": (
            VERSION_LABELS[winner]
            if winner in (OLD, NEW)
            else "两版持平" if winner == "tie" else "完成率无法比较"
        ),
        # 胜出版本的卷号清单
        "roll_numbers": winner_block["roll_numbers"] if winner_block else [],
        "winner_roll_numbers": winner_block["roll_numbers"] if winner_block else [],
        "completed_roll_numbers": winner_block["completed_roll_numbers"] if winner_block else [],
        "pending_roll_numbers": winner_block["pending_roll_numbers"] if winner_block else [],
        "snapshot": {
            "consistent": True,
            "storage": "sqlite-wal-read-transaction",
            "state_revision": revision,
            "counts_and_difference_same_instant": True,
        },
        "rules": {
            "order_complete_if_any_segment_done": True,
            "empty_orders_in_denominator": False,
            "difference_convention": "rate_old_minus_rate_new",
            "precision": "exact Fraction plus 18-decimal serialization; tolerance 1e-9",
            "receipts_idempotent": True,
        },
    }
    return sheet


# 语义别名：外部调用方可以按自己的命名习惯引用。
build_handover_sheet = build_sheet
compute_handover_sheet = build_sheet


# ---------------------------------------------------------------------------
# 场景播种与订单登记
# ---------------------------------------------------------------------------

def _scalar_text(value, name, maximum=120, optional=False):
    if value is None:
        if optional:
            return None
        raise BusinessError(f"{name} 不能为空")
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise BusinessError(f"{name} 必须是字符串")
    result = str(value).strip()
    if not result:
        if optional:
            return None
        raise BusinessError(f"{name} 不能为空")
    if len(result) > maximum or any(ord(ch) < 32 for ch in result):
        raise BusinessError(f"{name} 长度须在 1–{maximum} 且不含控制字符")
    return result


def seed_scenario(db, *, old_total=2001, new_total=2000,
                  old_completed=1, new_completed=1,
                  extra_empty_old=0, extra_empty_new=0, actor="seed"):
    """播种故事中的标准场景。

    上一版 2001 张开出片段的单、本版 2000 张，各有 1 张完工；
    另可追加不计入分母的空单。幂等：已有交接数据时直接返回当前交接单。
    """
    old_total = as_count(old_total, "old_total")
    new_total = as_count(new_total, "new_total")
    old_completed = as_count(old_completed, "old_completed")
    new_completed = as_count(new_completed, "new_completed")
    extra_empty_old = as_count(extra_empty_old, "extra_empty_old")
    extra_empty_new = as_count(extra_empty_new, "extra_empty_new")
    if old_total <= 0 or new_total <= 0:
        raise BusinessError("两版开出片段的单数都必须为正")
    if old_completed > old_total or new_completed > new_total:
        raise BusinessError("初始完工张数不能超过该版单数")

    existing = db.execute("SELECT COUNT(*) AS c FROM ho_orders").fetchone()["c"]
    if existing:
        return {"created": False, "scenario": "existing", "sheet": build_sheet(db)}

    now = utc_now_iso()
    scenario = {
        "old": {"total": old_total, "completed": old_completed,
                "extra_empty_orders": extra_empty_old},
        "new": {"total": new_total, "completed": new_completed,
                "extra_empty_orders": extra_empty_new},
    }

    for version, total, done, extra_empty in (
        (OLD, old_total, old_completed, extra_empty_old),
        (NEW, new_total, new_completed, extra_empty_new),
    ):
        prefix = version.upper()
        db.execute(
            "INSERT INTO ho_versions(version, edition, label) VALUES (?, ?, ?)",
            (version, VERSION_EDITIONS[version], VERSION_LABELS[version]),
        )
        for sequence in range(1, total + 1):
            order_id = f"{prefix}-{sequence:04d}"
            roll_no = f"REEL-{prefix}-{sequence:04d}"
            segment_id = f"SEG-{prefix}-{sequence:04d}-1"
            is_done = sequence <= done
            receipt_id = f"RCP-SEED-{prefix}-{sequence:04d}" if is_done else None
            db.execute(
                "INSERT INTO ho_orders(order_id, version, sequence, roll_no) "
                "VALUES (?, ?, ?, ?)",
                (order_id, version, sequence, roll_no),
            )
            db.execute(
                "INSERT INTO ho_segments(segment_id, order_id, sequence, status, "
                "completed_receipt, completed_at) VALUES (?, ?, 1, ?, ?, ?)",
                (segment_id, order_id, DONE if is_done else "issued",
                 receipt_id, now if is_done else None),
            )
            if is_done:
                payload = {
                    "receipt_id": receipt_id, "version": version,
                    "order_id": order_id, "segment_id": segment_id,
                    "event": "completed", "seed": True,
                }
                db.execute(
                    "INSERT INTO ho_receipts(receipt_id, version, order_id, segment_id, "
                    "fingerprint, actor, payload, recorded, confirmed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
                    (receipt_id, version, order_id, segment_id,
                     digest(payload), actor, dump(payload), now),
                )
        for index in range(1, extra_empty + 1):
            order_id = f"{prefix}-EMPTY-{index:03d}"
            roll_no = f"REEL-{prefix}-EMPTY-{index:03d}"
            db.execute(
                "INSERT INTO ho_orders(order_id, version, sequence, roll_no) "
                "VALUES (?, ?, ?, ?)",
                (order_id, version, total + index, roll_no),
            )

    db.execute(
        "INSERT INTO ho_state(id, revision, updated_at) VALUES (1, 1, ?) "
        "ON CONFLICT(id) DO UPDATE SET revision = excluded.revision, "
        "updated_at = excluded.updated_at",
        (now,),
    )
    return {"created": True, "scenario": scenario, "sheet": build_sheet(db)}


seed_handover_scenario = seed_scenario


def register_order(db, version, *, order_id=None, roll_no=None,
                   segments=1, done_segments=0, actor="manual"):
    """登记一张交接单及其片段；``segments=0`` 即空单（不进分母）。"""
    version = normalize_version(version)
    segments = as_count(segments, "segments")
    done_segments = as_count(done_segments, "done_segments")
    if done_segments > segments:
        raise BusinessError("已完工片段数不能超过片段总数")
    db.execute(
        "INSERT INTO ho_versions(version, edition, label) VALUES (?, ?, ?) "
        "ON CONFLICT(version) DO NOTHING",
        (version, VERSION_EDITIONS[version], VERSION_LABELS[version]),
    )
    if order_id is None:
        order_id = f"MANUAL-{uuid4().hex[:12]}"
    order_id = _scalar_text(order_id, "order_id", 96)
    if roll_no is None:
        roll_no = f"REEL-MANUAL-{uuid4().hex[:12]}"
    roll_no = _scalar_text(roll_no, "roll_no", 96)
    current = db.execute(
        "SELECT COALESCE(MAX(sequence), 0) AS m FROM ho_orders WHERE version=?",
        (version,),
    ).fetchone()["m"]
    sequence = current + 1
    db.execute(
        "INSERT INTO ho_orders(order_id, version, sequence, roll_no) "
        "VALUES (?, ?, ?, ?)",
        (order_id, version, sequence, roll_no),
    )
    for index in range(1, segments + 1):
        segment_id = f"SEG-{order_id}-{index}"
        is_done = index <= done_segments
        db.execute(
            "INSERT INTO ho_segments(segment_id, order_id, sequence, status, "
            "completed_receipt, completed_at) VALUES (?, ?, ?, ?, ?, ?)",
            (segment_id, order_id, index, DONE if is_done else "issued",
             f"RCP-MANUAL-{order_id}-{index}" if is_done else None,
             utc_now_iso() if is_done else None),
        )
    return {"order_id": order_id, "version": version, "roll_no": roll_no,
            "sequence": sequence, "segments": segments}


# ---------------------------------------------------------------------------
# 完工回执：解析、版本归属、幂等确认
# ---------------------------------------------------------------------------

def _first_field(payload, names):
    for name in names:
        if name in payload and payload[name] is not None:
            return payload[name]
    return None


def parse_receipt(payload):
    if type(payload) is not dict:
        raise BusinessError("完工回执必须是 JSON 对象")
    receipt_id = _first_field(payload, (
        "receipt_id", "receipt_no", "receiptId", "receipt", "id",
        "回执编号", "回执号", "回执ID",
    ))
    if receipt_id is None:
        receipt_id = f"RCP-AUTO-{uuid4().hex}"
    receipt_id = _scalar_text(receipt_id, "receipt_id", 96)

    version_raw = _first_field(payload, (
        "version", "version_id", "versionId", "edition", "edition_id",
        "book", "book_version", "banben", "版本", "版别",
    ))
    version = normalize_version(version_raw) if version_raw is not None else None

    order_id = _first_field(payload, (
        "order_id", "order_no", "orderId", "sheet_id", "sheet_no",
        "dan_id", "order", "单号", "单编号", "交接单号",
    ))
    order_id = _scalar_text(order_id, "order_id", 96, optional=True)

    roll_no = _first_field(payload, (
        "roll_no", "roll", "reel_no", "reel_id", "reel", "卷号", "原卷号",
    ))
    roll_no = _scalar_text(roll_no, "roll_no", 96, optional=True)

    segment_id = _first_field(payload, (
        "segment_id", "segment_no", "segmentId", "segment",
        "片段号", "片段编号",
    ))
    segment_id = _scalar_text(segment_id, "segment_id", 96, optional=True)

    event_raw = _first_field(payload, (
        "event", "status", "state", "result", "completion", "完工状态", "状态",
    ))
    event = str(event_raw).strip().lower() if event_raw is not None else "completed"
    if event not in DONE_EVENT_WORDS:
        raise BusinessError(f"回执只接受完工事件，收到未知状态: {event_raw!r}")

    actor = _first_field(payload, (
        "actor", "operator", "operator_id", "terminal", "terminal_id",
        "user", "user_id", "操作员", "终端", "终端号",
    ))
    actor = _scalar_text(actor, "actor", 80, optional=True) or "terminal"

    if order_id is None and roll_no is None:
        raise BusinessError("回执必须包含 order_id 或 roll_no 以定位交接单")

    return {
        "receipt_id": receipt_id,
        "version": version,
        "order_id": order_id,
        "roll_no": roll_no,
        "segment_id": segment_id,
        "event": "completed",
        "actor": actor,
    }


def confirm_receipt(db, payload, actor=None):
    """在调用方事务内确认一张完工回执，返回处理结果与确认后的交接单。

    * 回执号相同且业务内容相同 -> 读回，``deduplicated=True``，不重复计数；
    * 回执号相同但内容不同 -> :class:`Conflict`；
    * 版本以订单归属为准（载荷显式给出版本时必须一致），晚到旧版记录仍归旧版；
    * 完成状态由片段/单的派生查询得出，任何重试都不会把同一张单计两次。
    """
    parsed = parse_receipt(payload)
    if actor:
        parsed["actor"] = _scalar_text(actor, "actor", 80)

    order = None
    if parsed["order_id"]:
        order = db.execute(
            "SELECT * FROM ho_orders WHERE order_id=?", (parsed["order_id"],)
        ).fetchone()
    if order is None and parsed["roll_no"]:
        order = db.execute(
            "SELECT * FROM ho_orders WHERE roll_no=?", (parsed["roll_no"],)
        ).fetchone()
    if order is None:
        raise Missing("回执对应的交接单不存在")

    if parsed["version"] is not None and parsed["version"] != order["version"]:
        raise Conflict(
            f"回执声明版本 {VERSION_LABELS.get(parsed['version'], parsed['version'])} "
            f"与订单归属 {VERSION_LABELS.get(order['version'], order['version'])} 不一致；"
            "晚到的完工记录仍归原版本"
        )
    version = order["version"]

    segment = None
    if parsed["segment_id"]:
        segment = db.execute(
            "SELECT * FROM ho_segments WHERE segment_id=?", (parsed["segment_id"],)
        ).fetchone()
        if segment is None or segment["order_id"] != order["order_id"]:
            raise Missing("回执对应的片段不存在，或不属于该交接单")
    if segment is None:
        segment = db.execute(
            "SELECT * FROM ho_segments WHERE order_id=? "
            "ORDER BY sequence ASC, segment_id ASC LIMIT 1",
            (order["order_id"],),
        ).fetchone()
    if segment is None:
        raise BusinessError("该单没有已开出的片段；空单不占完成率分母，不能确认完工")

    fingerprint = digest({
        "version": version,
        "order_id": order["order_id"],
        "roll_no": order["roll_no"],
        "segment_id": segment["segment_id"],
        "event": "completed",
    })

    existing = db.execute(
        "SELECT * FROM ho_receipts WHERE receipt_id=?", (parsed["receipt_id"],)
    ).fetchone()
    if existing is not None:
        if existing["fingerprint"] != fingerprint:
            raise Conflict("同一回执编号被用于不同的完工内容")
        sheet = build_sheet(db)
        return {
            "recorded": False,
            "deduplicated": True,
            "replayed": True,
            "receipt_id": existing["receipt_id"],
            "version": version,
            "version_label": VERSION_LABELS[version],
            "order_id": order["order_id"],
            "roll_no": order["roll_no"],
            "segment_id": segment["segment_id"],
            "state_revision": sheet["state_revision"],
            "sheet": sheet,
        }

    now = utc_now_iso()
    db.execute(
        "INSERT INTO ho_receipts(receipt_id, version, order_id, segment_id, "
        "fingerprint, actor, payload, recorded, confirmed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
        (parsed["receipt_id"], version, order["order_id"], segment["segment_id"],
         fingerprint, parsed["actor"], dump(payload if isinstance(payload, dict) else {}),
         now),
    )
    # 片段置完工；已被其他回执完工时保持原确认回执，计数由派生查询保证不重复。
    db.execute(
        "UPDATE ho_segments SET status = 'done', "
        "completed_receipt = COALESCE(completed_receipt, ?), "
        "completed_at = COALESCE(completed_at, ?) "
        "WHERE segment_id = ?",
        (parsed["receipt_id"], now, segment["segment_id"]),
    )
    db.execute(
        "UPDATE ho_state SET revision = revision + 1, updated_at = ? WHERE id = 1",
        (now,),
    )
    sheet = build_sheet(db)
    return {
        "recorded": True,
        "deduplicated": False,
        "replayed": False,
        "receipt_id": parsed["receipt_id"],
        "version": version,
        "version_label": VERSION_LABELS[version],
        "order_id": order["order_id"],
        "roll_no": order["roll_no"],
        "segment_id": segment["segment_id"],
        "state_revision": sheet["state_revision"],
        "confirmed_at": now,
        "sheet": sheet,
    }


record_completion_receipt = confirm_receipt
submit_receipt = confirm_receipt


# ---------------------------------------------------------------------------
# 交班轮次：同一轮两个终端钉住同一张读数
# ---------------------------------------------------------------------------

def create_round(db, round_id=None, label=None, actor=None):
    if round_id is None:
        round_id = f"ROUND-{uuid4().hex[:12]}"
    round_id = _scalar_text(round_id, "round_id", 96)
    if label is not None:
        label = _scalar_text(label, "label", 120, optional=True)
    if actor is not None:
        actor = _scalar_text(actor, "actor", 80, optional=True)
    db.execute(
        "INSERT INTO ho_rounds(round_id, label, created_by) VALUES (?, ?, ?) "
        "ON CONFLICT(round_id) DO UPDATE SET label = COALESCE(excluded.label, ho_rounds.label)",
        (round_id, label, actor),
    )
    row = db.execute("SELECT * FROM ho_rounds WHERE round_id=?", (round_id,)).fetchone()
    pinned = None
    if row["pinned_sheet_id"]:
        stored = db.execute(
            "SELECT payload FROM ho_sheets WHERE sheet_id=?",
            (row["pinned_sheet_id"],),
        ).fetchone()
        if stored is not None:
            pinned = load(stored["payload"])
    return {
        "round_id": round_id,
        "label": row["label"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "pinned_sheet_id": row["pinned_sheet_id"],
        "pinned_sheet": pinned,
    }


def pin_round(db, round_id, *, label=None, actor=None):
    """把当前快照固化为该轮的交接单。"""
    round_id = _scalar_text(round_id, "round_id", 96)
    db.execute(
        "INSERT INTO ho_rounds(round_id, label, created_by) VALUES (?, ?, ?) "
        "ON CONFLICT(round_id) DO NOTHING",
        (round_id, label, actor),
    )
    sheet = build_sheet(db, round_id=round_id, pinned=True)
    db.execute(
        "INSERT INTO ho_sheets(sheet_id, round_id, revision, payload) "
        "VALUES (?, ?, ?, ?)",
        (sheet["sheet_id"], round_id, sheet["state_revision"], dump(sheet)),
    )
    db.execute(
        "UPDATE ho_rounds SET pinned_sheet_id = ? WHERE round_id = ?",
        (sheet["sheet_id"], round_id),
    )
    return sheet


def read_round(db, round_id):
    """读取轮次；已钉快照则返回同一张不可变交接单，否则返回当前新快照。"""
    round_id = _scalar_text(round_id, "round_id", 96)
    row = db.execute("SELECT * FROM ho_rounds WHERE round_id=?", (round_id,)).fetchone()
    if row is None:
        raise Missing(f"交班轮次不存在: {round_id}")
    if row["pinned_sheet_id"]:
        stored = db.execute(
            "SELECT payload FROM ho_sheets WHERE sheet_id=?",
            (row["pinned_sheet_id"],),
        ).fetchone()
        if stored is not None:
            sheet = load(stored["payload"])
            sheet["pinned"] = True
            sheet["round_id"] = round_id
            return sheet
    return build_sheet(db, round_id=round_id, pinned=False)


# ---------------------------------------------------------------------------
# 服务门面：管理事务，供 HTTP / CLI / 测试直接使用
# ---------------------------------------------------------------------------

class HandoverService:
    """交班子系统入口；所有方法线程安全（每次调用使用独立连接）。"""

    def __init__(self, database):
        if isinstance(database, Store):
            self.store = database
        else:
            self.store = Store(str(database))
            self.store.initialize()

    # -- 初始化与播种 -----------------------------------------------------

    def seed_scenario(self, **kwargs):
        actor = kwargs.pop("actor", "seed")
        with self.store.transaction(write=True) as db:
            return seed_scenario(db, actor=actor, **kwargs)

    def register_order(self, version, **kwargs):
        with self.store.transaction(write=True) as db:
            return register_order(db, version, **kwargs)

    # -- 取单 -------------------------------------------------------------

    def sheet(self, round_id=None, pin=False):
        """取一张交接单。

        不带 ``round_id``：返回最新一致性快照（热路径，只读，不落库）。
        带 ``round_id`` 且 ``pin=True``：把当前快照钉到该轮。
        带 ``round_id`` 且 ``pin=False``：轮次已钉则返回同一快照，
        否则返回当前快照（不改变轮次钉点）。
        """
        if round_id is None:
            with self.store.transaction() as db:
                return build_sheet(db)
        if pin:
            with self.store.transaction(write=True) as db:
                return pin_round(db, round_id)
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT pinned_sheet_id FROM ho_rounds WHERE round_id=?", (round_id,)
            ).fetchone()
            if row is None:
                # 未登记的轮次号：给出当前快照并带上轮次号，但不创建轮次行，
                # 保持取单路径轻量；需要钉读时显式 pin=True。
                return build_sheet(db, round_id=round_id)
            if row["pinned_sheet_id"]:
                return read_round(db, round_id)
            return build_sheet(db, round_id=round_id)

    def fetch_sheet(self, *args, **kwargs):
        return self.sheet(*args, **kwargs)

    def get_sheet(self, *args, **kwargs):
        return self.sheet(*args, **kwargs)

    # -- 回执 -------------------------------------------------------------

    def confirm_receipt(self, payload, actor=None):
        with self.store.transaction(write=True) as db:
            return confirm_receipt(db, payload, actor=actor)

    def record_receipt(self, *args, **kwargs):
        return self.confirm_receipt(*args, **kwargs)

    # -- 轮次 -------------------------------------------------------------

    def create_round(self, round_id=None, label=None, actor=None):
        with self.store.transaction(write=True) as db:
            return create_round(db, round_id, label=label, actor=actor)

    def pin_round(self, round_id, **kwargs):
        with self.store.transaction(write=True) as db:
            return pin_round(db, round_id, **kwargs)

    def read_round(self, round_id):
        with self.store.transaction() as db:
            return read_round(db, round_id)

    # -- 性能基准：四台终端各看十次 --------------------------------------

    def benchmark(self, terminals=4, reads_per_terminal=10):
        """并发执行 ``terminals * reads_per_terminal`` 次取单并统计百分位。"""
        samples = []
        samples_lock = threading.Lock()
        barrier = threading.Barrier(terminals)
        errors = []

        def terminal(_index):
            try:
                barrier.wait(timeout=10)
                for _ in range(reads_per_terminal):
                    started = time.perf_counter()
                    self.sheet()
                    elapsed_ms = (time.perf_counter() - started) * 1000.0
                    with samples_lock:
                        samples.append(elapsed_ms)
            except BaseException as error:  # 传回主线程
                errors.append(error)

        with ThreadPoolExecutor(max_workers=terminals) as pool:
            list(pool.map(terminal, range(terminals)))
        if errors:
            raise errors[0]
        p95_nearest = percentile_value(samples, 95)
        p95_linear = percentile_linear(samples, 95)
        return {
            "terminals": terminals,
            "reads_per_terminal": reads_per_terminal,
            "total_fetches": len(samples),
            "latency_samples_ms": [round(value, 4) for value in samples],
            "p95_ms": round(p95_nearest, 4),
            "p95_nearest_rank_ms": round(p95_nearest, 4),
            "p95_linear_ms": round(p95_linear, 4),
            "max_ms": round(max(samples), 4),
            "mean_ms": round(sum(samples) / len(samples), 4),
            "limit_ms": P95_LIMIT_MS,
            "passed": p95_nearest <= P95_LIMIT_MS and p95_linear <= P95_LIMIT_MS,
        }


# 便于不同测试/调用方命名习惯引用的别名。
HandoverBoard = HandoverService
ShiftHandoverService = HandoverService
Handover = HandoverService
