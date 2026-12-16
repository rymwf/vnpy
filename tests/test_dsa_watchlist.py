"""Tests for the optional DSA screening API integration."""

import os
from threading import Event
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from examples.veighna_trader.watchlist import WatchlistEngine
from examples.veighna_trader.watchlist.dsa_client import (
    DsaApiClient,
    DsaApiError,
    DsaAuthenticationRequired,
)
from examples.veighna_trader.watchlist.ui import DSA_COLUMNS, DsaScreeningWorker, WatchlistWidget
from vnpy.trader.ui import QtCore, QtWidgets


class FakeResponse:
    def __init__(self, status_code: int, payload: dict, reason: str = "") -> None:
        self.status_code = status_code
        self.payload = payload
        self.reason = reason

    def json(self) -> dict:
        return self.payload


class FakeSession:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = list(responses)
        self.requests: list[tuple[str, str, dict]] = []
        self.posts: list[tuple[str, dict]] = []

    def request(self, method: str, url: str, **kwargs) -> FakeResponse:
        self.requests.append((method, url, kwargs))
        return self.responses.pop(0)

    def post(self, url: str, **kwargs) -> FakeResponse:
        self.posts.append((url, kwargs))
        return FakeResponse(200, {"ok": True})


class DsaApiClientTest(TestCase):
    def test_fetch_strategies_uses_screening_catalog(self) -> None:
        session = FakeSession([
            FakeResponse(200, {"enabled": True, "strategies": [{"id": "dual_low", "name": "双低选股"}]}),
        ])
        client = DsaApiClient("http://localhost:8000/", session=session)

        strategies = client.fetch_strategies()

        self.assertEqual(strategies[0]["id"], "dual_low")
        self.assertEqual(session.requests[0][1], "http://localhost:8000/api/v1/screening/strategies")

    def test_run_screening_submits_and_polls_task(self) -> None:
        session = FakeSession([
            FakeResponse(202, {"task_id": "task-1", "status": "pending"}),
            FakeResponse(200, {"status": "running", "progress": 50, "message": "计算因子"}),
            FakeResponse(200, {"status": "completed", "result": {"strategy": "dual_low", "candidates": []}}),
        ])
        progress: list[str] = []
        client = DsaApiClient(
            "http://127.0.0.1:8000",
            session=session,
            poll_interval=0.1,
            task_timeout=2,
        )

        result = client.run_screening(
            "dual_low",
            max_results=5,
            variant_seed="stable-run-seed",
            progress_callback=progress.append,
        )

        self.assertEqual(result["strategy"], "dual_low")
        self.assertIn("DSA 选股进度 50%", progress[0])
        self.assertEqual(session.requests[0][0], "POST")
        self.assertEqual(session.requests[0][2]["json"], {
            "market": "cn",
            "strategy": "dual_low",
            "max_results": 5,
            "variant_seed": "stable-run-seed",
        })

    def test_authentication_prompt_and_login_retry(self) -> None:
        session = FakeSession([
            FakeResponse(401, {"error": "unauthorized"}),
            FakeResponse(200, {"enabled": True, "strategies": [{"id": "dual_low"}]}),
        ])
        client = DsaApiClient("http://localhost:8000", password="secret", session=session)

        strategies = client.fetch_strategies()

        self.assertEqual(len(strategies), 1)
        self.assertEqual(session.posts[0][1]["json"], {"password": "secret"})

    def test_invalid_password_is_discarded_after_login_retry(self) -> None:
        session = FakeSession([
            FakeResponse(401, {"error": "unauthorized"}),
            FakeResponse(401, {"error": "unauthorized"}),
        ])
        client = DsaApiClient("http://localhost:8000", password="wrong", session=session)

        with self.assertRaisesRegex(DsaApiError, "管理员登录失败"):
            client.fetch_strategies()
        self.assertEqual(client.password, "")

    def test_missing_password_requests_authentication(self) -> None:
        session = FakeSession([FakeResponse(401, {"error": "unauthorized"})])
        client = DsaApiClient("http://127.0.0.1:8000", session=session)

        with self.assertRaises(DsaAuthenticationRequired):
            client.fetch_strategies()

    def test_cancelled_request_does_not_contact_dsa(self) -> None:
        session = FakeSession([])
        cancel_event = Event()
        cancel_event.set()
        client = DsaApiClient(
            "http://127.0.0.1:8000",
            session=session,
            cancel_event=cancel_event,
        )

        with self.assertRaisesRegex(DsaApiError, "已取消"):
            client.fetch_strategies()
        self.assertEqual(session.requests, [])

    def test_password_is_not_sent_to_remote_plain_http(self) -> None:
        session = FakeSession([FakeResponse(401, {"error": "unauthorized"})])
        client = DsaApiClient("http://192.0.2.10:8000", password="secret", session=session)

        with self.assertRaisesRegex(DsaApiError, "HTTPS 或本机"):
            client.fetch_strategies()
        self.assertEqual(session.posts, [])

    def test_remote_plain_http_auth_does_not_prompt_for_password(self) -> None:
        session = FakeSession([FakeResponse(401, {"error": "unauthorized"})])
        client = DsaApiClient("http://192.0.2.10:8000", session=session)

        with self.assertRaisesRegex(DsaApiError, "改用 HTTPS"):
            client.fetch_strategies()


