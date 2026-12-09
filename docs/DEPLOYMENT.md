# 部署运维手册

> 适用：fin-api-test 平台（前端 Vue3 + 后端 FastAPI + MySQL）。
> 权威配置以 [.gitlab-ci.yml](../.gitlab-ci.yml) 为准，本手册为其运维视角摘要。

## 架构与拓扑

```
浏览器 ── http://<部署机内网地址>:8088 (nginx)          ← 对外入口
             └── /api → systemd fin-api-test (uvicorn :8001, venv python3.12)
                             ├── 同源托管前端 SPA（dist，直连 :8001 亦可访问）
                             └── MySQL（.env 连接串）
```

| 项 | 值 |
|---|---|
| 服务器 | root@<部署机>（host/SSH 端口在 GitLab CI Variables：DEPLOY_SSH_HOST / DEPLOY_SSH_PORT，2026-11-18 起不再入库） |
| 部署目录 | /opt/fin-api-test |
| 后端 venv | /opt/fin-api-test/platform/backend/venv |
| 后端配置 | /opt/fin-api-test/platform/backend/.env（部署时由 CI 变量生成） |
| 前端目录 | /opt/fin-api-test/platform/frontend/dist（nginx 托管） |
| 服务管理 | `systemctl status|restart|stop fin-api-test` |
| 服务日志 | `journalctl -u fin-api-test -n 100 -f` |

## 发布流程（GitLab CI，main 分支 push 触发）

```
lint（backend-lint: ruff + 依赖锁文件体检；
      backend-check: 按锁文件带哈希装依赖 → mypy blocking → pytest 全量 blocking → 覆盖率门槛（整体 ≥ 93%、路由层 ≥ 99%，只升不降）→ openapi.json 漂移检查；
      frontend-lint: vue-tsc + vitest，含组件挂载级测试）
  → build（vue-tsc + vite build，产物 dist 归档）
  → deploy（见下）
  → notify（企微群通知成功/失败，失败附日志摘要）
  → audit（backend-audit / frontend-audit: 依赖漏洞审计，只报告不阻塞；排在部署之后，
           不占发布前的排队。直接审锁文件、不装依赖，通常各一两分钟，单个作业最多 10 分钟）
```

> runner（部署机上 docker 容器 gitlab-runner）**单并发**（max_builds=1）：两平台推送同时到达时排队串行，deploy「没触发」多半是在排队。

**deploy 是原子设计**（2026-09-17 事故教训）：
1. CI 侧先准备 .env 与前端产物并上传（失败无服务器副作用）。.env 里带 `DOCS_ENABLED=true`——交互式文档默认关闭，内网靠它显式打开
2. 服务器单脚本执行：`git reset --hard origin/main` → 解压前端 → 按锁文件 `pip install --require-hashes -r requirements.lock` → `alembic upgrade head`
3. `trap EXIT` 保证**无论成败必重启服务**——半部署静默跑旧代码比带着警告重启更危险
4. 重启后请求 `GET /api/health`（最多 10 次、间隔 3 秒；直连本机、不经过 `http_proxy`）：数据库连不上时服务进程是起来的，只有这里能当场发现；不通则流水线标红
5. pip/alembic 失败降级为警告但流水线标红；服务起不来会立刻暴露

依赖只认锁文件：部署、CI、Render 镜像装的都是 `platform/backend/requirements.lock`。改了 `requirements.txt` 要重新生成它（方法见 `scripts/check_lock.py` 文件头），忘了会在 backend-lint 失败。

## CI 变量（GitLab → Settings → CI/CD → Variables）

| 变量 | 用途 |
|---|---|
| SSH_PRIVATE_KEY | 部署用私钥 |
| JWT_SECRET_KEY | 后端 JWT 密钥（必填） |
| DB_PASSWORD / DB_HOST / DB_USER / DB_NAME | 数据库连接（有默认值） |
| WECOM_WEBHOOK | 企微群机器人 |
| GITLAB_API_TOKEN | 可选；失败通知带日志摘要 |

## 日常运维

```bash
# 服务状态 / 重启 / 日志
systemctl status fin-api-test
systemctl restart fin-api-test
journalctl -u fin-api-test -n 100 -f

# 健康检查（免登录）：ok / degraded（库可用但模型与库结构有出入）/ 503 down（库不可用）
curl -s http://127.0.0.1:8001/api/health

# 按请求 ID 找同一次请求的全部日志（ID 在错误提示和响应头 X-Request-ID 里）
journalctl -u fin-api-test | grep '\[<请求ID>\]'

# 手动迁移（一般由 CI 完成）
cd /opt/fin-api-test/platform/backend && source venv/bin/activate && alembic upgrade head

# 服务器每日 02:30 自动备份 MySQL（root crontab → /usr/local/bin/mysql_backup.sh）
crontab -l
```

日志统一进标准输出（文本；`LOG_FORMAT=json` 可切成 JSON）。日志里的密码、令牌、私钥、带 key 的回调地址在出口统一脱敏。

## 故障排查

| 症状 | 排查 |
|---|---|
| 部署后服务未运行 | `journalctl -u fin-api-test -n 50`；多为 .env 缺失或依赖未装（看流水线是否标红） |
| 部署标红「重启后健康检查未通过」 | 进程起来了但 `/api/health` 不通：多半是数据库连不上或 `.env` 缺项；`curl -s http://127.0.0.1:8001/api/health` 看状态，`journalctl -u fin-api-test -n 100` 看「启动失败」原因 |
| `/api/health` 显示 `degraded` | 模型与库结构有出入：迁移没写到最新。启动日志里有 `[结构对账]` 警告，带缺失的表名、列名 |
| 接口 500 | 响应里只有「内部错误 + 请求 ID」；拿请求 ID 在 `journalctl -u fin-api-test | grep <ID>` 里能找到同一次请求的访问日志、错误摘要和完整堆栈 |
| 接口 500 且与新表相关 | alembic 迁移失败：手动执行迁移命令看报错 |
| 前端白屏/旧版本 | 确认 dist 时间戳；CI build 产物是否过期 |
| 流水线绿但功能异常 | 看 notify-failure 历史；`git -C /opt/fin-api-test log -1` 确认线上版本 |

## 回滚

```bash
# 版本快照回滚（应用层，项目数据）
# 通过前端「项目版本」页或 POST /api/project-versions/{vid}/rollback

# 代码回滚：服务器直接指回旧提交后重启
cd /opt/fin-api-test && git reset --hard <sha>
systemctl restart fin-api-test
```
