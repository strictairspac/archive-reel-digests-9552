"""交班完成率对账子系统的验收测试。

覆盖题面的全部硬性约定：
* 2001/2000 两版各一张完工时，差值精确为 -1/4002000、保留负号、误差 ≤ 1e-9；
* 空单不进分母；任意片段完工即整张单完成；
* 旧版第二张单晚到回执把差值翻转为 1999/4002000（正）；
* 回执重试幂等、同号换内容冲突、并发相同回执只计一次、版本归属不可串；
* 每张交接单的张数与差值来自同一快照；
* 四终端各十次共 40 次取单 p95 ≤ 100ms（进程内与 HTTP 两种路径）；
* 同一交班轮次钉住同一读数；回执确认两秒后两人取单都看到反转；
* CLI 与 HTTP 入口端到端可用。
"""

import http.client
import json
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from app.access import Actor
from app.handover import (
    HandoverService,
    percentile_value,
)
from app.http_api import create_server
from app.service import CatalogService

VIEWER = Actor("ho-viewer", "viewer")
EDITOR = Actor("ho-editor", "editor")
PUBLISHER = Actor("ho-publisher", "publisher")

VIEW_TOKEN = "handover-viewer-token-0001-aaaa"
EDIT_TOKEN = "handover-editor-token-0002-bbbb"
PUB_TOKEN = "handover-publisher-token-0003-cccc"

LATE_RECEIPT = {
    "receipt_id": "RCP-OLD-0002-LATE",
    "version": "old",
    "order_id": "OLD-0002",
    "segment_id": "SEG-OLD-0002-1",
    "event": "completed",
}

INITIAL_EXACT = {"numerator": -1, "denominator": 4_002_000}
FINAL_EXACT = {"numerator": 1_999, "denominator": 4_002_000}


class HandoverCase(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="handover-tests-")
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "handover.sqlite3"
        self.svc = HandoverService(self.database)
        self.seed = self.svc.seed_scenario()

    def sheet(self, **kwargs):
        return self.svc.sheet(**kwargs)

    def receipt(self, payload=None, actor=None):
        return self.svc.confirm_receipt(payload or dict(LATE_RECEIPT), actor=actor)

    def assert_sheet_matches_counts(self, sheet):
        """交接单内的差值必须能由同单的两版张数精确复算。"""
        from fractions import Fraction

        old = sheet["old"]
        new = sheet["new"]
        expected = Fraction(old["completed"], old["total"]) - Fraction(
            new["completed"], new["total"]
        )
        self.assertEqual(sheet["difference_exact"],
                         {"numerator": expected.numerator,
                          "denominator": expected.denominator})
        self.assertAlmostEqual(sheet["difference"], float(expected), delta=1e-12)
        self.assertEqual(sheet["difference_sign"], (expected > 0) - (expected < 0))


