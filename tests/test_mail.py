import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from test_service import running, settings

from translation_search.mail import AlertMailer, format_alert
from translation_search.operations import Operations


def mailer(tmp_path):
    config = settings(tmp_path, alert_email_to="ops@example.com")
    return AlertMailer(config, Operations(tmp_path / "ops.sqlite3"))


def test_readable_email_content():
    subject, body = format_alert("main_key_rejected", {
        "since": 0, "slot": "main", "status": 402, "secret": "never-send",
    })
    assert "主账户密钥被上游拒绝" in subject
    assert "1970-01-01 08:00:00（北京时间 UTC+8）" in body
    assert "受影响账户：主账户" in body
    assert "上游 HTTP 状态：402" in body
    assert "建议处理：" in body
    assert "告警代码：main_key_rejected" in body
    assert "since_unix" not in body
    assert "never-send" not in body
    _, unknown = format_alert("future_alert", {"since": 0})
    assert "告警代码：future_alert" in unknown
    assert "None" not in unknown


async def test_pause_sends_and_retries_until_network_recovers(tmp_path):
    m = mailer(tmp_path)
    m.network_ready = lambda: False
    m.send = AsyncMock()
    m.ops.alert("circuit_open")
    m.ops.alert("cache_unavailable")
    m.retry_at["circuit_open"] = 0
    await m.check()
    m.send.assert_not_awaited()
    assert not m.sent and m.next_send == 0
    assert "alert_email_delivery_failed" not in m.ops.alerts
    m.ops.resolve("cache_unavailable")
    m.network_ready = lambda: True
    await m.check()
    m.send.assert_awaited_once()
    assert m.send.call_args.args[0] == "circuit_open"


@pytest.mark.parametrize("state,ready", [
    ({}, False),
    ({"network_reachable": False, "checked_at": time.time()}, False),
    ({"network_reachable": True, "checked_at": 1}, False),
    ({"network_reachable": True, "checked_at": time.time(), "status": "ok"}, True),
    ({"network_reachable": True, "checked_at": time.time(),
      "status": "authentication_error"}, True),
])
async def test_mail_uses_fresh_network_heartbeat(tmp_path, state, ready):
    async with running(settings(tmp_path), lambda r: None) as s:
        await s.balance.close()
        s.balance.states = {"main": state}
        assert s.mailer.network_ready() is ready
        s.settings.deepseek_backup_api_key = s.settings.deepseek_api_key
        s.balance.states["backup"] = {"network_reachable": False, "checked_at": time.time()}
        assert not s.mailer.network_ready()


async def test_network_gate_without_configured_heartbeat(tmp_path):
    async with running(settings(tmp_path), lambda r: None) as s:
        await s.balance.close()
        s.settings.deepseek_api_key = type(s.settings.deepseek_api_key)("")
        assert not s.mailer.network_ready()


async def test_new_repeated_recovered_and_restored_alerts(tmp_path):
    m = mailer(tmp_path)
    m.send = AsyncMock()
    m.ops.alert("main_balance_low", slot="main")
    await m.check()
    m.ops.alert("main_balance_low", slot="main")
    await m.check()
    assert m.send.await_count == 1
    m.ops.resolve("main_balance_low")
    m.ops.alert("main_balance_low", slot="main")
    m.next_send = 0
    await m.check()
    assert m.send.await_count == 2
    # A fresh service also reports an alert restored from operational storage.
    restored = AlertMailer(m.settings, m.ops)
    restored.send = AsyncMock()
    await restored.check()
    restored.send.assert_awaited_once()


async def test_failed_send_is_throttled_and_does_not_recurse(tmp_path):
    m = mailer(tmp_path)
    m.send = AsyncMock(side_effect=OSError("must not leak credentials"))
    m.ops.alert("circuit_open")
    await m.check()
    assert "alert_email_delivery_failed" in m.ops.alerts
    await m.check()
    assert m.send.await_count == 1
    assert "must not leak" not in str(m.ops.events)
    m.send.side_effect = None
    m.retry_at.clear()
    m.next_send = 0
    await m.check()
    assert "alert_email_delivery_failed" not in m.ops.alerts
    assert m.send.await_count == 2


async def test_delivery_is_globally_paced(tmp_path):
    m = mailer(tmp_path)
    m.send = AsyncMock()
    for code in ("circuit_open", "main_balance_low", "cache_unavailable"):
        m.ops.alert(code)
    await m.check()
    await m.check()
    assert m.send.await_count == 1
    m.next_send = 0
    await m.check()
    assert m.send.await_count == 2


