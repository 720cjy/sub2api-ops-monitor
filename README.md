# Sub2API 运维监控

轮询 Sub2API Admin API，展示上游错误、请求错误和请求日志，并可按错误次数自动隔离和恢复账号分组。页面中的静置时长统一按小时显示和编辑。

自动轮换按账号和分组独立计数，上游错误和请求错误都会参与判断。同一条错误必须同时命中同一策略的状态码和错误文本关键词才会执行静置。默认策略要求状态码为 500、502 或 503，且文本包含 overloaded、Service temporarily unavailable、upstream response failed、Upstream service temporarily unavailable、Upstream response stream was interrupted、bad response status 等关键词之一。首次错误静置约 0.17 小时，24 小时内第二次静置 3 小时，第三次静置 6 小时，第四次及以后静置 24 小时。静置到期恢复后，达到最后一个配置档位的记录会清零。默认以程序首次启动时的错误记录为基线，不会把历史错误批量移出生产。

自动轮换使用 Sub2API Admin API 写入账号分组，因此请保护管理员 API Key。`AUTO_ROTATION_ENABLED=false` 只设置首次运行的开关默认值；已有 `data/auto-rotation.json` 时，以页面保存的开关状态为准。要关闭现有部署的新自动静置，请在页面点击“停用自动轮换”。已有静置账号仍会在到期并探活成功后自动恢复；监控页面仍然保留。

账号恢复前默认执行探活，调用 `/api/v1/admin/accounts/{id}/test`，优先测试触发静置的模型，探活成功后才恢复分组。旧版静置记录没有模型时，使用“轮换调度”中配置的默认探活模型；默认模型可选择 `gpt-5.6-sol`、`gpt-5.6-terra`、`gpt-6-sol` 或 `gpt-6-astra`。流式探活必须收到非空内容及成功结束事件；只有成功结束、没有内容也视为失败。探活失败会继续静置并在静置日志记录失败原因。

首次加载同步最近 7 天数据，之后每 30 秒分页读取上次成功轮询以来的新记录，并向前重叠 60 秒以容纳延迟写入。顶部时间轴可以切换今天、昨天、最近 1/6/12/24 小时、最近一周或自定义起止时间，筛选会同时作用于上游错误、请求错误、请求日志和统计卡。生产 API 连接失败时会自动暂停新的账号移出，但继续尝试恢复已静置账号；数据源恢复后自动继续处理新错误，不补处理故障期间的旧错误。升级前已因网络异常持久关闭的旧状态仍需手动启用。轮换调度页可以创建多个需要状态码和关键词同时命中的静置策略，每个策略支持一到八档静置时长，单位为小时。自动移除受生产账号 80% 上限保护，单账号场景和所有生产账号均异常时会阻止继续移除。静置恢复后，达到最后一个配置档位的计数会立即清零；其余计数在连续 24 小时没有新错误后清零。

“账号质量”页签按账号和模型显示最近 72 小时的请求数、失败类型、首字耗时和输出 TPS；样本不足时展示最近 7 天。质量统计读取 `/api/v1/admin/usage` 的成功用量记录，并合并 `/api/v1/admin/ops/requests` 中的失败记录。只有相同模型、流式类型、服务档位和推理强度的账号才互相比对，至少需要 20 条有效样本及 2 个可比账号。输出 TPS 低于同组中位数的 80%，或首字耗时 P95 高于同组的 1.25 倍时，标记“待观察”；单个 72 小时窗口内输出 TPS 低于 60% 或首字耗时 P95 高于 1.5 倍，或两个连续窗口都达到较轻的退化条件时，标记“疑似低质量”。历史用量未加载完或当前用量同步异常时暂不判定。72 小时窗口是根据当前账号请求量选定的试运行值。该功能目前为**只观察**，不会根据质量判断自动修改账号分组；现有错误静置功能照常运行。`GET /api/quality` 提供相同统计结果。

输出 TPS 与 Sub2API 用量页口径一致，按 `output_tokens × 1000 / duration_ms` 计算，单位为 tok/s。这个值包含等待首字的时间，表示整次请求的平均输出吞吐，不等于首字之后的纯文字生成速度。少于 10 个输出 token 或总耗时无效的请求不参与 TPS 统计。用量接口按日期分页读取，程序再用请求时间过滤、去重；首次回填最近 7 天，之后每 30 秒获取新记录，并向前重叠 10 分钟以容纳延迟入库。

质量状态由同条件账号的输出 TPS、首字耗时比较，以及下述固定 TPS 底线触发；失败率用于展示和排查，尚不参与质量判定。用量接口未完整同步时不会显示质量结论。

为避免所有账号一起变慢时互相比对失效，质量模块还检查**固定 TPS 底线**。按单次输出长度分档：10–31 token 为 2 tok/s、32–127 为 8 tok/s、128–511 为 18 tok/s、512 以上为 28 tok/s。单账号在最近 72 小时同一档至少有 10 条有效请求，TPS 中位数低于底线时标记“待观察”，低于底线的 60% 时标记“疑似低质量”。这些是独立于当前账号池的试运行底线，仍需按模型和业务体验继续校准；短输出的总耗时 TPS 容易受等待时间影响，所以质量标签只供人工复核。

服务默认只监听 `127.0.0.1`。Docker Compose 为了让宿主机端口映射正常，会在容器内监听 `0.0.0.0`，但宿主机端口仍默认只绑定 `127.0.0.1`。若要放到公网，请在反向代理层增加认证和 HTTPS，不要直接把 8095 暴露到互联网。页面返回的数据会移除请求 ID、用户标识和原始 API Key，并对错误文本中的常见凭据格式做脱敏。