class NumericRateTests(HandoverCase):
    def test_initial_rates_are_exact_and_difference_is_negative_not_zero(self):
        sheet = self.sheet()
        self.assertEqual((sheet["old"]["completed"], sheet["old"]["total"]), (1, 2001))
        self.assertEqual((sheet["new"]["completed"], sheet["new"]["total"]), (1, 2000))
        # 回归：整数除法/粗舍入会把差值报成 0；这里必须是精确的 -1/4002000。
        self.assertEqual(sheet["difference_exact"], INITIAL_EXACT)
        self.assertNotEqual(sheet["difference"], 0)
        self.assertEqual(sheet["difference_sign"], -1)
        self.assertLess(sheet["difference"], 0)
        self.assertAlmostEqual(sheet["difference"], -1 / 4_002_000, delta=1e-9)
        self.assertAlmostEqual(float(sheet["difference_decimal"]),
                               -1 / 4_002_000, delta=1e-9)
        # 这一版完成率更高 -> 报新版卷号
        self.assertEqual(sheet["winner"], "new")
        self.assertEqual(sheet["selected_version"], "new")
        self.assertEqual(sheet["higher_version"], "new")
        self.assertEqual(sheet["roll_numbers"], sheet["new"]["roll_numbers"])
        self.assertEqual(len(sheet["roll_numbers"]), 2000)
        self.assertEqual(sheet["roll_numbers"][0], "REEL-NEW-0001")
        self.assertIn("REEL-NEW-0001", sheet["new"]["completed_roll_numbers"])
        self.assertNotIn("REEL-NEW-0001", sheet["new"]["pending_roll_numbers"])
        self.assert_sheet_matches_counts(sheet)

    def test_difference_tolerance_is_far_tighter_than_one_billionth(self):
        sheet = self.sheet()
        true_value = 1 / 2001 - 1 / 2000  # 旧版率 - 新版率 = -1/4002000
        self.assertLessEqual(abs(sheet["difference"] - true_value), 1e-9)
        # 18 位小数字符串自身的舍入误差 <= 5e-19
        self.assertLessEqual(abs(float(sheet["difference_decimal"]) - true_value), 5e-19)

    def test_empty_orders_do_not_enter_denominator(self):
        # 追加若干没有任何片段的空单，以及一张只有片段未完工的单。
        for index in range(1, 8):
            self.svc.register_order("old", order_id=f"OLD-EMPTY-{index}",
                                    roll_no=f"REEL-OLD-EMPTY-{index}", segments=0)
        for index in range(1, 5):
            self.svc.register_order("new", order_id=f"NEW-EMPTY-{index}",
                                    roll_no=f"REEL-NEW-EMPTY-{index}", segments=0)
        sheet = self.sheet()
        self.assertEqual(sheet["old"]["total"], 2001)
        self.assertEqual(sheet["new"]["total"], 2000)
        self.assertEqual(sheet["old"]["empty_orders_excluded"], 7)
        self.assertEqual(sheet["new"]["empty_orders_excluded"], 4)
        self.assertEqual(sheet["old"]["completed"], 1)
        self.assertEqual(sheet["new"]["completed"], 1)
        self.assertEqual(sheet["difference_exact"], INITIAL_EXACT)
        self.assert_sheet_matches_counts(sheet)

    def test_any_segment_done_makes_whole_order_complete(self):
        # OLD-0003 已有种子片段 SEG-OLD-0003-1（未完工）；再登记第二个片段，
        # 第二个片段报完工 -> 整张单计一张完成（按单去重）。
        with self.svc.store.transaction(write=True) as db:
            db.execute("INSERT INTO ho_segments(segment_id, order_id, sequence, status) "
                       "VALUES ('SEG-OLD-0003-2','OLD-0003',2,'issued')")
        sheet = self.sheet()
        self.assertEqual(sheet["old"]["completed"], 1)  # 仅种子 OLD-0001 完工
        # 通过回执完工 OLD-0003 的第二个片段（指定 segment_id）
        result = self.receipt({
            "receipt_id": "RCP-OLD-0003-SEG2", "version": "old",
            "order_id": "OLD-0003", "segment_id": "SEG-OLD-0003-2",
            "event": "completed",
        })
        self.assertEqual(result["sheet"]["old"]["completed"], 2)  # 种子 #1 + #3
        self.assertIn("REEL-OLD-0003", result["sheet"]["old"]["completed_roll_numbers"])


