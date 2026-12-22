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

## 发布流程（GitLab CI，master 分支 push 触发）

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

**deploy 是原子设计**（2026-09-17 事故教训；2026-12-15 收紧为失败即不重启）：
1. CI 侧先准备 .env 与前端产物并上传（失败无服务器副作用）。.env 里带 `DOCS_ENABLED=true`——交互式文档默认关闭，内网靠它显式打开
2. 服务器单脚本执行：`git reset --hard origin/main` → 解压前端（先解到临时目录再整体替换，解压失败不毁现有 dist）→ 按锁文件 `pip install --require-hashes -r requirements.lock` → **迁移前自动备份当前库**（`/opt/fin-api-test/backups/`，保留最近 7 份；服务器没有 mysqldump 则跳过并警告）→ `alembic upgrade head`
3. **依赖安装或迁移失败就不重启**：旧进程继续跑旧代码（与旧依赖/旧 schema 配套），流水线标红、企微通知带失败摘要；修复后重跑流水线即可。注意此时前端产物已换成新版本——接口有变更的提交失败时，新前端调旧后端可能报错；后端代码本身不存在半部署状态。库被迁移改坏时用 backups/ 下最近一份恢复
4. 全部成功才重启。重启后请求 `GET /api/health`（最多 10 次、间隔 3 秒；直连本机、不经过 `http_proxy`）：数据库连不上时服务进程是起来的，只有这里能当场发现；不通则流水线标红

依赖只认锁文件：部署、Render 镜像、CI 装的都是 `platform/backend/requirements.lock`；CI 的开发工具链装 `requirements-dev.lock`（传递依赖也全部锁定）。改了 `requirements*.txt` 要重新生成对应锁文件（方法见 `scripts/check_lock.py` 文件头），忘了会在 backend-lint 失败。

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

## 登录限速

登录失败按**来源地址**计数,只算最近 15 分钟,不锁账号——别人连错多少次都锁不到管理员:

| 情形 | 结果 |
|---|---|
| 同一个来源登同一个账号失败 5 次 | 这个来源暂时登不了这个账号(403,密码对了也不行);别的来源照常 |
| 同一个来源失败 10 次(分散在不同账号上也算) | 这个来源暂时登不了任何账号(429) |

- 已登录的不受影响。提示里带还要等多久,响应头 `Retry-After` 是秒数。计数在进程内存里,重启清零。
- 来源地址取反向代理传来的客户端地址。nginx 与应用同机(现状)时不用配置:uvicorn 默认只信 127.0.0.1 转来的
  `X-Forwarded-For`,取的是 nginx 追加的那一节,客户端自己带的头伪造不了。
- 代理不在同一台机器上(容器平台、前面还有一层负载均衡)时要配 `FORWARDED_ALLOW_IPS`(uvicorn 的参数),否则所有人
  共用一个名额——10 次失败全体登不上。它要在**进程环境**里:写进 `.env` 由 systemd 的 `EnvironmentFile` 带进去,或者用
  平台的环境变量;只写进 `.env` 再手工启动不生效(uvicorn 读它在应用加载 `.env` 之前)。
  不要配成 `*`(全信):那取的是客户端自己带的 `X-Forwarded-For` 最左边一节,每个请求换一个假地址就多一份名额,
  限速等于没有。要配代理所在的网段(uvicorn 认 CIDR):取的是最右边那个不在名单里的地址,客户端伪造不了。
  公开实例的 `render.yaml` 里配的是私有网段;代理不在这些网段时等于没配(所有人共用一个名额),
  要在平台上查到代理的来源地址后再补。
- 所有人经同一个出口地址访问(前面还有公司级代理)时也是共用一个名额,必要时去掉前面那层代理。

## 上传大小

