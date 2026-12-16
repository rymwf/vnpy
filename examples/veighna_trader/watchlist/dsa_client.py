"""Client for the DSA stock-screening HTTP API."""

from __future__ import annotations

import ipaddress
import time
from collections.abc import Callable
from threading import Event
from urllib.parse import urlsplit

import requests


class DsaApiError(RuntimeError):
    """Raised when DSA returns an unusable response."""


class DsaAuthenticationRequired(DsaApiError):
    """Raised when DSA requires an administrator session."""


class DsaApiClient:
    """Load DSA screening strategies and execute screening tasks."""

    def __init__(
        self,
        base_url: str,
        *,
        password: str = "",
        session: requests.Session | None = None,
        cancel_event: Event | None = None,
        request_timeout: float = 15.0,
        poll_interval: float = 1.0,
        task_timeout: float = 600.0,
    ) -> None:
        self.base_url = self._normalize_base_url(base_url)
        self.password = password
        self.session = session or requests.Session()
        self.cancel_event = cancel_event
        self.request_timeout = max(float(request_timeout), 1.0)
        self.poll_interval = max(float(poll_interval), 0.1)
        self.task_timeout = max(float(task_timeout), self.request_timeout)
        self._login_attempted = False

    @staticmethod
    def _normalize_base_url(value: str) -> str:
        cleaned = str(value or "").strip().rstrip("/")
        parsed = urlsplit(cleaned)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise DsaApiError("DSA 地址需要使用 http:// 或 https:// 开头。")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise DsaApiError("DSA 地址不能包含用户名、密码、查询参数或片段。")
        return cleaned

    def fetch_strategies(self) -> list[dict[str, object]]:
        """Return the active strategy catalog from DSA."""
        payload = self._request_json("GET", "/api/v1/screening/strategies")
        strategies = payload.get("strategies")
        if not isinstance(strategies, list):
            raise DsaApiError("DSA 返回的策略目录格式无效。")
        normalized = [item for item in strategies if isinstance(item, dict) and item.get("id")]
        if not normalized:
            raise DsaApiError("DSA 当前没有可用的选股策略。")
        return normalized

    def run_screening(
        self,
        strategy: str,
        *,
        max_results: int = 20,
        variant_seed: str = "",
        progress_callback: Callable[[str], None] | None = None,
    ) -> dict[str, object]:
        """Start an asynchronous DSA screening task and wait for its result."""
        strategy_id = str(strategy or "").strip()
        if not strategy_id:
            raise DsaApiError("请选择一个 DSA 选股策略。")
        result_count = int(max_results)
        if not 1 <= result_count <= 100:
            raise DsaApiError("DSA 返回数量必须在 1 到 100 之间。")

        accepted = self._request_json(
            "POST",
            "/api/v1/screening/screen/tasks",
            json={
                "market": "cn",
                "strategy": strategy_id,
                "max_results": result_count,
                "variant_seed": str(variant_seed or "")[:128],
            },
        )
        task_id = str(accepted.get("task_id") or "").strip()
        if not task_id:
            raise DsaApiError("DSA 没有返回选股任务编号。")

        deadline = time.monotonic() + self.task_timeout
        last_progress: tuple[object, object] | None = None
        while time.monotonic() < deadline:
            self._raise_if_cancelled()
            task = self._request_json(
                "GET",
                f"/api/v1/screening/screen/tasks/{task_id}",
            )
            status = str(task.get("status") or "").lower()
            progress = task.get("progress")
            message = task.get("message")
            progress_key = (progress, message)
            if progress_callback is not None and progress_key != last_progress:
                progress_callback(
                    f"DSA 选股进度 {progress}%" + (f"，{message}" if message else "")
                )
                last_progress = progress_key

            if status in {"completed", "complete", "success", "succeeded"}:
                result = task.get("result")
                if not isinstance(result, dict):
                    raise DsaApiError("DSA 选股任务已完成，但没有返回结果。")
                return result
            if status in {"failed", "error", "cancelled", "canceled"}:
                detail = str(task.get("error") or task.get("message") or "未知错误")
                raise DsaApiError(f"DSA 选股任务失败。{detail}")

            if self.cancel_event is not None:
                if self.cancel_event.wait(self.poll_interval):
                    self._raise_if_cancelled()
            else:
                time.sleep(self.poll_interval)

        raise DsaApiError(f"等待 DSA 选股结果超时，任务编号为 {task_id}。DSA 后台任务可能仍在运行。")

    def _request_json(self, method: str, path: str, **kwargs: object) -> dict[str, object]:
        self._raise_if_cancelled()
        response = self.session.request(
            method,
            f"{self.base_url}{path}",
            timeout=self.request_timeout,
            allow_redirects=False,
            **kwargs,
        )
        if response.status_code == 401:
            if not self.password:
                parsed = urlsplit(self.base_url)
                if parsed.scheme != "https" and not self._is_loopback(parsed.hostname or ""):
                    raise DsaApiError("远程 DSA 服务要求管理员认证，请改用 HTTPS 地址。")
                raise DsaAuthenticationRequired("DSA 已启用管理员认证。")
            if self._login_attempted:
                raise DsaApiError("DSA 管理员登录失败，请检查密码。")
            self._login()
            self._raise_if_cancelled()
            response = self.session.request(
                method,
                f"{self.base_url}{path}",
                timeout=self.request_timeout,
                allow_redirects=False,
                **kwargs,
            )
            if response.status_code == 401:
                self.password = ""
                raise DsaApiError("DSA 管理员登录失败，请检查密码。")

        if 300 <= response.status_code < 400:
            raise DsaApiError("DSA API 地址发生重定向，请填写最终服务地址。")
        if response.status_code >= 400:
            raise DsaApiError(self._response_error(response))
        try:
            payload = response.json()
        except ValueError as exc:
            raise DsaApiError("DSA 返回的内容不是有效 JSON。") from exc
        if not isinstance(payload, dict):
            raise DsaApiError("DSA 返回的数据格式无效。")
        return payload

    def _login(self) -> None:
        self._raise_if_cancelled()
        self._login_attempted = True
        parsed = urlsplit(self.base_url)
        if parsed.scheme != "https" and not self._is_loopback(parsed.hostname or ""):
            raise DsaApiError("管理员密码只会通过 HTTPS 或本机连接发送。")
        response = self.session.post(
            f"{self.base_url}/api/v1/auth/login",
            json={"password": self.password},
            timeout=self.request_timeout,
            allow_redirects=False,
        )
        if 300 <= response.status_code < 400:
            raise DsaApiError("DSA 登录地址发生重定向，请填写最终服务地址。")
        if response.status_code >= 400:
            raise DsaApiError(self._response_error(response))

    def _raise_if_cancelled(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise DsaApiError("DSA 请求已取消。")

    @staticmethod
    def _is_loopback(hostname: str) -> bool:
        if hostname.lower() == "localhost":
            return True
        try:
            return ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            return False

    @staticmethod
    def _response_error(response: requests.Response) -> str:
        message = ""
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            detail = payload.get("detail")
            if isinstance(detail, dict):
                message = str(detail.get("message") or detail.get("error") or "")
            elif detail:
                message = str(detail)
            else:
                message = str(payload.get("message") or payload.get("error") or "")
        if not message:
            message = str(getattr(response, "reason", "请求失败") or "请求失败")
        return f"DSA API 返回 HTTP {response.status_code}。{message}"