class ReceiptIdempotencyTests(HandoverCase):
    def test_late_old_receipt_flips_difference_and_reports_old_rolls(self):
        result = self.receipt()
        self.assertTrue(result["recorded"])
        self.assertFalse(result["deduplicated"])
        sheet = result["sheet"]
        self.assertEqual((sheet["old"]["completed"], sheet["old"]["total"]), (2, 2001))
        self.assertEqual((sheet["new"]["completed"], sheet["new"]["total"]), (1, 2000))
        self.assertEqual(sheet["difference_exact"], FINAL_EXACT)
        self.assertEqual(sheet["difference_sign"], 1)
        self.assertGreater(sheet["difference"], 0)
        self.assertAlmostEqual(sheet["difference"], 1999 / 4_002_000, delta=1e-9)
        self.assertEqual(sheet["winner"], "old")
        self.assertEqual(sheet["selected_version"], "old")
        self.assertEqual(sheet["roll_numbers"], sheet["old"]["roll_numbers"])
        self.assertEqual(sheet["roll_numbers"][0], "REEL-OLD-0001")
        self.assertIn("REEL-OLD-0002", sheet["old"]["completed_roll_numbers"])
        self.assertNotIn("REEL-OLD-0002", sheet["old"]["pending_roll_numbers"])
        self.assertEqual(len(sheet["pending_roll_numbers"]), 1999)
        # 之后独立取单读到同一状态
        later = self.sheet()
        self.assertEqual(later["difference_exact"], FINAL_EXACT)
        self.assert_sheet_matches_counts(later)

    def test_retry_same_receipt_is_counted_once(self):
        first = self.receipt()
        second = self.receipt(dict(LATE_RECEIPT, actor="retry-client"))
        self.assertTrue(first["recorded"])
        self.assertFalse(first["deduplicated"])
        self.assertFalse(second["recorded"])
        self.assertTrue(second["deduplicated"])
        self.assertTrue(second["replayed"])
        sheet = self.sheet()
        self.assertEqual(sheet["old"]["completed"], 2)
        with self.svc.store.transaction() as db:
            rows = db.execute(
                "SELECT COUNT(*) AS c FROM ho_receipts WHERE receipt_id=?",
                (LATE_RECEIPT["receipt_id"],)).fetchone()["c"]
            self.assertEqual(rows, 1)
            # 审计回执总数：种子 2 张 + 晚到 1 张
            total_receipts = db.execute("SELECT COUNT(*) AS c FROM ho_receipts").fetchone()["c"]
            self.assertEqual(total_receipts, 3)

    def test_same_receipt_id_different_content_conflicts(self):
        self.receipt()
        with self.assertRaises(Exception) as context:
            self.receipt({
                "receipt_id": LATE_RECEIPT["receipt_id"],
                "version": "old",
                "order_id": "OLD-0003",  # 同号换了订单内容
            })
        self.assertEqual(context.exception.status, 409)
        self.assertEqual(self.sheet()["old"]["completed"], 2)

    def test_late_record_without_version_inherits_order_version(self):
        # 载荷不带版本：订单本身属于旧版，晚到记录仍必须归旧版。
        result = self.receipt({
            "receipt_id": "RCP-OLD-0002-NOVERSION",
            "order_id": "OLD-0002",
            "event": "completed",
        })
        self.assertEqual(result["version"], "old")
        self.assertEqual(result["sheet"]["old"]["completed"], 2)
        self.assertEqual(result["sheet"]["new"]["completed"], 1)

    def test_version_mismatch_is_rejected_and_does_not_move_counts(self):
        from app.errors import Conflict

        with self.assertRaises(Conflict):
            self.receipt({
                "receipt_id": "RCP-X-MISMATCH",
                "version": "new",  # OLD-0002 实际属于旧版
                "order_id": "OLD-0002",
            })
        sheet = self.sheet()
        self.assertEqual(sheet["old"]["completed"], 1)
        self.assertEqual(sheet["new"]["completed"], 1)
        self.assertEqual(sheet["difference_exact"], INITIAL_EXACT)

    def test_concurrent_identical_retries_share_one_effect(self):
        workers = 8
        barrier = threading.Barrier(workers)
        payload = dict(LATE_RECEIPT)

        def confirm(_index):
            barrier.wait(timeout=10)
            return self.svc.confirm_receipt(dict(payload))

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(confirm, range(workers)))
        recorded = [r for r in results if r["recorded"]]
        deduped = [r for r in results if r["deduplicated"]]
        self.assertEqual(len(recorded), 1)
        self.assertEqual(len(deduped), workers - 1)
        self.assertEqual({r["state_revision"] for r in results}, {2})
        sheet = self.sheet()
        self.assertEqual(sheet["old"]["completed"], 2)
        with self.svc.store.transaction() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) AS c FROM ho_receipts WHERE receipt_id=?",
                (payload["receipt_id"],)).fetchone()["c"], 1)

    def test_concurrent_distinct_receipts_all_apply_without_double_count(self):
        # 对 OLD-0002..OLD-0010 共 9 张不同单并发确认 -> 旧版 1+9=10 完工。
        def confirm(seq):
            payload = {
                "receipt_id": f"RCP-CONC-{seq:03d}",
                "version": "old",
                "order_id": f"OLD-{seq:04d}",
                "segment_id": f"SEG-OLD-{seq:04d}-1",
                "event": "completed",
            }
            return self.svc.confirm_receipt(payload)
        with ThreadPoolExecutor(max_workers=9) as pool:
            results = list(pool.map(confirm, range(2, 11)))
        self.assertTrue(all(r["recorded"] for r in results))
        sheet = self.sheet()
        self.assertEqual(sheet["old"]["completed"], 10)
        self.assertEqual(sheet["new"]["completed"], 1)
        self.assert_sheet_matches_counts(sheet)