单个文件的上限是 `MAX_UPLOAD_SIZE_MB`（默认 50）。应用自己还有一道请求体上限：整个请求体超过「单个文件上限 + 1MB」时，读到这里就停、回 413（`core/body_limit.py`），不依赖前面的反向代理。内网入口的 nginx 另有 `client_max_body_size 50m`（仓库根的 `fin-api-test.nginx.conf`）——调大 `MAX_UPLOAD_SIZE_MB` 时两处一起改，否则先被 nginx 拦下（回的是 nginx 的 413 页面，不是平台的提示）。

## 项目归属

迁移 `e1f2a3b4c5d6` 给项目加「创建人」并回填存量项目的归属：创建人还在的归创建人，没有记录创建人、或创建人已经不在的归第一个管理员（没有管理员时留空，只有管理员能管）。这一列可空、旧代码不读它，迁移之后、重启之前旧代码建的项目归属是空的，应用按创建人兜底，不用补数据。上线后原先能删别人项目的成员会收到 403「只有管理员或项目的创建人能删除项目」——这是预期行为，权限收紧前先在团队里说明。

## 出站访问策略

平台按用户填的地址去连被测系统、业务库、企微机器人、邮件服务器。默认不连环回地址（`127.x`、`localhost`、`::1`）、链路本地地址（`169.254.x.x`，云厂商的元数据服务就在这里）和几个有固定地址的云元数据服务；内网网段和公网照常。被拒绝的请求在日志和界面提示里都写明「出站策略」。

- `OUTBOUND_ALLOW_LOOPBACK=true`：被测服务就跑在平台同一台机器上时放开环回（云元数据地址仍然不放）。
- `OUTBOUND_ALLOWED_TARGETS`（可选，逗号分隔的网段或域名）：配了之后只连名单里的目标，其余一律拒绝。公开实例应配置——名单写什么取决于它要测哪些系统，要在平台上查到被测系统的地址后再配。
- 域名先解析再判：解析出来的地址里有一个不该去就不去。内网 DNS 若把某个被测域名同时解析到环回和内网地址，这个域名会被拒——把环回那条解析去掉，或放开环回。

## 配置项怎么进 .env

部署每次都会重写服务器上的 `platform/backend/.env`。连接配置、`CORS_ORIGINS`、`DOCS_ENABLED` 由部署脚本固定写入；
其余配置项（执行上限、停机宽限期、登录态存活时间、出站策略、`SECRETS_KEY` 等，完整清单见 `platform/backend/.env.example`）
**配在 GitLab 的 CI 变量里**，配了才会写进去。直接改服务器上的 `.env` 能撑到下一次部署，部署一次就被抹掉。
`SECRETS_KEY` 是唯一的例外：CI 变量没配时，部署会保留服务器上现有的那一个（它一丢，库里已经加密的密钥就解不开）。
`tests/test_settings.py` 守着部署脚本里的清单和代码里的配置项一致。

## 密钥落库加密

环境里的数据库密码、登录口令、SMTP 授权码、企微 webhook、RSA 私钥，以及步骤记录里的请求头，写进库时用 AES-GCM 加密；
哪些值算密钥和界面上的 `******` 脱敏是同一份规则。**不配口令时加密是关着的**（密钥照旧明文落库，启动日志里有一条提醒），
所以升级本身不需要任何配合。

开启步骤（内网）：

1. 生成口令并妥善保管：`python -c "import secrets; print(secrets.token_urlsafe(32))"`。
   **丢了或换了，库里已经加密的密钥就解不开**，只能逐个重填——把它和数据库备份放在同一级的安全位置。
2. 加到 GitLab 的 CI 变量 `SECRETS_KEY`，重跑一次流水线（或推一次代码），部署会把它写进 `.env`。
   手工改服务器上的 `.env` 再重启也行，之后每次部署都会保留它。
