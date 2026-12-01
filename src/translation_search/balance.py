"""Independent, bounded balance polling; never changes search routing or its circuit."""

import asyncio
import time
from decimal import Decimal, InvalidOperation

import httpx


class BalanceMonitor:
    def __init__(self, service):
        self.service = service
        self.states = {}
        self.wake = asyncio.Event()
        self.task = None
        self.client = None
        self.revision = 0

    def start(self):
        self.client = httpx.AsyncClient(trust_env=self.service.settings.trust_env)
        self.task = asyncio.create_task(self._run())

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.client:
            await self.client.aclose()

    def changed(self):
        self.revision += 1
        self.states.clear()
        self.wake.set()

    def snapshot(self):
        result = {}
        for slot in ("main", "backup"):
            state = dict(self.states.get(slot, {"status": "pending"}))
            state["stale"] = bool(
                state.get("last_success")
                and time.time() - state["last_success"]
                > self.service.settings.balance_check_interval * 2
            )
            result[slot] = state
        return result

    def mail_network_ready(self):
        """Require fresh network reachability for every configured heartbeat."""
        configured = [slot for slot in ("main", "backup") if self._key(slot)]
        if not configured:
            return False
        now = time.time()
        return all(
            self.states.get(slot, {}).get("network_reachable") is True
            and now - self.states[slot].get("checked_at", 0)
            <= self.service.settings.balance_check_interval * 2
            for slot in configured
        )

    async def _run(self):
        while True:
            self.wake.clear()
            await self.check()
            try:
                await asyncio.wait_for(
                    self.wake.wait(), self.service.settings.balance_check_interval
                )
            except TimeoutError:
                pass

    async def check(self):
        await asyncio.gather(*(self._check_slot(slot) for slot in ("main", "backup")))

    def _key(self, slot):
        settings = self.service.settings
        return (
            settings.deepseek_api_key if slot == "main" else settings.deepseek_backup_api_key
        ).get_secret_value()

    async def _check_slot(self, slot):
        revision = self.revision
        key = self._key(slot)
        ops, settings = self.service.ops, self.service.settings
        codes = [
            slot + suffix
            for suffix in ("_balance_check_failed", "_balance_low", "_balance_unavailable")
        ]
        if not key:
            self.states[slot] = {"status": "unconfigured"}
            for code in codes:
                ops.resolve(code)
            return
        state = {**self.states.get(slot, {}), "checked_at": time.time()}
        started = time.monotonic()
        status = None
        try:
            async with asyncio.timeout(settings.balance_check_timeout):
                response = await self.client.get(
                    settings.balance_url,
                    headers={"Authorization": "Bearer " + key},
                    timeout=settings.balance_check_timeout,
                )
                status = response.status_code
                state["network_reachable"] = True
                if status != 200:
                    state["status"] = (
                        "authentication_error" if status in (401, 403) else "http_error"
                    )
                    raise ValueError("http_error")
                payload = response.json()
                if not isinstance(payload, dict) or type(payload.get("is_available")) is not bool:
                    raise ValueError("invalid_payload")
                rows = payload.get("balance_infos")
                if not isinstance(rows, list) or not rows:
                    raise ValueError("invalid_payload")
                clean = []
                for row in rows:
                    if not isinstance(row, dict) or row.get("currency") not in ("CNY", "USD"):
                        raise ValueError("invalid_currency")
                    item = {"currency": row["currency"]}
                    for field in ("total_balance", "granted_balance", "topped_up_balance"):
                        value = row.get(field)
                        if not isinstance(value, str) or len(value) > 64:
                            raise ValueError("invalid_amount")
                        amount = Decimal(value)
                        if not amount.is_finite():
                            raise ValueError("invalid_amount")
                        item[field] = str(amount)
                    threshold = getattr(settings, "balance_low_" + row["currency"].lower())
                    item["low"] = Decimal(item["total_balance"]) <= Decimal(str(threshold))
                    item["threshold"] = str(threshold)
                    clean.append(item)
                state.update(
                    status="ok",
                    balance_infos=clean,
                    # A funded currency can keep the account usable even if another is zero.
                    low=all(item["low"] for item in clean),
                    is_available=payload["is_available"],
                    last_success=time.time(),
                )
        except (httpx.TransportError, TimeoutError):
            state.update(status="network_error", network_reachable=False)
        except (ValueError, InvalidOperation):
            if status == 200:
                state["status"] = "invalid_response"
        # Never publish a response for a replaced credential or changed polling configuration.
        if key != self._key(slot) or revision != self.revision:
            return
        state.update(http_status=status, latency_seconds=time.monotonic() - started)
        self.states[slot] = state
        if state["status"] != "ok":
            ops.alert(codes[0], status=status, slot=slot)
            return  # Preserve existing low-balance alerts and last known values on failure.
        ops.resolve(codes[0])
        for code, active in ((codes[1], state["low"]), (codes[2], not state["is_available"])):
            if active:
                ops.alert(code, slot=slot)
            else:
                ops.resolve(code)
