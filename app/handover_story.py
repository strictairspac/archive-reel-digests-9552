"""交班场景的端到端时间线自检。

按题面常数复刻整条交班过程，返回结构化报告；``python3 -m app handover-story``
与 ``tests/test_handover.py`` 都调用 :func:`run_story`。

时间线（默认与题面一致，可用参数压缩用于快速测试）：

1. 播种旧版 2001 张 / 新版 2000 张开出片段的单，各 1 张完工，
   并追加若干空单验证分母排除；
2. 校验初始差值精确为 -1/4002000、负号、胜出版本为这一版；
3. 四台终端各取十次，40 次耗时第 95 百分位 ≤ 100ms；
4. 领班 t=0 取单（新版高）；0.4*gap 时旧版第二张单完工回执到达并重试；
   t≈gap（题面 1 秒）配片员取单（旧版反超）——复现“隔一秒读到不同版”的风险；
5. 回执确认后等待 settle（题面 2 秒），两人再次取单，都应是
   旧版 2 完工 / 新版 1 完工，差值 1999/4002000 为正；
6. 在独立库上验证“同一交班轮次钉住同一读数”，而新快照立即反映回执。
"""

from __future__ import annotations

import time
from pathlib import Path
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor

from app.handover import HandoverService, NEW, OLD

OLD_LATE_RECEIPT = {
    "receipt_id": "RCP-OLD-0002-LATE",
    "version": OLD,
    "order_id": "OLD-0002",
    "roll_no": "REEL-OLD-0002",
    "segment_id": "SEG-OLD-0002-1",
    "event": "completed",
    "actor": "protection-room-receipt",
    "arrived_note": "旧版第二张单的晚到完工回执",
}

EXPECTED_INITIAL_EXACT = {"numerator": -1, "denominator": 4_002_000}
EXPECTED_FINAL_EXACT = {"numerator": 1_999, "denominator": 4_002_000}
TOLERANCE = 1e-9


def _sheet_summary(sheet):
    return {
        "sheet_id": sheet["sheet_id"],
        "state_revision": sheet["state_revision"],
        "old_completed": sheet["old"]["completed"],
        "old_total": sheet["old"]["total"],
        "new_completed": sheet["new"]["completed"],
        "new_total": sheet["new"]["total"],
        "difference": sheet["difference"],
        "difference_exact": sheet["difference_exact"],
        "difference_decimal": sheet["difference_decimal"],
        "difference_sign": sheet["difference_sign"],
        "winner": sheet["winner"],
        "selected_version": sheet["selected_version"],
        "roll_numbers_first": sheet["roll_numbers"][:3],
        "roll_numbers_count": len(sheet["roll_numbers"]),
    }