class SnapshotConsistencyTests(HandoverCase):
    def test_readers_never_see_torn_counts_and_difference(self):
        stop = threading.Event()
        errors = []

        def writer():
            seq = 2
            while not stop.is_set():
                try:
                    self.svc.confirm_receipt({
                        "receipt_id": f"RCP-MIX-{seq}-{time.perf_counter_ns()}",
                        "version": "old",
                        "order_id": f"OLD-{seq:04d}",
                    })
                except Exception as error:  # 订单超过 2001 后停止
                    errors.append(error)
                    return
                seq += 1
                if seq > 50:
                    return

        def reader(_index):
            for _ in range(60):
                sheet = self.svc.sheet()
                try:
                    self.assert_sheet_matches_counts(sheet)
                except AssertionError as error:
                    errors.append(error)

        writer_thread = threading.Thread(target=writer)
        writer_thread.start()
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(reader, range(4)))
        writer_thread.join(timeout=10)
        stop.set()
        self.assertEqual(errors, [])
        sheet = self.sheet()
        self.assert_sheet_matches_counts(sheet)
        # 无论并发写入推进到哪一步，差值符号都与张数一致。
        if sheet["old"]["completed"] > 1:
            self.assertGreater(sheet["difference"], 0)
            self.assertEqual(sheet["winner"], "old")


class PerformanceTests(HandoverCase):
    def test_four_terminals_ten_reads_p95_under_100ms(self):
        for _ in range(3):  # 预热，排除建连/页缓存抖动
            self.svc.sheet()
        samples = []
        lock = threading.Lock()

        def terminal(_index):
            for _ in range(10):
                started = time.perf_counter()
                sheet = self.svc.sheet()
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                self.assertEqual(sheet["state_revision"], 1)
                with lock:
                    samples.append(elapsed_ms)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(terminal, range(4)))
        self.assertEqual(len(samples), 40)
        p95 = percentile_value(samples, 95)
        p95_linear = (sorted(samples)[37] + sorted(samples)[38]) / 2
        self.assertLessEqual(
            p95, 100.0,
            f"p95 nearest={p95:.2f}ms linear={p95_linear:.2f}ms samples={sorted(round(x, 2) for x in samples)}")
        self.assertLessEqual(p95_linear, 100.0)

    def test_benchmark_report_matches_spec(self):
        report = self.svc.benchmark(terminals=4, reads_per_terminal=10)
        self.assertEqual(report["total_fetches"], 40)
        self.assertEqual(report["terminals"], 4)
        self.assertEqual(report["reads_per_terminal"], 10)
        self.assertTrue(report["passed"], report)


class RoundPinTests(HandoverCase):
    def test_same_round_two_terminals_see_identical_reading_across_receipt(self):
        round_id = "ROUND-SHIFT-A"
        foreman = self.svc.sheet(round_id=round_id, pin=True)
        self.assertEqual(foreman["winner"], "new")
        self.assertEqual(foreman["old"]["completed"], 1)
        pinned_id = foreman["sheet_id"]

        # 一秒窗口内旧版第二张回执到达
        self.receipt()

        matcher = self.svc.sheet(round_id=round_id)
        self.assertTrue(matcher["pinned"])
        self.assertEqual(matcher["sheet_id"], pinned_id)
        self.assertEqual(matcher["winner"], "new")
        self.assertEqual(matcher["old"]["completed"], 1)
        self.assertEqual(matcher["difference_exact"], INITIAL_EXACT)

        # 不钉轮次的新快照立即看到回执（配片员尽早可见）
        fresh = self.svc.sheet()
        self.assertEqual(fresh["winner"], "old")
        self.assertEqual(fresh["old"]["completed"], 2)

        # 轮次重新钉到反转后的快照，同轮两人再次一致
        repinned = self.svc.sheet(round_id=round_id, pin=True)
        matcher_again = self.svc.sheet(round_id=round_id)
        self.assertEqual(repinned["sheet_id"], matcher_again["sheet_id"])
        self.assertEqual(repinned["winner"], "old")
        self.assertEqual(matcher_again["difference_exact"], FINAL_EXACT)

    def test_create_round_returns_pinned_sheet(self):
        created = self.svc.create_round(round_id="ROUND-X", label="夜班", actor="领班")
        self.assertEqual(created["round_id"], "ROUND-X")
        self.assertIsNone(created["pinned_sheet_id"])
        pinned = self.svc.pin_round("ROUND-X")
        again = self.svc.read_round("ROUND-X")
        self.assertEqual(again["sheet_id"], pinned["sheet_id"])