3. 从这以后，谁保存环境，那条环境里的密钥就是密文。存量明文一次性转掉——在仓库根目录，用后端的虚拟环境：

   ```bash
   cd /opt/fin-api-test
   P=platform/backend/venv/bin/python
   $P scripts/encrypt_secrets.py                                              # 试运行（默认）：数明文、列解不开的，不动库
   $P scripts/encrypt_secrets.py --check                                      # 口令不对时：哪些环境的密文解不开
   $P scripts/encrypt_secrets.py --backup /安全的位置/env-secrets.json        # 动手前留一份（明文；文件已存在则拒绝覆盖）
   $P scripts/encrypt_secrets.py --apply                                      # 加密
   ```

   `--apply` / `--decrypt` 会先核对口令能不能解开库里已有的密文，对不上就什么都不改。脚本运行期间有人保存了某条环境，
   那一条跳过不动（会提示），等没人在用时重跑。步骤记录里存量的明文请求头不在转换范围内（只有新写的会加密）。

回退到不认识密文的旧代码之前必须先解回明文：`$P scripts/encrypt_secrets.py --decrypt`，或者用备份
`$P scripts/encrypt_secrets.py --restore /安全的位置/env-secrets.json`。只回退代码、不回退数据的话，旧代码会把密文当成口令去用。

口令不对时（换了口令、或者 Render 上重建服务生成了新的）：应用照常启动，启动日志里按环境列出「库里有解不开的密文」
（`journalctl -u fin-api-test | grep 解不开`），这些环境上的执行会失败，界面上的密钥仍显示 `******`。
找回原来的口令，或者重填这些密钥。

公开实例（Render）：默认没有开。要开的话在 Render 上加一个固定的 `SECRETS_KEY` 环境变量（不要用每次重建都会变的
自动生成值），再按上面的步骤跑一次脚本。

## 执行队列与停机

执行统一交给进程内的「执行主管」：整个进程同时在跑的用例不超过 `MAX_CONCURRENT_EXECUTIONS`（默认 8），等待执行的记录最多 `MAX_EXECUTION_QUEUE` 条（默认 200）。放不下的执行请求在建记录之前就被拒（HTTP 429），不会留下记录；批量执行与方案执行按整批的条数计。放不下有两种，提示分得清：

- **队列被占满**：「执行队列已满（等待中 N 条…）」，等一会儿再试；
- **这一批本身太大**：「这一批 N 条超过单批上限」，等别人结束也没用——一批能放下的条数 = 这一批能立刻开跑的（不超过它的并发数）+ 队列长度，得调大并发数或分批执行。

只有两种情况会先落库再标成失败，原因写在摘要里：「检查放不放得下」与「提交」之间队列刚好被别的提交占满（「执行提交失败：…」）；线程起不来（「执行未能启动：…」）。报告页的「断点续跑」和普通执行走同一条路：先排队、计入并发上限，队列放不下同样回 429——续跑这一条不一样：那份报告恢复成续跑之前的样子（状态、原因都还在），等一会儿再点就行。同一条报告同时只能有一个续跑在排队或执行，重复点回 409。

定时任务的「立即执行」没有真的触发时如实返回（队列已满 429、任务已停用或上一轮尚未结束 409、数据集不可执行 400），不再一律回「已触发执行」。

执行记录的状态：

| 状态 | 含义 |
|---|---|
| 排队中 `queued` | 已受理，等执行线程；真正开跑时才变「执行中」 |
| 执行中 `running` | 正在跑 |
| 通过 / 失败 `success` / `failed` | 跑完了 |
| 已终止 `terminated` | 用户手动终止。正在跑的那个请求不会被强杀，但执行不再重试、不再等节点间的等待，后面的节点不再执行；排队中的记录也可以终止（轮到它时不再执行）。方案里的成员会连带终止**同一次**方案执行里的其余成员——同一个方案另跑的一遍不受影响 |
| 已中断 `interrupted` | 服务重启或停止时没跑完。跑到一半被打断的可以「断点续跑」（摘要里记着跑到哪了，从第一个没跑的节点起）；还在排队时被打断的重新执行即可 |