async def test_transient_cache_write_failure_does_not_email(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    m = mailer(tmp_path)
    m.send = AsyncMock()
    m.ops.alert("cache_write_unavailable")
    clock[0] += 299
    await m.check()
    m.send.assert_not_awaited()
    assert "cache_write_unavailable" in m.ops.alerts
    m.ops.resolve("cache_write_unavailable")
    clock[0] += 10
    await m.check()
    m.send.assert_not_awaited()


async def test_sustained_cache_failure_and_cooldown_survive_restart(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    m = mailer(tmp_path)
    m.send = AsyncMock()
    await m.ops.open()
    try:
        m.ops.alert("cache_write_unavailable")
        clock[0] += 300
        await m.check()
        m.send.assert_awaited_once()
        # A recovery followed by a new persistent failure stays quiet in cooldown.
        m.ops.resolve("cache_write_unavailable")
        clock[0] += 1
        m.ops.alert("cache_write_unavailable")
        clock[0] += 300
        m.next_send = 0
        await m.check()
        assert m.send.await_count == 1
    finally:
        await m.ops.close()
    restored = Operations(m.ops.path)
    await restored.open()
    try:
        after_restart = AlertMailer(m.settings, restored)
        after_restart.send = AsyncMock()
        await after_restart.check()
        after_restart.send.assert_not_awaited()
        clock[0] = 1300 + 86400
        await after_restart.check()
        after_restart.send.assert_awaited_once()
        # A continuous incident does not become a daily reminder.
        clock[0] += 86400
        after_restart.next_send = 0
        await after_restart.check()
        assert after_restart.send.await_count == 1
    finally:
        await restored.close()


async def test_cache_delay_does_not_delay_critical_alerts(tmp_path):
    m = mailer(tmp_path)
    m.send = AsyncMock()
    m.ops.alert("cache_write_unavailable")
    m.ops.alert("main_key_rejected")
    await m.check()
    m.send.assert_awaited_once()
    assert m.send.call_args.args[0] == "main_key_rejected"


async def test_failed_cache_email_retries_without_starting_cooldown(tmp_path):
    m = mailer(tmp_path)
    m.ops.alert("cache_write_unavailable")
    m.ops.alerts["cache_write_unavailable"]["since"] -= 300
    m.send = AsyncMock(side_effect=OSError("offline"))
    await m.check()
    assert "cache_write_unavailable" not in m.ops.mail_last_sent
    assert "alert_email_delivery_failed" in m.ops.alerts
    m.send.side_effect = None
    m.retry_at.clear()
    m.next_send = 0
    await m.check()
    assert "cache_write_unavailable" in m.ops.mail_last_sent
    assert "alert_email_delivery_failed" not in m.ops.alerts


@pytest.mark.parametrize("output,exit_code", [
    (b'{"ok": true, "data": {"queued": true}}', 0),
    (b'{"ok": true, "data": {"confirmation_required": true}}', 0),
    (b'{"ok": false}', 0),
    (b'not json', 0),
    (b'{"ok": true, "data": {"queued": true}}', 3),
])
async def test_cli_response_and_safe_arguments(tmp_path, monkeypatch, output, exit_code):
    m = mailer(tmp_path)
    process = AsyncMock()
    process.returncode = exit_code
    process.communicate.return_value = (output, None)
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    alert = {"since": 123, "slot": "main", "status": 402, "secret": "never-send"}
    if exit_code == 0 and b'"queued": true' in output:
        await m.send("main_key_rejected", alert)
    else:
        with pytest.raises(RuntimeError):
            await m.send("main_key_rejected", alert)
    args = spawn.call_args.args
    assert args[:3] == ("agently-cli", "message", "+send")
    assert "--confirmed" in args
    assert "never-send" not in str(args)


async def test_cli_timeout_reaps_process(tmp_path, monkeypatch):
    m = mailer(tmp_path)
    m.settings.alert_mail_timeout = 0.01
    process = AsyncMock()
    process.returncode = None
    process.kill = lambda: setattr(process, "returncode", -9)

    async def communicate():
        await asyncio.Event().wait()

    process.communicate.side_effect = communicate
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(TimeoutError):
        await m.send("circuit_open", {"since": 123})
    process.wait.assert_awaited_once()
    assert process.returncode == -9


async def test_shutdown_cancels_and_reaps_sender(tmp_path, monkeypatch):
    m = mailer(tmp_path)
    entered = asyncio.Event()
    process = AsyncMock()
    process.returncode = None
    process.kill = lambda: setattr(process, "returncode", -9)

    async def communicate():
        entered.set()
        await asyncio.Event().wait()

    process.communicate.side_effect = communicate
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    m.ops.alert("circuit_open")
    m.start()
    async with asyncio.timeout(1):
        await entered.wait()
        await m.close()
    assert m.task.done()
    assert process.returncode == -9
    process.wait.assert_awaited_once()


async def test_service_lifecycle_disabled_by_default(tmp_path):
    async with running(settings(tmp_path), lambda r: None) as service:
        assert service.mailer.task is None


async def test_service_lifecycle_enabled(tmp_path, monkeypatch):
    delivered = asyncio.Event()
    send = AsyncMock(side_effect=lambda *args: delivered.set())
    monkeypatch.setattr(AlertMailer, "send", send)
    async with running(settings(tmp_path, alert_email_to="ops@example.com"), lambda r: None) as s:
        assert s.mailer.task is not None
        s.ops.alert("main_key_rejected", status=402, slot="main")
        async with asyncio.timeout(2):
            await delivered.wait()
    assert s.mailer.task.done()
