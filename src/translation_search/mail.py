"""Send active operational alerts with the locally authorized Agent Mail CLI."""

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))
ALERT_TEXT = {
    "backup_key_active": ("服务已切换至备用密钥", "请检查主账户密钥和余额。"),
    "upstream_unavailable": ("搜索上游连续失败", "请检查上游服务状态与网络连接。"),
    "circuit_open": ("搜索服务已触发熔断", "服务将在冷却后自动探测，请检查上游状态。"),
    "cache_unavailable": ("搜索缓存不可用", "查询将直接访问上游，请检查缓存存储。"),
    "cache_write_unavailable": ("搜索缓存写入失败", "查询结果已保留，请检查磁盘空间与权限。"),
    "telemetry_storage_unavailable": ("运行数据存储不可用", "请检查磁盘空间与数据库权限。"),
    "runtime_config_invalid": ("运行配置无效", "请检查并更新服务配置。"),
    "api_key_missing": ("没有可用的搜索密钥", "请配置有效的上游 API 密钥。"),
    "mail_integration_test": ("告警邮件接入测试", "这是一封测试邮件，无需处理。"),
}
for slot, label in (("main", "主账户"), ("backup", "备用账户")):
    ALERT_TEXT[slot + "_key_rejected"] = (
        label + "密钥被上游拒绝", "请检查该账户的密钥、权限和余额。"
    )
    ALERT_TEXT[slot + "_balance_low"] = (label + "余额不足预警", "请及时为该账户充值。")
    ALERT_TEXT[slot + "_balance_unavailable"] = (
        label + "无可用余额", "请为该账户充值并确认账户可用状态。"
    )
    ALERT_TEXT[slot + "_balance_check_failed"] = (
        label + "余额检查失败", "请检查该账户的密钥与余额查询服务。"
    )


def format_alert(code, alert):
    title, action = ALERT_TEXT.get(code, ("服务出现告警", "请登录运行面板检查详情。"))
    since = datetime.fromtimestamp(alert["since"], BEIJING).strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        title, "", "服务：Translation Search", f"发生时间：{since}（北京时间 UTC+8）",
    ]
    if alert.get("slot"):
        label = {"main": "主账户", "backup": "备用账户"}.get(alert["slot"], alert["slot"])
        lines.append(f"受影响账户：{label}")
    if alert.get("status") is not None:
        lines.append(f"上游 HTTP 状态：{alert['status']}")
    lines.extend(["", f"建议处理：{action}", "可在服务的 /dashboard 运行面板查看当前状态。",
                  "", f"告警代码：{code}"])
    return f"[Translation Search 告警] {title}", "\n".join(lines)


class AlertMailer:
    def __init__(self, settings, ops, network_ready=lambda: True):
        self.settings = settings
        self.ops = ops
        self.task = None
        self.sent = {}
        self.retry_at = {}
        self.next_send = 0
        self.network_ready = network_ready

    def start(self):
        if self.settings.alert_email_to:
            self.task = asyncio.create_task(self._run())

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def _run(self):
        while True:
            await self.check()
            await asyncio.sleep(1)

    async def check(self):
        # Pause both new sends and retries without marking alerts as delivered.
        if not self.network_ready():
            return
        # Only active alerts are retained, so memory and pending work stay bounded.
        alerts = {
            code: dict(alert) for code, alert in self.ops.alerts.items()
            if code != "alert_email_delivery_failed"
        }
        self.sent = {code: since for code, since in self.sent.items() if code in alerts}
        self.retry_at = {code: at for code, at in self.retry_at.items() if code in alerts}
        failed = False
        for code, alert in alerts.items():
            if not self.network_ready():
                return
            if self.sent.get(code) == alert["since"]:
                continue
            if code == "cache_write_unavailable":
                now = time.time()
                if now - alert["since"] < self.settings.alert_cache_write_delay:
                    continue
                last_sent = self.ops.mail_last_sent.get(code)
                if (last_sent is not None
                        and now - last_sent < self.settings.alert_cache_write_cooldown):
                    continue
            if time.monotonic() < self.retry_at.get(code, 0):
                failed = True
                continue
            # An alert may have recovered while another email was being sent.
            if self.ops.alerts.get(code, {}).get("since") != alert["since"]:
                continue
            if time.monotonic() < self.next_send:
                return
            self.next_send = time.monotonic() + 10
            try:
                await self.send(code, alert)
            except (OSError, TimeoutError, RuntimeError):
                failed = True
                self.retry_at[code] = time.monotonic() + self.settings.alert_mail_retry_interval
                self.ops.alert("alert_email_delivery_failed")
            else:
                self.sent[code] = alert["since"]
                if code == "cache_write_unavailable":
                    self.ops.mail_last_sent[code] = time.time()
                self.retry_at.pop(code, None)
                self.ops.event("alert_email_sent")
        if not failed:
            self.ops.resolve("alert_email_delivery_failed")

    async def send(self, code, alert):
        # Pass an argument array, never a shell command. Never send raw errors,
        # queries, provider bodies, runtime config or credentials.
        subject, body = format_alert(code, alert)
        process = await asyncio.create_subprocess_exec(
            self.settings.alert_mail_cli, "message", "+send",
            "--to", self.settings.alert_email_to,
            "--subject", subject,
            "--body", body, "--body-format", "plain", "--confirmed",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(self.settings.alert_mail_timeout):
                output, _ = await process.communicate()
            if process.returncode:
                raise RuntimeError("Mail delivery failed")
            try:
                response = json.loads(output)
            except (ValueError, UnicodeError):
                raise RuntimeError("Invalid mail delivery response") from None
            if not isinstance(response, dict) or response.get("ok") is not True:
                raise RuntimeError("Mail was not accepted")
            data = response.get("data")
            if not isinstance(data, dict) or data.get("queued") is not True:
                raise RuntimeError("Mail was not queued")
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
