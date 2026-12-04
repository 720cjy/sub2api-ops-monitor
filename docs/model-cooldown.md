# 模型级静置

将 `OPS_MODEL_COOLDOWN_GROUP_ID` 设为要观察的 OpenAI 分组 ID。在「轮换调度」编辑两档时长、503 关键词、到期后的观察时间和同模型备用账号下限。默认依次为 15 分钟、30 分钟、到期后 30 分钟和至少 2 个备用账号。模型模式停止新增整账号轮换，旧轮换仍按原流程恢复。留空分组 ID 使用原有轮换。

- 首次命中 503 和任一关键词时，由 Sub2API 按该账号的原生规则静置出错的模型。
- 到期后观察期内的第一笔同账号同模型请求仍过载，且备用容量充足时，才建议延长第二轮原生静置。第二档时长从这次新的 503 开始算。相同请求和静置中的失败不会推进档位。
- 第二档默认 30 分钟，也可选择后端支持的 45 分钟。后续连续过载仍使用第二档。同模型连续成功两次后回到首档。
- 模型状态以实际停调键为准，其他模型仍可接单。跨分组账号可以预览，自动写入仅限专属所选分组的账号。
- 自动升档要求上一轮到期时间与当前停调窗口都有主站状态佐证。只有估算时间时显示建议。写入前按最新已采集的账号状态和日志重算备用容量，仍受采集延迟影响。
- 请求失败、超时或回执不匹配时，本轮停止重试。请在主站核对到期时间。预览页显示最近 90 分钟未确认的写入次数，自动升档开启期间健康检查会报告异常。

## 首档核对与手动同步

首档为正整数分钟且小于第二档。保存策略只更新监控。展开「核对与同步主站首档」，选择已保存的策略和账号 ID，查看当前主站规则和目标规则。时长或关键词不匹配时暂停该策略的升档。同一账号可用一条模型级 503 规则，按实际出错模型分别计时。

如需手动同步首档，配置 `OPS_MODEL_RULE_EDIT=true` 并重启。该开关默认关闭，与自动升档独立。同步需读取账号详情和使用 `POST /api/v1/admin/accounts/bulk-update` 的权限。每次确认只更新一个账号的现有规则，保留同一列表中的其他状态码规则，影响后续命中。规则缺失、停用、重复、账号级、跨分组或配置已变时拒绝同步。同步前重新读取，提交后再次核验。主站通用接口按字段替换整个规则数组，缺少原子版本校验，同步时请避免其他操作员同时编辑该账号。遇到超时或核验失败时，重新核对当前规则。

首档支持自定义关键词。第二档扩展协议只接受原生原因中的 `server_is_overloaded` 或 `our servers are currently overloaded`。需要自动升档时，建议将这两个标记放在关键词列表最前面。

## 本地预览与写入

本地预览可将监听地址设为 `127.0.0.1`，保持两个写入开关关闭，在「轮换调度 → 模型静置预览」查看最近 90 分钟的判断。使用独立的 `AUTO_ROTATION_STATE_FILE`。历史原生状态缺失时，用当前规则估算到期时间。进程重启、日志延迟或更改策略后，历史判断可能变化。

实际延长需主站的 `GET /api/v1/admin/accounts/model-cooldown/capabilities` 返回协议 `model-cooldown-cas-v1`、`extend: true` 和与监控一致的整数 `group_id`。旧接口缺少分组时也只预览。工具只延长已确认的原生模型停调窗口。

```sh
curl 'http://127.0.0.1:8095/api/model-cooldown?account=account36&model=gpt-6.1-sol&limit=30'
```

接口继承原服务的 Host 和操作员校验。预测和已经生效的静置在页面分别显示。

## 在 Sub2API v0.2.27 开启自动升档

主站和监控分别构建、分别部署。监控镜像不会给主站安装路由。[主站补丁](../patches/sub2api-v0.2.27-model-extend.patch) 基于 Wei-Shaw/sub2api 的 v0.2.27。无数据库迁移。在干净的 Sub2API 仓库根目录执行，先将 `MONITOR_DIR` 设为本监控仓库的绝对路径。

```sh
set -eu
test "$(git rev-parse HEAD)" = 4f41f253f4422753ce7ba16f7ad7ab5d0bdf05e5
test -z "$(git status --porcelain)"
patch="$MONITOR_DIR/patches/sub2api-v0.2.27-model-extend.patch"
git apply --check "$patch"
git apply "$patch"
cd backend
go test -count=1 -tags unit ./internal/service ./internal/server/routes -run '^Test(ModelCooldown|ScopedAdminRegisteredRoutes|AdminFullAccessRegisteredRoutes)'
CI=true OPS_MONITOR_TEST_ROOT="$MONITOR_DIR" go test -count=1 -v -tags integration ./internal/repository -run '^TestModelCooldownNativePostgres$'
```

集成测试需要 Docker 和 Python 3，使用虚构的上游日志和隔离数据库。主站如有其他定制，先在定制分支上移植并复测。下文以分组 19 为例。

1. 按主站发布流程构建新镜像。在每个主站容器内设置 `SUB2API_MODEL_COOLDOWN_GROUP_ID=19`，确认全部实例已更新。未指定或值无效时禁写。主站在同一条数据库语句中比对模型原状态、当前规则、分组和到期时间，并写入调度变更通知。
2. 使用监控实际身份只读核对能力和账号模型状态。404 时检查主站镜像和转发路径，403 时检查授权。补丁沿用主站管理员权限，未给受限管理密钥加权限。受限密钥默认无法访问新路由且可能看不到冷却数据。不要为通过检测而放开公网或直接扩大密钥权限。
3. 预览核对首档、关键词和备用容量后，在监控容器设置以下变量并重启。

```dotenv
OPS_MODEL_COOLDOWN_GROUP_ID=19
OPS_MODEL_COOLDOWN_ENFORCE=true
OPS_MODEL_RULE_EDIT=false
AUTO_ROTATION_ENABLED=false
ROTATION_PROBE_ENABLED=false
```

4. 在「轮换调度」点击「开启自动升档」，等待“同步就绪”。满足复发条件时，监控向 `POST /api/v1/admin/accounts/{id}/model-cooldown/extend` 提交本次触发时间和目标总分钟数。核对回执及主站目标模型的到期时间，检查同账号其他模型和调度开关保持原状。监控判断复发和备用容量，主站核验当前窗口。能力查询成功本身不能证明写入成功。
5. 紧急停写可在监控点击「关闭自动升档」，或设置 `OPS_MODEL_COOLDOWN_ENFORCE=false` 并重启。主站撤下分组变量并重启所有实例也会禁止新延长。既有冷却自然到期。

## 上线和回滚

新环境使用独立、可写的状态卷，并设置 `AUTO_ROTATION_ENABLED=false`。首次上线保持两个模型写入开关关闭。使用自定义域名时，在允许的 Host 中登记该域名，配置 HTTPS、登录认证及受信反代注入的操作员身份和共享密钥。仅授予监控所需分组的权限。同一主站只运行一个可写实例。复用旧卷时，已有整账号轮换记录仍可能触发恢复写入。

自动升档开关绑定主站 URL 和分组。切换主站或分组、从未绑定的旧版模型状态升级时，需要重新启用。切换主站时如果卷内有旧轮换记录，监控暂停写入。回滚前先停写、备份并核对在途操作，按 README 恢复对应版本的状态卷。进程内保留的模型回执与告警会在重启后清空，已写入的冷却按主站到期时间结束。
