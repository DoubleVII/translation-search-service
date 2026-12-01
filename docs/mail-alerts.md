# 告警邮件

通过 [Agent Mail CLI 官方教程](https://agent.qq.com/doc/cli-setup.md) 安装
`@tencent-qqmail/agently-cli`，以运行服务的同一系统用户执行
`agently-cli auth login` 并完成浏览器授权，使用 `agently-cli +me` 验证。
CLI 凭据由 CLI 管理，不需要把令牌或邮箱密码写入项目。

## 启动配置

默认不发送邮件，设置收件人后重启服务启用：

```bash
export TS_ALERT_EMAIL_TO=ops@example.com
uv run --locked translation-search serve
```

本机已将指定收件人保存到 Git 忽略的 `data/mail-alerts.env`，可直接使用：

```bash
source data/mail-alerts.env
uv run --locked translation-search serve
```

| 环境变量 | 默认值 | 含义 |
| --- | --- | --- |
| `TS_ALERT_EMAIL_TO` | 空 | 单个收件邮箱；空值关闭通知 |
| `TS_ALERT_MAIL_CLI` | `agently-cli` | CLI 名称或绝对路径 |
| `TS_ALERT_MAIL_TIMEOUT` | `30` | 单次发送超时秒数，最多 120 |
| `TS_ALERT_MAIL_RETRY_INTERVAL` | `300` | 失败后重试间隔，至少 60 秒 |
| `TS_ALERT_CACHE_WRITE_DELAY` | `300` | 缓存写入告警持续多少秒后才发邮件，0 关闭等待 |
| `TS_ALERT_CACHE_WRITE_COOLDOWN` | `86400` | 缓存写入邮件最小间隔秒数，0 关闭冷却 |

systemd 等后台进程的 PATH 可能不包含 npm 安装目录，可用
`command -v agently-cli` 查询后设置 `TS_ALERT_MAIL_CLI` 的绝对路径。
通过 npm 安装的 CLI 启动器还依赖 `node`，因此仅配置 CLI 的绝对路径可能仍报
`/usr/bin/env: node: No such file or directory`。使用 nvm 时，应在启动服务前将
Node 与 CLI 所在的同一个 `bin` 目录加入 PATH，例如：

```bash
export PATH="$HOME/.nvm/versions/node/v26.13.1/bin:$PATH"
uv run --locked translation-search serve
```

路径中的版本号应以实际安装版本为准。
CLI 授权还按工作区隔离。如果在 Codex 中授权、在普通终端中启动服务，
应在启动服务前设置 `export AGENTLY_WORKSPACE=codex`，让服务使用相同的授权工作区。
可在启动服务的同一个终端运行 `agently-cli +me` 验证。
本机 `.venv/bin/agently-cli` 启动器已固定 Node 路径并默认选择 `codex` 工作区；
重建虚拟环境后需重新配置 PATH 和上述工作区变量。
当前 Docker 镜像未安装 Node/CLI，也不包含宿主机授权；此配置适用于本机运行。
容器部署需另行安装 CLI，以容器服务用户授权并持久化其凭据。

## 通知行为

后台每秒检查现有活动告警，覆盖余额不足、余额检查失败、主备密钥、熔断与存储故障。
同一告警持续期间，成功入队后不重复发送；恢复后再次出现则重新通知。
启动时也会通知从运行数据库恢复的活动告警，因此进程重启可能重复通知一次。
已恢复且尚未发送的告警不再发送；两次后台检查之间短暂出现又恢复的告警可能不会通知。
目前只发送故障通知，不发送恢复邮件。

缓存写入失败通常不会影响本次查询返回，采用单独的通知规则：默认持续 5 分钟后才发送，
两封此类邮件至少间隔 24 小时，即使期间恢复又复发也不会立即重复通知。
冷却期间仍活动的新一轮故障会在冷却到期后通知；同一轮故障成功通知后不重复发送。
成功发送时间随运行数据保存，正常重启保留冷却（异常退出可能丢失最后一次尚未刷盘的记录）。
短暂失败仍立即显示在面板，实际缓存写入成功后清除；定期缓存清理成功不会清除此告警。
这些规则仅影响缓存写入邮件，其他告警维持原有行为。修改上述环境变量后重启服务生效。

任一已配置账户的网络心跳不可达、尚未完成首次心跳或最近检查已超过两个心跳周期时，
暂停所有新邮件和失败重试，不记录为发送成功。没有配置上游账户时也暂停。
网络恢复后，只发送仍然活动且尚未通知的告警，已恢复的故障不会补发。
收到 HTTP 错误（例如密钥失效）表示网络可达，仍允许通知。
暂停不撤回已提交的邮件；已启动的发送由发送超时限制结束。

发送串行执行，两次发送尝试至少相隔 10 秒，不阻塞搜索请求。
失败后按配置间隔重试，面板显示 `alert_email_delivery_failed`，该告警不会触发邮件以免递归。
失败告警恢复投递或原始故障消失后会清除。认证或配置错误需要管理员修复。
通知状态保存在进程内；发送超时或网络响应丢失时重试可能产生重复邮件。

邮件使用中文主题和正文，展示告警说明、北京时间（UTC+8）、受影响账户、可用时的
HTTP 状态、处理建议和告警代码，不包含查询、密钥、上游响应正文或异常详情。
CLI 返回成功入队表示服务已接受邮件，不保证到达收件箱。
当前授权账户报告每日 50 封、每分钟 10 次请求额度，持续告警和重启会消耗额度；
额度以 `agently-cli +me` 实际返回为准。