class StoryTimelineTests(unittest.TestCase):
    def test_full_story_timeline_with_one_second_gap_and_two_second_settle(self):
        from app.handover_story import run_story

        report = run_story(gap_seconds=1.0, settle_seconds=2.0)
        failed = [name for name, ok in report["checks"].items() if not ok]
        self.assertEqual(failed, [], f"story checks failed: {failed}\n{json.dumps(report, ensure_ascii=False)[:2000]}")
        self.assertTrue(report["passed"])
        # 题面关键时间线事实
        timeline = report["timeline"]
        self.assertGreaterEqual(timeline["gap_actual_ms"], 900)
        self.assertTrue(timeline["naive_reads_diverged"])
        self.assertEqual(timeline["foreman_reading"]["winner"], "new")
        self.assertEqual(timeline["matcher_reading"]["winner"], "old")
        for reading in timeline["final_readings"]:
            self.assertEqual((reading["old_completed"], reading["old_total"]), (2, 2001))
            self.assertEqual((reading["new_completed"], reading["new_total"]), (1, 2000))
            self.assertEqual(reading["difference_exact"], FINAL_EXACT)
            self.assertEqual(reading["winner"], "old")
        self.assertTrue(timeline["round_pin"]["identical"])
        self.assertTrue(report["performance"]["passed"])
        self.assertLessEqual(report["performance"]["p95_nearest_rank_ms"], 100.0)

    def test_fast_story_runner_for_ci(self):
        from app.handover_story import run_story

        report = run_story(gap_seconds=0.05, settle_seconds=0.05)
        failed = [name for name, ok in report["checks"].items() if not ok]
        self.assertEqual(failed, [], f"fast story failed: {failed}")


class HandoverHttpTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="handover-http-")
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "catalog.sqlite3"
        self.catalog = CatalogService(self.database)
        self.catalog.handover.seed_scenario()
        tokens = {
            VIEW_TOKEN: VIEWER, EDIT_TOKEN: EDITOR, PUB_TOKEN: PUBLISHER,
        }
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, verb, path, token=None, body=None, extra=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        headers.update(extra or {})
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            client.request(verb, path, json.dumps(body) if body is not None else None, headers)
            response = client.getresponse()
            raw = response.read()
            return response.status, dict(response.getheaders()), json.loads(raw)
        finally:
            client.close()

    def test_auth_and_sheet_and_receipt_flow(self):
        status, _, body = self.request("GET", "/v1/handover/sheet")
        self.assertEqual(status, 401)
        status, headers, sheet = self.request("GET", "/v1/handover/sheet", VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(sheet["difference_exact"], INITIAL_EXACT)
        self.assertEqual(sheet["winner"], "new")
        # viewer 有 workflow 权限，可以确认回执；editor 才能播种
        status, _, denied = self.request("POST", "/v1/handover/seed", VIEW_TOKEN, {})
        self.assertEqual(status, 403)
        status, _, seeded = self.request("POST", "/v1/handover/seed", EDIT_TOKEN, {})
        self.assertEqual(status, 200)
        self.assertFalse(seeded["created"])
        status, _, confirmed = self.request(
            "POST", "/v1/handover/receipt", VIEW_TOKEN, LATE_RECEIPT,
            extra={"Idempotency-Key": "ho-receipt-key-1"})
        self.assertEqual(status, 200, confirmed)
        self.assertTrue(confirmed["recorded"])
        self.assertEqual(confirmed["sheet"]["winner"], "old")
        # 同一回执重试（即使换了幂等键）也不重复计数
        status, _, retried = self.request(
            "POST", "/v1/handover/receipt", VIEW_TOKEN, LATE_RECEIPT,
            extra={"Idempotency-Key": "ho-receipt-key-2"})
        self.assertEqual(status, 200)
        self.assertTrue(retried["deduplicated"])
        status, _, after = self.request("GET", "/v1/handover/sheet", PUB_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual((after["old"]["completed"], after["new"]["completed"]), (2, 1))
        self.assertEqual(after["difference_exact"], FINAL_EXACT)
        # 轮次钉读 HTTP 路径
        status, _, pinned = self.request(
            "GET", "/v1/handover/sheet?round=HTTP-ROUND&pin=1", EDIT_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(pinned["winner"], "old")
        status, _, same = self.request(
            "GET", "/v1/handover/sheet?round=HTTP-ROUND", VIEW_TOKEN)
        self.assertEqual(same["sheet_id"], pinned["sheet_id"])

    def test_http_4_terminals_10_reads_p95_under_100ms(self):
        # 先在基线状态预热
        self.request("GET", "/v1/handover/sheet", VIEW_TOKEN)
        samples = []
        lock = threading.Lock()

        def terminal(_index):
            for _ in range(10):
                started = time.perf_counter()
                status, _, body = self.request("GET", "/v1/handover/sheet", VIEW_TOKEN)
                elapsed = (time.perf_counter() - started) * 1000.0
                self.assertEqual(status, 200)
                self.assertEqual(body["state_revision"], 1)
                with lock:
                    samples.append(elapsed)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(terminal, range(4)))
        self.assertEqual(len(samples), 40)
        p95 = percentile_value(samples, 95)
        self.assertLessEqual(
            p95, 100.0,
            f"HTTP p95={p95:.2f}ms samples={sorted(round(x, 2) for x in samples)}")


class HandoverCliTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="handover-cli-")
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "catalog.sqlite3"
        service = CatalogService(self.database)
        service.handover.seed_scenario()

    def run_cli(self, *args, input_json=None):
        return subprocess.run(
            [sys.executable, "-m", "app", "--db", str(self.database), *args],
            input=json.dumps(input_json) if input_json is not None else None,
            capture_output=True, text=True, timeout=30, cwd="/workspace",
        )

    def test_cli_sheet_receipt_and_round_pin(self):
        result = self.run_cli("handover-sheet")
        self.assertEqual(result.returncode, 0, result.stderr)
        sheet = json.loads(result.stdout)
        self.assertEqual(sheet["difference_exact"], INITIAL_EXACT)
        self.assertEqual(sheet["winner"], "new")

        pinned = self.run_cli("handover-sheet", "--round", "CLI-ROUND", "--pin")
        self.assertEqual(pinned.returncode, 0, pinned.stderr)
        pinned_sheet = json.loads(pinned.stdout)
        self.assertEqual(pinned_sheet["winner"], "new")
        pinned_id = pinned_sheet["sheet_id"]

        receipt = self.run_cli("handover-receipt", "-", input_json=LATE_RECEIPT)
        self.assertEqual(receipt.returncode, 0, receipt.stderr)
        confirmed = json.loads(receipt.stdout)
        self.assertTrue(confirmed["recorded"])

        # 同轮仍读钉住的旧读数
        same_round = self.run_cli("handover-sheet", "--round", "CLI-ROUND")
        self.assertEqual(same_round.returncode, 0, same_round.stderr)
        self.assertEqual(json.loads(same_round.stdout)["sheet_id"], pinned_id)
        # 不带轮次的新单反映反转
        fresh = self.run_cli("handover-sheet")
        self.assertEqual(json.loads(fresh.stdout)["difference_exact"], FINAL_EXACT)

    def test_cli_story_fast_and_dispatcher_alias(self):
        result = self.run_cli("handover-story", "--gap", "0.05", "--settle", "0.05")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["passed"], json.dumps(report["checks"], ensure_ascii=False))

        alias = self.run_cli("handover", "story", "--gap", "0.05", "--settle", "0.05")
        self.assertEqual(alias.returncode, 0, alias.stderr)
        self.assertTrue(json.loads(alias.stdout)["passed"])


if __name__ == "__main__":
    unittest.main()