写接口要求页面启动时生成的本地令牌，并检查 Host 与 Origin。通过反向代理使用时，需要把代理传给本服务的 `Host`（含端口）加入 `OPS_MONITOR_ALLOWED_HOSTS`，例如 `OPS_MONITOR_ALLOWED_HOSTS=monitor.example.com`；代理层仍需认证和 HTTPS。状态接口支持 gzip，页面首次只读取当前时间轴的数据，切换时间轴时重新读取对应范围。

## 本地运行

```bash
cd sub2api-ops-monitor
export SUB2API_BASE_URL=https://your-sub2api.example.com
export SUB2API_ADMIN_API_KEY=your-admin-api-key
python3 app.py
```

浏览器打开 `http://127.0.0.1:8095`。监控携带管理密钥访问远程 Sub2API 时，`SUB2API_BASE_URL` 必须使用 HTTPS。HTTP 仅适用于本机回环地址，例如 `http://127.0.0.1:8080`。

## Docker

```bash
cd sub2api-ops-monitor
cp .env.example .env
# 编辑 .env 填写生产地址和 Admin API Key
docker compose up -d --build
```

Compose 会把 `./data` 挂载到容器内，保留静置状态和事件日志，重建容器不会丢失轮换计数。

## 与 Sub2API 同机部署到 AWS EC2

此监控可以与 `https://modelapi.link` 的 Sub2API 部署在同一台 EC2。将本仓库放在 EC2 上，复制 `.env.example` 为 `.env`，至少设置：

```dotenv
SUB2API_BASE_URL=https://modelapi.link
SUB2API_ADMIN_API_KEY=替换为实际管理员密钥
OPS_MONITOR_ALLOWED_HOSTS=ops.modelapi.link
```

`ops.modelapi.link` 只是独立监控子域名的示例；若使用其他域名，应改为浏览器实际访问的 Host。保护 `.env`，不要提交到 GitHub。首次部署可先设 `AUTO_ROTATION_ENABLED=false` 并确认数据同步；若复制了旧的 `data/auto-rotation.json`，轮换开关以其中保存的状态为准。

运行 `docker compose up -d --build` 后，先在 EC2 上检查 `http://127.0.0.1:8095/health` 和 `/api/status`。Compose 仅将宿主机的 `127.0.0.1:8095` 映射到容器，不要在 EC2 安全组开放 8095。外网访问应使用现有 HTTPS 入口为监控配置独立子域名，把请求转发到 `http://127.0.0.1:8095`，保留原始 `Host`，并在入口对整个监控站点添加用户认证。页面里的写入令牌不等于用户登录认证。

只运行一个监控实例，避免多个进程同时修改账号分组及 `data/auto-rotation.json`。将 `data/` 放在持久磁盘上并纳入备份；GitHub 仓库中的 `.gitignore` 会排除该目录。

`/health` 在首次轮询完成且连接正常后返回 HTTP 200。上游连接失败、轮询长时间未完成或轮换状态存储异常时返回 HTTP 503。响应中的 `last_success_at` 是最近一次成功同步上游的时间，`last_persisted_at` 是本次启动后最近一次成功写入轮换状态的时间。

状态文件损坏时，监控保留文件、继续同步上游数据，并暂停分组变更及设置保存。请在原路径恢复经核对的有效备份，下一轮会重新读取。写入失败时，检查持久卷的写权限和剩余空间，修复后会自动重试。正在编辑的策略、删除操作和探活设置在点击“保存静置策略”后统一生效。后台刷新会保留当前页面的草稿。

### 自动轮换安全条件

自动分组写入现在要求 Sub2API 提供**原子化单分组变更接口**。现有 `PUT /api/v1/admin/accounts/:id` 会覆盖完整 `group_ids`，无法防止管理员并发调整被旧列表覆盖。上游尚未提供这样的接口时，保持 `SUB2API_ATOMIC_GROUP_PATH` 为空；监控会拒绝自动移出和恢复写入并记录原因。上线此版本前，先人工核对并恢复已有静置账号，或先在上游实现以下接口：

```text
POST /api/v1/admin/accounts/{account_id}/group-memberships
{"group_id": 123, "member": false, "model": "gpt-6-sol", "platform": "openai", "minimum_remaining": 1}
```

`member=false` 表示仅移除目标分组，`member=true` 表示仅加入目标分组。接口必须在数据库事务中原子化增删**目标账号的目标分组**，保留其他分组；移出时还必须使用 Sub2API 自身的调度判断，按指定平台、分组和模型核验操作后至少有 `minimum_remaining` 个可用账号。容量不足或无法核验时返回非 2xx，不能修改分组。实现并验证后设置 `SUB2API_ATOMIC_GROUP_PATH=/api/v1/admin/accounts/{account_id}/group-memberships`。不要将该变量指向现有的整列表更新接口。

旧策略没有平台和分组范围，升级后不会匹配新错误。到“轮换调度”编辑每条策略，填写平台和允许的分组 ID 后保存。每次移出前，监控会只读检查同分组、同平台备用账号，排除已知的限流、过载、到期和临时停用状态；服务端原子接口必须按实际模型调度资格做最终容量核验。`MIN_GROUP_MODEL_CAPACITY` 是移出后至少保留的可用账号数，默认 1。无法确认备用容量时拒绝移出。单个账号恢复失败会记录事件，五分钟后重试，不妨碍其他到期账号恢复。

监控读取 `/api/v1/admin/ops/upstream-errors`、`/api/v1/admin/ops/request-errors` 和 `/api/v1/admin/ops/requests`。如果生产实例没有 `ops/requests` 接口，页面会用请求错误作为日志回退数据。