class DsaWatchlistStorageTest(TestCase):
    def test_save_read_and_list_dsa_run(self) -> None:
        engine = WatchlistEngine(Mock(), Mock())
        with TemporaryDirectory() as directory:
            engine.directory = Path(directory)
            key = engine.save_dsa_run(
                {
                    "strategy": "dual_low",
                    "snapshot_source": "sina",
                    "candidates": [{"code": "600000", "score": 71.0}],
                },
                strategy_id="dual_low",
                strategy_name="双低选股",
            )

            runs = engine.dsa_runs()
            payload = engine.read_dsa_run(key)

        self.assertEqual(runs[0]["key"], key)
        self.assertIn("双低选股", runs[0]["label"])
        self.assertEqual(payload["response"]["candidates"][0]["code"], "600000")

    def test_read_dsa_run_rejects_path_traversal(self) -> None:
        engine = WatchlistEngine(Mock(), Mock())
        with self.assertRaises(ValueError):
            engine.read_dsa_run("../outside.json")


class DsaWatchlistWidgetTest(TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with patch.dict(os.environ, QT_QPA_PLATFORM="offscreen"):
            cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_load_saved_dsa_candidate_table(self) -> None:
        engine = WatchlistEngine(Mock(), Mock())
        with TemporaryDirectory() as directory:
            engine.directory = Path(directory)
            key = engine.save_dsa_run(
                {
                    "strategy": "dual_low",
                    "snapshot_source": "sina",
                    "ranking_mode": "factor",
                    "candidates": [{
                        "rank": 1,
                        "code": "600000",
                        "name": "浦发银行",
                        "score": 71.2,
                        "screen_score": 68.5,
                        "price": 10.38,
                        "change_pct": 1.2,
                        "industry": "银行",
                        "risk_level": "low",
                        "risk_flags": [],
                        "factor_scores": {"value": 72.0, "stability": 66.0},
                        "reason": "估值适中，流动性充足",
                    }],
                },
                strategy_id="dual_low",
                strategy_name="双低选股",
            )
            main_engine = Mock()
            main_engine.get_engine.return_value = engine
            widget = WatchlistWidget(main_engine, Mock())
            self.addCleanup(widget.close)

            with QtCore.QSignalBlocker(widget.mode):
                widget.mode.setCurrentIndex(widget.mode.findData("dsa"))
            widget._update_mode_controls()
            widget.load_dsa_run(key)

            self.assertEqual(widget.model.horizontalHeaderItem(0).text(), DSA_COLUMNS["rank"])
            self.assertEqual(widget.proxy.rowCount(), 1)
            self.assertEqual(widget.proxy.index(0, 1).data(), "600000")
            self.assertEqual(widget.proxy.index(0, 3).data(), "71.20")
            self.assertIn("浦发银行", widget.proxy.index(0, 2).data())

            widget.search.setText("浦发")
            self.assertEqual(widget.proxy.rowCount(), 1)
            widget.search.setText("银行")
            self.assertEqual(widget.proxy.rowCount(), 1)
            widget.search.setText("不存在")
            self.assertEqual(widget.proxy.rowCount(), 0)

    def test_worker_cancel_sets_request_cancellation_event(self) -> None:
        worker = DsaScreeningWorker("strategies", "http://127.0.0.1:8000")
        worker.cancel()
        self.assertTrue(worker.cancel_event.is_set())
