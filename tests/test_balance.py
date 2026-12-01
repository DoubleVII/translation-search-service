import asyncio

import httpx
from test_service import running, settings

from translation_search.balance import BalanceMonitor


def payload(amount="100", currency="CNY", available=True):
    return {
        "is_available": available,
        "balance_infos": [
            {
                "currency": currency,
                "total_balance": amount,
                "granted_balance": "0",
                "topped_up_balance": amount,
            }
        ],
    }


async def monitor(service, handler):
    await service.balance.close()
    service.balance = BalanceMonitor(service)
    service.balance.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return service.balance


async def test_low_balance_recovery_and_network_failure(tmp_path):
    response = httpx.Response(200, json=payload("5"))
    failed = False

    def handler(request):
        assert request.url.path == "/user/balance"
        assert request.headers["Authorization"] == "Bearer test-not-real"
        if failed:
            raise httpx.ConnectError("must not leak secrets")
        return response

    async with running(settings(tmp_path), lambda r: None) as s:
        m = await monitor(s, handler)
        await m.check()
        assert "main_balance_low" in s.ops.alerts
        assert m.snapshot()["main"]["network_reachable"]
        failed = True
        await m.check()
        assert m.snapshot()["main"]["status"] == "network_error"
        assert m.snapshot()["main"]["balance_infos"][0]["total_balance"] == "5"
        assert "main_balance_low" in s.ops.alerts
        assert "main_balance_check_failed" in s.ops.alerts
        failed = False
        response = httpx.Response(200, json=payload("100"))
        await m.check()
        assert "main_balance_low" not in s.ops.alerts
        assert "main_balance_check_failed" not in s.ops.alerts
        assert m.snapshot()["backup"]["status"] == "unconfigured"
        assert s.failures == 0


async def test_usd_unavailable_and_malformed_response(tmp_path):
    response = httpx.Response(200, json=payload("1", "USD", False))
    async with running(settings(tmp_path), lambda r: None) as s:
        m = await monitor(s, lambda r: response)
        await m.check()
        assert {"main_balance_low", "main_balance_unavailable"} <= s.ops.alerts.keys()
        for data in (
            payload("NaN"),
            {"is_available": True, "balance_infos": []},
            [],
            payload("infinity"),
            payload("100", "OTHER"),
        ):
            response = httpx.Response(200, json=data)
            await m.check()
            assert m.snapshot()["main"]["status"] == "invalid_response"
        response = httpx.Response(401, json={"error": "secret"})
        await m.check()
        assert m.snapshot()["main"]["network_reachable"]
        assert m.snapshot()["main"]["status"] == "authentication_error"
        assert s.active_slot == "main"


async def test_changed_key_discards_old_response(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()

    async def handler(request):
        entered.set()
        await release.wait()
        return httpx.Response(200, json=payload("1"))

    async with running(settings(tmp_path), lambda r: None) as s:
        m = await monitor(s, handler)
        task = asyncio.create_task(m.check())
        await entered.wait()
        await s.update_runtime({"deepseek_api_key": "new-key"})
        release.set()
        await task
        assert m.snapshot()["main"]["status"] == "pending"
        assert "main_balance_low" not in s.ops.alerts


async def test_timeout_is_bounded_and_backup_checked(tmp_path):
    async def handler(request):
        if request.headers["Authorization"] == "Bearer backup":
            return httpx.Response(200, json=payload("100"))
        await asyncio.sleep(1)

    async with running(
        settings(tmp_path, deepseek_backup_api_key="backup", balance_check_timeout=0.01),
        lambda r: None,
    ) as s:
        m = await monitor(s, handler)
        await asyncio.wait_for(m.check(), 0.5)
        assert m.snapshot()["main"]["status"] == "network_error"
        assert m.snapshot()["backup"]["status"] == "ok"


async def test_funded_currency_clears_persisted_false_alarm(tmp_path):
    data = payload("750", "CNY")
    data["balance_infos"].extend(payload("0", "USD")["balance_infos"])
    async with running(settings(tmp_path, deepseek_backup_api_key="backup"), lambda r: None) as s:
        m = await monitor(s, lambda r: httpx.Response(200, json=data))
        for slot in ("main", "backup"):
            s.ops.alert(slot + "_balance_low", slot=slot)
        await m.check()
        for slot in ("main", "backup"):
            assert slot + "_balance_low" not in s.ops.alerts
            assert not m.snapshot()[slot]["low"]
            assert m.snapshot()[slot]["status"] == "ok"
        data["balance_infos"][0]["total_balance"] = "10"
        await m.check()
        assert "main_balance_low" in s.ops.alerts
        assert "backup_balance_low" in s.ops.alerts
        # Either currency being funded is enough, independent of response order.
        data["balance_infos"][1]["total_balance"] = "50"
        data["balance_infos"].reverse()
        await m.check()
        assert "main_balance_low" not in s.ops.alerts
        assert "backup_balance_low" not in s.ops.alerts
