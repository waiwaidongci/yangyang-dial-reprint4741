"""换料应用服务与 HTTP 接口测试：签准、领料、并发与幂等。

    PYTHONDONTWRITEBYTECODE=1 python -m tests.test_material_service -v
"""

import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient


class MaterialServiceTestBase(unittest.TestCase):
    _shared = None
    _tmp = None
    _env = None

    @classmethod
    def setUpClass(cls):
        if MaterialServiceTestBase._shared is None:
            cls._bootstrap()
        shared = MaterialServiceTestBase._shared
        for key, value in shared.items():
            setattr(cls, key, value)

    @classmethod
    def _bootstrap(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        db_path = os.path.join(cls._tmp.name, "material.db")
        # 引擎在导入时按 DATABASE_URL 创建，必须在导入应用前注入独立数据库。
        cls._env = patch.dict(os.environ, {"DATABASE_URL": f"sqlite:///{db_path}"})
        cls._env.start()

        from src.config.database import Session, engine
        from migrations.bootstrap import bootstrap
        from scripts.seed_demo import seed
        cls.Session = Session
        cls.engine = engine
        bootstrap()
        seed()

        from src.main import app
        client = TestClient(app)
        cls.client = client
        cls._login()
        MaterialServiceTestBase._shared = {
            "Session": Session, "engine": engine, "app": app, "client": client,
            "admin_headers": cls.admin_headers,
            "analyst_headers": cls.analyst_headers,
            "viewer_headers": cls.viewer_headers,
        }
        import atexit

        def _cleanup():
            client.close()
            engine.dispose()
            cls._tmp.cleanup()
            cls._env.stop()

        atexit.register(_cleanup)

    @classmethod
    def _new_run(cls, label):
        """每个测试类使用独立运行，避免签准与领料单相互串扰。"""
        from src.models.account import Account
        from src.models.dataset import Dataset
        from src.models.run import Run
        from sqlalchemy import select
        with cls.Session() as session:
            analyst = session.scalar(
                select(Account).where(Account.email == "analyst@demo.local"))
            dataset = session.scalar(select(Dataset))
            run = Run(
                label=label, dataset_id=dataset.id, created_by=analyst.id,
                created_at="2026-11-28T00:00:00Z", status="completed",
                settings={"smoothing": 8, "review_threshold": 0.5},
                result={"summary": "ok"}, error=None,
            )
            session.add(run)
            session.commit()
            return run.id

    @classmethod
    def _login(cls):
        def login(email):
            resp = cls.client.post("/api/auth/login",
                                   json={"email": email, "password": "Demo-2611!"})
            assert resp.status_code == 200, resp.text
            return resp.json()["access_token"]

        cls.admin_token = login("admin@demo.local")
        cls.analyst_token = login("analyst@demo.local")
        cls.viewer_token = login("viewer@demo.local")
        cls.admin_headers = {"Authorization": f"Bearer {cls.admin_token}"}
        cls.analyst_headers = {"Authorization": f"Bearer {cls.analyst_token}"}
        cls.viewer_headers = {"Authorization": f"Bearer {cls.viewer_token}"}

    def setUp(self):
        # 每个测试方法使用独立请求键前缀，避免相互干扰。
        self.key_prefix = f"t-{self._testMethodName}-"


class MaterialHttpTests(MaterialServiceTestBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.run_id = cls._new_run("换料HTTP测试运行")
    def test_inventory_reports_frozen_rates(self):
        resp = self.client.get(
            f"/api/runs/{self.run_id}/materials/inventory",
            headers=self.analyst_headers,
        )
        self.assertEqual(resp.status_code, 200)
        rows = resp.json()["rows"]
        self.assertTrue(rows)
        self.assertTrue(all(row["available"] > 0 for row in rows))
        self.assertTrue(all(0 <= row["encoded_rate"] <= 1 for row in rows))

    def test_candidates_only_include_eligible_formulas(self):
        resp = self.client.get(
            f"/api/runs/{self.run_id}/materials/candidates",
            headers=self.analyst_headers,
        )
        self.assertEqual(resp.status_code, 200)
        rows = resp.json()["rows"]
        self.assertTrue(rows)
        for row in rows:
            self.assertLess(row["risk"], row["original_risk"])
            self.assertLess(row["risk"], row["review_threshold"])

    def test_viewer_cannot_approve(self):
        resp = self.client.get(
            f"/api/runs/{self.run_id}/materials/candidates",
            headers=self.viewer_headers,
        )
        self.assertEqual(resp.status_code, 200)  # 可查阅
        target = self.client.get(
            f"/api/runs/{self.run_id}/materials/candidates",
            headers=self.analyst_headers,
        ).json()["rows"][0]
        resp = self.client.post(
            f"/api/runs/{self.run_id}/materials/approvals",
            headers=self.viewer_headers,
            json={"piece_id": target["piece_id"],
                  "formula": f"{target['plate_code']}|{target['ink_code']}",
                  "note": "viewer 无权签准"},
        )
        self.assertEqual(resp.status_code, 403)

    def test_approve_lifecycle_and_duplicate_rules(self):
        candidates = self.client.get(
            f"/api/runs/{self.run_id}/materials/candidates",
            headers=self.analyst_headers,
        ).json()["rows"]
        piece_id = candidates[0]["piece_id"]
        options = [c for c in candidates if c["piece_id"] == piece_id]
        first, second = options[0], options[1]

        def approve(row, note="负责人按件签准"):
            return self.client.post(
                f"/api/runs/{self.run_id}/materials/approvals",
                headers=self.admin_headers,
                json={"piece_id": piece_id,
                      "formula": f"{row['plate_code']}|{row['ink_code']}",
                      "note": note},
            )

        created = approve(first)
        self.assertEqual(created.status_code, 201, created.text)
        # 同配方重复签准幂等：返回同一签准记录。
        again = approve(first, note="重复签准")
        self.assertEqual(again.status_code, 201)
        self.assertEqual(again.json()["formula"], created.json()["formula"])
        self.assertEqual(again.json()["piece_id"], created.json()["piece_id"])
        # 每件只能签准一个配方。
        conflict = approve(second, note="改签其他配方")
        self.assertEqual(conflict.status_code, 422)
        # 不存在/不合格配方被拒。
        bad = self.client.post(
            f"/api/runs/{self.run_id}/materials/approvals",
            headers=self.admin_headers,
            json={"piece_id": piece_id, "formula": "NOPE|NOPE", "note": "无效配方"},
        )
        self.assertEqual(bad.status_code, 422)

    def test_invalid_formula_shape_rejected(self):
        resp = self.client.post(
            f"/api/runs/{self.run_id}/materials/approvals",
            headers=self.admin_headers,
            json={"piece_id": "DP-P01-01", "formula": "bad-format", "note": "格式错误"},
        )
        self.assertEqual(resp.status_code, 422)


class PickingHttpTests(MaterialServiceTestBase):
    def setUp(self):
        super().setUp()
        # 库存为全局表，每个领料测试前重置为演示初始值，保证相互隔离。
        self._reset_stock()
        # 每个领料测试使用独立运行，签准与领料单互不影响。
        self.run_id = self._new_run(f"领料运行-{self._testMethodName}")

    def _reset_stock(self):
        from src.domain.substitution import DEFAULT_STOCK
        from src.models.material import MaterialStock
        from sqlalchemy import select
        with self.Session() as session:
            for row in session.scalars(select(MaterialStock)):
                row.available = DEFAULT_STOCK
            session.commit()

    def _approve_all(self, stride=2):
        candidates = self.client.get(
            f"/api/runs/{self.run_id}/materials/candidates",
            headers=self.analyst_headers,
        ).json()["rows"]
        by_piece = {}
        for row in candidates:
            by_piece.setdefault(row["piece_id"], []).append(row)
        for index, (piece_id, options) in enumerate(by_piece.items()):
            chosen = options[(index * stride) % len(options)]
            resp = self.client.post(
                f"/api/runs/{self.run_id}/materials/approvals",
                headers=self.admin_headers,
                json={"piece_id": piece_id,
                      "formula": f"{chosen['plate_code']}|{chosen['ink_code']}",
                      "note": "批量签准"},
            )
            self.assertEqual(resp.status_code, 201, resp.text)

    def test_pick_requires_approval(self):
        from src.models.account import Account
        from src.models.dataset import Dataset
        from src.models.run import Run
        from sqlalchemy import select
        with self.Session() as session:
            analyst = session.scalar(
                select(Account).where(Account.email == "analyst@demo.local"))
            dataset = session.scalar(select(Dataset))
            run = Run(
                label="无签准运行", dataset_id=dataset.id, created_by=analyst.id,
                created_at="2026-11-28T00:00:01Z", status="completed",
                settings={"smoothing": 8, "review_threshold": 0.5},
                result={"summary": "ok"}, error=None,
            )
            session.add(run)
            session.commit()
            fresh_id = run.id
        resp = self.client.post(
            f"/api/runs/{fresh_id}/materials/pick-orders",
            headers=self.analyst_headers,
            json={"request_key": self.key_prefix + "none", "shift": "早班"},
        )
        self.assertEqual(resp.status_code, 422)

    def test_insufficient_stock_rejects_without_deduction_or_order(self):
        from src.models.material import MaterialStock, PickOrder
        from sqlalchemy import select

        candidates = self.client.get(
            f"/api/runs/{self.run_id}/materials/candidates",
            headers=self.analyst_headers,
        ).json()["rows"]
        target = candidates[0]
        approved = self.client.post(
            f"/api/runs/{self.run_id}/materials/approvals",
            headers=self.admin_headers,
            json={"piece_id": target["piece_id"],
                  "formula": f"{target['plate_code']}|{target['ink_code']}",
                  "note": "单件签准测试"},
        )
        self.assertEqual(approved.status_code, 201, approved.text)

        def snapshot():
            with self.Session() as session:
                return {(r.feature, r.code): r.available
                        for r in session.scalars(select(MaterialStock))}

        # 把签准油墨清零，使任何配方都无法整体扣齐两类料。
        with self.Session() as session:
            ink = session.scalar(select(MaterialStock).where(
                MaterialStock.feature == "ink_code",
                MaterialStock.code == target["ink_code"]))
            ink.available = 0
            session.commit()

        before = snapshot()
        resp = self.client.post(
            f"/api/runs/{self.run_id}/materials/pick-orders",
            headers=self.analyst_headers,
            json={"request_key": self.key_prefix + "short", "shift": "早班"},
        )
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(snapshot(), before)  # 一类料不足，整体不扣。
        with self.Session() as session:
            self.assertEqual(
                session.query(PickOrder)
                .filter(PickOrder.request_key == self.key_prefix + "short")
                .count(),
                0,
            )

    def test_full_two_shift_flow_deducts_both_materials(self):
        self._approve_all()
        from src.models.material import MaterialStock
        from sqlalchemy import select

        def snapshot():
            with self.Session() as session:
                return {(r.feature, r.code): r.available
                        for r in session.scalars(select(MaterialStock))}

        before = snapshot()
        first = self.client.post(
            f"/api/runs/{self.run_id}/materials/pick-orders",
            headers=self.analyst_headers,
            json={"request_key": self.key_prefix + "A", "shift": "早班"},
        )
        self.assertEqual(first.status_code, 201, first.text)
        order1 = first.json()
        self.assertEqual(order1["allocation_mode"], "standard")
        after_first = snapshot()
        self.assertEqual(
            sum(before[k] - after_first.get(k, 0) for k in before),
            order1["piece_count"] * 2,
        )

        # 重试同请求键：返回原单，不再扣料。
        retry = self.client.post(
            f"/api/runs/{self.run_id}/materials/pick-orders",
            headers=self.analyst_headers,
            json={"request_key": self.key_prefix + "A", "shift": "早班"},
        )
        self.assertEqual(retry.status_code, 201)
        self.assertTrue(retry.json()["replayed"])
        self.assertEqual(retry.json()["id"], order1["id"])
        self.assertEqual(snapshot(), after_first)

        # 后班按余料重配，限用已签配方。
        second = self.client.post(
            f"/api/runs/{self.run_id}/materials/pick-orders",
            headers=self.analyst_headers,
            json={"request_key": self.key_prefix + "B", "shift": "晚班",
                  "reconfigure": True},
        )
        self.assertEqual(second.status_code, 201, second.text)
        order2 = second.json()
        self.assertEqual(order2["allocation_mode"], "reconfigure")
        after_second = snapshot()
        self.assertEqual(
            sum(after_first[k] - after_second.get(k, 0) for k in after_first),
            order2["piece_count"] * 2,
        )
        self.assertTrue(all(v >= 0 for v in after_second.values()))

        # 后班重配限用各件已签配方；同一首件可因用料不同而再次进入清单。
        approvals = self.client.get(
            f"/api/runs/{self.run_id}/materials/approvals",
            headers=self.analyst_headers,
        ).json()
        signed = {a["piece_id"]: (a["plate_code"], a["ink_code"]) for a in approvals}
        for order in (order1, order2):
            for detail in order["detail"]:
                self.assertEqual(
                    (detail["plate_code"], detail["ink_code"]),
                    signed[detail["piece_id"]],
                )
        # 两张单合计扣减与各自件数一致，且无超卖。
        self.assertEqual(
            sum(before[k] - after_second.get(k, 0) for k in before),
            (order1["piece_count"] + order2["piece_count"]) * 2,
        )

    def test_concurrent_distinct_orders_never_oversell(self):
        self._approve_all(stride=3)
        from src.models.material import MaterialStock, PickOrder
        from sqlalchemy import select, func

        def snapshot():
            with self.Session() as session:
                return {(r.feature, r.code): r.available
                        for r in session.scalars(select(MaterialStock))}

        before = snapshot()
        errors = []

        def worker(index):
            try:
                resp = self.client.post(
                    f"/api/runs/{self.run_id}/materials/pick-orders",
                    headers=self.analyst_headers,
                    json={"request_key": f"{self.key_prefix}c{index:02d}",
                          "shift": "早班", "reconfigure": index % 2 == 1},
                )
                if resp.status_code != 201:
                    errors.append(resp.text)
            except Exception as exc:  # pragma: no cover - 并发失败时留痕
                errors.append(repr(exc))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])

        with self.Session() as session:
            orders = session.scalars(select(PickOrder)).all()
            current = snapshot()
            issued = sum(o.piece_count for o in orders)
            deducted = sum(before[k] - current.get(k, 0) for k in before)
            self.assertEqual(deducted, issued * 2)
            self.assertTrue(all(v >= 0 for v in current.values()))
            self.assertEqual(
                session.query(func.count(PickOrder.id)).scalar(),
                len({o.request_key for o in orders}),
            )

    def test_concurrent_same_request_key_deducts_once(self):
        self._approve_all(stride=1)
        from src.models.material import MaterialStock, PickOrder
        from sqlalchemy import select

        def snapshot():
            with self.Session() as session:
                return {(r.feature, r.code): r.available
                        for r in session.scalars(select(MaterialStock))}

        before = snapshot()
        responses, errors = [], []

        def worker():
            try:
                responses.append(self.client.post(
                    f"/api/runs/{self.run_id}/materials/pick-orders",
                    headers=self.analyst_headers,
                    json={"request_key": self.key_prefix + "same",
                          "shift": "晚班", "reconfigure": True},
                ))
            except Exception as exc:  # pragma: no cover
                errors.append(repr(exc))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertTrue(all(r.status_code == 201 for r in responses))
        with self.Session() as session:
            orders = session.query(PickOrder).filter(
                PickOrder.request_key == self.key_prefix + "same").all()
            self.assertEqual(len(orders), 1)
            winner = orders[0]
            after = snapshot()
            self.assertEqual(
                sum(before[k] - after.get(k, 0) for k in before),
                winner.piece_count * 2,
            )
            self.assertEqual(len({r.json()["id"] for r in responses}), 1)
            self.assertEqual(
                sum(1 for r in responses if r.json()["replayed"]),
                len(responses) - 1,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