def run_story(*, gap_seconds=1.0, settle_seconds=2.0, run_benchmark=True,
              workdir=None):
    """执行完整故事并返回 ``{"passed": bool, "checks": {...}, ...}``。"""
    checks = {}
    own_dir = None
    if workdir is None:
        temp = TemporaryDirectory(prefix="handover-story-")
        workdir = Path(temp.name)
        own_dir = temp
    else:
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)

    try:
        svc = HandoverService(workdir / "handover-story.sqlite3")
        seed = svc.seed_scenario(extra_empty_old=3, extra_empty_new=2,
                                  actor="story-seed")
        initial = svc.sheet()

        # -- 1. 初始数值与空单分母 --------------------------------------
        checks["initial_counts_2001_vs_2000_each_one"] = (
            initial["old"]["total"] == 2001
            and initial["old"]["completed"] == 1
            and initial["new"]["total"] == 2000
            and initial["new"]["completed"] == 1
        )
        checks["empty_orders_excluded_from_denominator"] = (
            initial["old"]["empty_orders_excluded"] == 3
            and initial["new"]["empty_orders_excluded"] == 2
            and initial["old"]["total"] == 2001
            and initial["new"]["total"] == 2000
        )
        checks["initial_difference_exact_not_zero"] = (
            initial["difference_exact"] == EXPECTED_INITIAL_EXACT
            and initial["difference"] != 0
        )
        expected_initial_float = -1 / 4_002_000
        checks["initial_difference_sign_negative"] = (
            initial["difference_sign"] == -1
            and initial["difference"] < 0
            and initial["winner"] == NEW
            and initial["selected_version"] == NEW
        )
        checks["initial_difference_within_1e-9"] = (
            abs(initial["difference"] - expected_initial_float) <= TOLERANCE
            and abs(float(initial["difference_decimal"]) - expected_initial_float) <= TOLERANCE
        )
        checks["initial_winner_reports_new_rolls"] = (
            initial["roll_numbers"] == initial["new"]["roll_numbers"]
            and len(initial["roll_numbers"]) == 2000
            and initial["roll_numbers"][0] == "REEL-NEW-0001"
        )
        checks["sheet_counts_and_difference_same_snapshot"] = (
            initial["snapshot"]["consistent"] is True
            and initial["difference_exact"] == EXPECTED_INITIAL_EXACT
        )

        # -- 2. 性能：4 终端 x 10 次 -------------------------------------
        performance = svc.benchmark(terminals=4, reads_per_terminal=10) if run_benchmark else None
        if performance is not None:
            checks["performance_40_fetches_p95_le_100ms"] = (
                performance["total_fetches"] == 40
                and performance["p95_nearest_rank_ms"] <= 100.0
                and performance["p95_linear_ms"] <= 100.0
            )

        # -- 3. 一秒窗口与回执翻转 ---------------------------------------
        t0 = time.perf_counter()
        foreman_sheet = svc.sheet()  # 领班在 t=0 取单

        time.sleep(max(0.0, gap_seconds * 0.4))
        confirmed = svc.confirm_receipt(dict(OLD_LATE_RECEIPT), actor="灯箱领班终端")
        # 网络重试：同一回执号、同一内容，必须只计一次。
        retry = svc.confirm_receipt(dict(OLD_LATE_RECEIPT), actor="配片员终端")

        elapsed = time.perf_counter() - t0
        if elapsed < gap_seconds:
            time.sleep(gap_seconds - elapsed)
        gap_actual_ms = (time.perf_counter() - t0) * 1000.0

        matcher_sheet = svc.sheet()  # 配片员约一秒后取单

        checks["late_receipt_attributed_to_old"] = (
            confirmed["version"] == OLD
            and confirmed["recorded"] is True
            and confirmed["sheet"]["old"]["completed"] == 2
        )
        checks["receipt_retry_counted_once"] = (
            retry["deduplicated"] is True
            and retry["receipt_id"] == OLD_LATE_RECEIPT["receipt_id"]
            and matcher_sheet["old"]["completed"] == 2
            and matcher_sheet["new"]["completed"] == 1
        )
        checks["one_second_window_flips_winner"] = (
            foreman_sheet["winner"] == NEW
            and matcher_sheet["winner"] == OLD
            and foreman_sheet["difference_sign"] == -1
            and matcher_sheet["difference_sign"] == 1
        )

        # -- 4. 回执确认两秒后，两人的单都反映反转 ------------------------
        time.sleep(max(0.0, settle_seconds))

        def second_fetch(_index):
            return svc.sheet()

        with ThreadPoolExecutor(max_workers=2) as pool:
            final_a, final_b = list(pool.map(second_fetch, range(2)))

        def final_ok(sheet):
            return (
                sheet["old"]["completed"] == 2
                and sheet["old"]["total"] == 2001
                and sheet["new"]["completed"] == 1
                and sheet["new"]["total"] == 2000
                and sheet["difference_exact"] == EXPECTED_FINAL_EXACT
                and sheet["difference"] > 0
                and abs(sheet["difference"] - 1999 / 4_002_000) <= TOLERANCE
                and sheet["winner"] == OLD
                and sheet["selected_version"] == OLD
                and "REEL-OLD-0002" in sheet["old"]["completed_roll_numbers"]
                and "REEL-OLD-0002" not in sheet["old"]["pending_roll_numbers"]
                and sheet["roll_numbers"][0] == "REEL-OLD-0001"
                and len(sheet["roll_numbers"]) == 2001
            )

        checks["after_two_seconds_both_reads_show_reversal"] = (
            final_ok(final_a) and final_ok(final_b)
        )
        checks["final_difference_reflects_reversal_sign"] = (
            final_a["difference_sign"] == 1
            and final_b["difference_sign"] == 1
            and final_a["difference_decimal"] == "0.000499500249875062"
        )

        # -- 5. 同一轮交班钉住同一读数；新快照尽早可见回执 ---------------
        pin_dir = workdir / "round-pin"
        pin_svc = HandoverService(pin_dir / "round.sqlite3")
        pin_svc.seed_scenario(actor="round-seed")
        round_id = "ROUND-HANDOFF-0001"
        pinned_by_foreman = pin_svc.sheet(round_id=round_id, pin=True)
        pin_receipt = pin_svc.confirm_receipt(dict(OLD_LATE_RECEIPT), actor="领班")
        matcher_pinned = pin_svc.sheet(round_id=round_id)  # 同轮第二终端
        fresh_after = pin_svc.sheet()                     # 新取单立即可见
        checks["same_round_two_terminals_see_identical_reading"] = (
            pinned_by_foreman["sheet_id"] == matcher_pinned["sheet_id"]
            and matcher_pinned["pinned"] is True
            and pinned_by_foreman["winner"] == NEW
            and matcher_pinned["winner"] == NEW
            and matcher_pinned["old"]["completed"] == 1
        )
        checks["fresh_snapshot_sees_receipt_immediately"] = (
            pin_receipt["sheet"]["winner"] == OLD
            and fresh_after["winner"] == OLD
            and fresh_after["old"]["completed"] == 2
        )
        # 轮次更新钉点后，同轮两人也可统一到反转后的读数。
        repinned = pin_svc.sheet(round_id=round_id, pin=True)
        matcher_repinned = pin_svc.sheet(round_id=round_id)
        checks["repinned_round_unifies_on_reversed_reading"] = (
            repinned["sheet_id"] == matcher_repinned["sheet_id"]
            and repinned["winner"] == OLD
            and matcher_repinned["old"]["completed"] == 2
        )

        passed = all(checks.values())
        report = {
            "title": "帧灯底片·原卷保护室交班完成率对账",
            "passed": passed,
            "checks": checks,
            "parameters": {
                "old_total": 2001, "new_total": 2000,
                "initial_completed": {"old": 1, "new": 1},
                "gap_seconds": gap_seconds,
                "settle_seconds": settle_seconds,
                "tolerance": TOLERANCE,
                "p95_limit_ms": 100.0,
            },
            "initial": _sheet_summary(initial),
            "performance": performance,
            "timeline": {
                "gap_actual_ms": round(gap_actual_ms, 2),
                "foreman_reading": {"winner": foreman_sheet["winner"],
                                    "difference_exact": foreman_sheet["difference_exact"],
                                    "old_completed": foreman_sheet["old"]["completed"]},
                "late_receipt": {"receipt_id": confirmed["receipt_id"],
                                 "recorded": confirmed["recorded"],
                                 "version": confirmed["version"]},
                "retry": {"deduplicated": retry["deduplicated"]},
                "matcher_reading": {"winner": matcher_sheet["winner"],
                                    "difference_exact": matcher_sheet["difference_exact"],
                                    "old_completed": matcher_sheet["old"]["completed"]},
                "naive_reads_diverged": (
                    foreman_sheet["winner"] != matcher_sheet["winner"]
                ),
                "final_readings": [_sheet_summary(final_a), _sheet_summary(final_b)],
                "round_pin": {
                    "pinned_sheet_id": pinned_by_foreman["sheet_id"],
                    "matcher_sheet_id": matcher_pinned["sheet_id"],
                    "identical": pinned_by_foreman["sheet_id"] == matcher_pinned["sheet_id"],
                    "fresh_winner_after_receipt": fresh_after["winner"],
                },
            },
        }
        return report
    finally:
        if own_dir is not None:
            own_dir.cleanup()
