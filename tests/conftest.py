"""Never contact the real provider during tests, including background heartbeats."""

import asyncio

import httpx
import pytest

from translation_search.balance import BalanceMonitor


@pytest.fixture(autouse=True)
def mock_balance_transport(monkeypatch):
    def start(self):
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    json={
                        "is_available": True,
                        "balance_infos": [
                            {
                                "currency": "CNY",
                                "total_balance": "100",
                                "granted_balance": "0",
                                "topped_up_balance": "100",
                            }
                        ],
                    },
                )
            )
        )
        self.task = asyncio.create_task(self._run())

    monkeypatch.setattr(BalanceMonitor, "start", start)