- 服务停止（部署、重启）时不再接单，**等在途的执行跑完，最多 `SHUTDOWN_GRACE_SECONDS` 秒（默认 30）**；还在排队的立刻标成「已中断」，等满宽限期仍在跑的也标成「已中断」——跑过的那几条会在摘要里补上跑到哪了（通过数、未执行的节点），断点续跑的起点和首页卡片的通过数都靠它。`fin-api-test.service` 里的 `TimeoutStopSec=45` 必须大于这个宽限期，否则进程会在等待中被 systemd 硬杀。部署脚本只重启服务、不更新服务器上的 unit 文件，这一项要手动同步；systemd 默认的停止超时是 90 秒，已经大于默认的 30 秒宽限期——把宽限期调到 90 秒以上时必须同步改它。重启后由启动对账把上一个进程遗留的未结束记录同样标成「已中断」。
- 排队 / 在跑的条数看健康检查的 `executor` 字段：`{"mode": "supervisor", "queued": 3, "running": 8, "max_workers": 8, ...}`。执行一直「排队中」多半是 `running` 顶到了 `max_workers`。
- `EXECUTION_SUPERVISOR=false` 退回旧的「每批一个线程池」做法，只在主管本身出问题时当退路（此时没有排队、没有 429、停机也不等在途执行）。
- 多 worker 部署（`WEB_CONCURRENCY` 不为 1）会被拒绝启动：调度器、启动对账、执行主管都假设只有一个进程；取消信号也只在进程内。
- 定时防叠加按**用例**算：用例还有「由定时触发、没结束」的执行时，这一轮跳过——不管是用例定时还是方案定时触发的（同一个用例既挂在单用例定时里、又出现在某个方案里时，两边的定时不会叠加执行）。手动点的执行不算。方案定时只要有一个成员用例在跑，整个方案这一轮都不跑。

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
| 点执行报「执行队列已满」 | 健康检查的 `executor`：`running` 顶到 `max_workers` 说明有执行卡住或在跑长用例；`queued` 顶到 `max_queue` 说明提交量超过了处理能力。必要时调大两个上限：把 CI 变量 `MAX_CONCURRENT_EXECUTIONS` / `MAX_EXECUTION_QUEUE` 配上再部署（直接改服务器上的 `.env` 会在下次部署时被抹掉） |
| 点执行报「这一批 N 条超过单批上限」 | 这一批的条数超过了「并发数 + 队列长度」，等别人结束也没用：调大批次对话框里的并发数，或分批执行 |
| 记录显示「失败」，原因是「执行提交失败」或「执行未能启动」 | 都是记录落库之后才出的问题：前者是提交时队列刚好被占满，后者是线程起不来。重新执行即可；「执行未能启动」反复出现的话查服务器的线程数上限（systemd 的 `TasksMax`、`ulimit -u`） |
| 定时任务到点没跑，日志里有「上一轮定时执行尚未结束，跳过本轮」 | 这个用例上一轮由定时触发的执行还没结束。日志里带了执行编号——不一定是这个定时任务触发的（用例定时和方案定时一起算）。到执行记录里看那一条，必要时终止 |
| 定时任务「立即执行」回 429 / 409 | 429 队列已满，等一会儿再试；409 任务已停用，或上一轮定时执行还没结束 |
| 记录显示「已中断」 | 服务在那次执行结束前重启或停止了。摘要里有原因和跑到哪了（通过数、未执行的节点）；跑过的可以「断点续跑」，还在排队时被打断的重新执行 |
| 启动失败并提到 ALLOW_MULTI_WORKER_UNSAFE | 服务被配置成多 worker；去掉 worker 参数，或确认风险后显式设置该变量 |

## 回滚

```bash
# 版本快照回滚（应用层，项目数据）
# 通过前端「项目版本」页或 POST /api/project-versions/{vid}/rollback

# 代码回滚：服务器直接指回旧提交后重启
cd /opt/fin-api-test && git reset --hard <sha>
systemctl restart fin-api-test
```
