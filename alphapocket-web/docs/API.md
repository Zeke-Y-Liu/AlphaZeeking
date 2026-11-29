# AlphaPocket V4-β · API 参考（core `/api/v1`）

> 契约唯一事实源：core 的 OpenAPI 文档（`http://localhost:8082/openapi.json`）。
> 该文档已被 `core/tests/test_openapi_snapshot.py` 冻结为
> `core/tests/snapshots/openapi.json`——端点/参数/schema 任何漂移都会使该用例失败。

## 1. 拓扑与路由

```
浏览器 ──/api/*──▶ bff :8081（JWT 鉴权 / 限流 / DTO 裁剪 / 原样透传）
                        └──▶ core :8082（/api/v1，FastAPI）
```

| 层 | 地址 | 说明 |
| --- | --- | --- |
| web | `:8080` | Vue3 前端；dev 下 `/api` 代理至 bff |
| bff | `:8081` | NestJS 网关；对外前缀 `/api` |
| core | `:8082` | FastAPI；前缀 `/api/v1`；OpenAPI 在 `/openapi.json` |

- **认证端点为 BFF 直接暴露**：`/api/auth/{login,refresh,me}`（非 core `/v1` 前缀）。
- 其余端点前端统一走 `/api/v1/*`，BFF 原样透传。

### 1.1 BFF 定位（网关层，不含业务逻辑）

BFF 是 core 之前的**薄网关**，只做四类横切关注点，不做任何投研计算/数据加工
（`bff/src/app.module.ts`）：

| 职责 | 实现 | 口径 |
| --- | --- | --- |
| **鉴权** | 全局 `AuthGuard`（`auth/auth.guard.ts`） | 除白名单（`/healthz`、`/api/auth/login`、`/api/auth/refresh`）外一律要求 `Authorization: Bearer <access>`；用 `AP_JWT_SECRET` 本地 HS256 验签且 `typ === 'access'`，不回查 core；失败 → `401 UNAUTHORIZED`。单用户系统：只判「是否登录」，不区分角色/权限 |
| **限流** | 全局 `ThrottlerGuard`（`@nestjs/throttler`） | 缺省 **100 req/min·IP**（`THROTTLE_TTL` 秒 / `THROTTLE_LIMIT` 次可配）；`/healthz` 豁免；超限 `429` |
| **CORS** | `auth/cors.ts` | 放行 dev 源（localhost / 127.0.0.1 任意端口）、内网 IPv4 源（10.x / 172.16-31.x / 192.168.x）与 `CORS_ORIGINS` 白名单（逗号分隔，精确匹配）；token 走 Authorization 头、不用 cookie，故 `credentials: false`。生产由 web nginx 同源提供 |
| **透传** | 通配代理 `ProxyController`（`@All('api/*')`） | 路径含 query、method、body 原样转发 core；响应**流式**回传（产物下载不落内存）；保留 core 状态码与响应体（§3.2 错误体原样）；上游不可达 → `502 UPSTREAM_UNAVAILABLE`；HTTP 客户端 120s 超时、不重试 |

辅助中间件（均按路径精确匹配）：`X-Request-Id` 贯穿全路由（traceId）；DTO 校验拦截器
（白名单裁剪，非法 → `422`）；响应裁剪（组合列表 / 数据状态）；不可变资源
`Cache-Control`；SSE 端点占位（`501`）。

> 边界：**单用户**部署下 BFF 的职责就是「把 core 藏在网关后面 + 入口限流 + 浏览器跨源」。
> 判断某段逻辑该放哪一层：涉及行情/因子/组合语义 → core 或 applib；涉及「谁能进、进多快、
> 从哪个源进」→ BFF。

## 2. 认证

除 `/healthz` 与登录/刷新外，所有端点需携带 `Authorization: Bearer <access>`。

### POST `/api/auth/login`（core 亦有 `/api/v1/auth/login`）

请求：`{"username": "z", "password": "<your-password>"}`
（默认账号由 `make seed` 创建：`z`，密码为部署时设置值；生产部署必须修改默认密码）

响应 `200`：

```json
{
  "access": "<JWT>",
  "refresh": "<JWT>",
  "token_type": "bearer",
  "expires_in": 900,
  "user": {"id": 1, "username": "z"}
}
```

- **单用户系统**：不区分角色/权限，鉴权只判「是否登录」；用户对象与 JWT 均不含 `role`；
- 用户名/密码错误 → `401 UNAUTHORIZED`（不区分用户是否存在，防枚举）；
- 连续失败超阈值 → `429 ACCOUNT_LOCKED`（锁定窗口见 `core/app/api/v1/auth.py`）。

### POST `/api/auth/refresh`

请求：`{"refresh": "<JWT>"}` → 同上 `TokenOut`；无效/过期/类型不符 → `401`。

### GET `/api/auth/me`

→ `{"id": 1, "username": "z"}`（需 Bearer access）。

## 3. 统一响应约定

### 3.1 异步 Job（长任务）

`POST` 触发类端点（sync / review / backtest / rebalance-plan）统一返回 `202`：

```json
{"job_id": "job_<ts>_<rand>", "poll": "/api/v1/jobs/job_<ts>_<rand>"}
```

review 端点额外携带 `data_risk`（数据门禁不阻断评估；未全绿提示数据风险，全绿为 `null`）：

```json
{"job_id": "...", "poll": "...", "data_risk": {"status": "fail", "message": "数据验证未全绿，评估结果可能失真…", "failed": [{"check": "golden_test", "text": "…"}], "job_id": "job_…"}}
```

轮询 `GET /api/v1/jobs/{job_id}` 获取 `{id,type,portfolio_id,status,progress,result,error,...}`；
终态 `status ∈ {done, failed}`，`result` 内含 `run_uid` 与产物 key 列表。前端轮询间隔 ≥1s。

### 3.2 统一错误体

任何错误响应体恒为：

```json
{"code": "VERIFY_GATE_FAILED", "message": "数据验证未全绿", "detail": {...}}
```

| code | HTTP | 场景 |
| --- | --- | --- |
| `VERIFY_GATE_FAILED` | 409 | 数据门禁未全绿即请求计算 |
| `JOB_LOCKED` | 409 | 计算互斥冲突：同一时刻最多 1 个计算 job（评估/回测/调仓单/分析），同步 job 全局唯一；两者互不阻塞。单工作区、不排队——等当前 job 终态后重试 |
| `WEIGHT_NOT_NORMALIZED` | 422 | 组合权重和越界（附归一建议） |
| `SECURITY_NOT_FOUND` | 422 | 标的未注册 |
| `TIER_CAP_EXCEEDED` | 422 | 单标的权重超过所在分层上限（P3；`detail.breaches` 列出 secid/tier/cap/weight/suggest_tier） |
| `ACK_REQUIRED` | 422 | 执行单确认缺少纪律声明（`ack_discipline:true`） |
| `VALIDATION_ERROR` | 422 | 通用参数校验失败（`detail` 为 `[{loc,msg,type}]`） |
| `UNAUTHORIZED` | 401 | 认证失败 |
| `ACCOUNT_LOCKED` | 429 | 连续登录失败锁定 |
| `UPSTREAM_RATE_LIMITED` | 503 | AKShare 上游熔断 |
| `NOT_FOUND` | 404 | 资源不存在 |
| `INTERNAL_ERROR` | 500 | 内部错误（堆栈只进日志） |

## 4. 端点清单

### 4.1 健康检查

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/healthz` | 存活检查；返回 `{status, deps:{pg,redis,minio}}`；依赖不可达 → `status=degraded`（仍 200） |
| GET | `/api/v1/_ping` | 路由挂载自检 |

### 4.2 标的（T1.3；V4-β 多市场）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/v1/securities/search?q=&market=` | 代码/名称/secid 前缀检索；空 `q` 返回最近 20；`market=A\|HK\|US` 按市场过滤 |
| POST | `/api/v1/securities/register` | `{code, market?, asset_type?, tier?}`；A股 6 位 / 港股 1-5 位数字（自动补零，如 `700`→`00700.HK`）/ 美股 1-6 位字母（`AAPL`→`AAPL.US`）；港股自动标记港股通（雪球名单，降级静态快照）；已存在幂等返回。`tier` 缺省 `research`（P3 分层，见 §4.2b） |
| PUT | `/api/v1/securities/{secid}/tier` | `{tier: research\|watch\|core}`（P3）→ 调整分层股票池层级，写审计 `set_tier`（`from/to/cap`）；非法层级 `422 VALIDATION_ERROR`（`detail.caps` 附各层上限）；标的不存在 `404`。降层不回溯改写既有持仓，组合下次保存时按新层级校验 |

> V4-β 字段：响应含 `market`（A/HK/US）、`currency`（CNY/HKD/USD）、`hk_connect`
> （仅港股有值：`true` 港股通标的 / `false` 非港股通 / `null` A股或美股）；
> P3 字段：`tier`（research / watch / core）与 `tier_cap`（所在层权重上限，%）。

#### 4.2b 分层股票池（P3：研究 → 观察 → 核心 + 仓位上限）

买方研究流程的标的分层：标的随研究推进由「研究」升「观察」再升「核心」，层级决定其在
组合中的**单标的权重上限**，由组合创建/更新校验强制（§4.4）：

| tier | 含义 | 上限（占组合） |
| --- | --- | --- |
| `research` | 已入覆盖、尚未完成研究——仅允许试仓 | ≤ 5% |
| `watch` | 研究通过、等待买点 | ≤ 10% |
| `core` | 高确信核心持仓 | 不设层内上限（集中度由组合层面决定：cn4 四标的 25%、单公司影子组合 100% 均合法） |

- 未分层（历史行/缺省）按 `research` 对待；迁移 0006 把当时被未归档组合持有的标的初始化为 `core`，
  `make seed` 的基准标的同样为 `core`，因此存量组合在新校验下仍合法；
- 新注册标的缺省 `research`：以 > 5% 权重建仓前须先升层（前端在持仓行内提供层级下拉，
  服务端返回 `422 TIER_CAP_EXCEEDED` 并给出建议层）；
- 层级可双向调整（升/降层均为研究结论变更，写审计）；降层不自动改动既有持仓。

### 4.2a 实时行情（V4-β）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/v1/market/quotes?secids=` | A股/港股/美股混合批量实时行情（逗号分隔，单次 ≤50）+ 汇率快照 `{HKD_CNY, USD_CNY}`；新浪 hq 主源（批量单请求）、腾讯兜底；Redis 5s 缓存；港/美标的附 `price_cny` 人民币折算价；双源失败条目带 `error`，不影响其余 |
| GET | `/api/v1/market/ggt` | 港股通标的名单 `{codes, count, source}`（雪球在线 → 静态快照降级） |

### 4.3 数据（T1.4 / T1.5 / T1.6）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/data/sync` | `{mode: bootstrap\|incremental\|refresh, secid?}` → `202` job；`refresh` 必须带 `secid`；结束时自动跑六项验证。熔断中 → `503`，已有同步在运行 → `409 JOB_LOCKED`。V4-β：universe 支持 A股/港股（新浪 qfq+raw、腾讯交叉、除息日豁免）/美股（腾讯主序列 raw 口径、新浪 raw 对账）混合。job 结果含 `merge_guarded`：新拉取未覆盖既有历史的标的（`daily_bars` 仅在全量覆盖时整体替换，尾部窗口/缺历史段按日并集保留历史） |
| GET | `/api/v1/data/status` | 各标的最后 bar 日期/缺口/距今（**按市场分组**：三市场交易日历独立）、universe 汇总（含 `markets` 计数）、最近验证与 sync 状态 |
| GET | `/api/v1/data/verifications?limit=` | 六项验证明细列表；`limit` ∈ [1,200]，默认 20；返回 `{items, count, limit}` |

### 4.4 组合（T2.2）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/v1/portfolios` | 组合列表（含持仓数、最近 run 摘要） |
| POST | `/api/v1/portfolios` | `{name, pid?, note?, positions:[{secid,weight}], equal_weight?}` → `201`；权重和 ∈ [99.5,100.5]，越界 `422 WEIGHT_NOT_NORMALIZED`；P3：任一标的权重超过其分层上限 → `422 TIER_CAP_EXCEEDED`（§4.2b）。V4-β：持仓支持 A股/港股/美股混合（同一组合可含 A股+港股通+美股） |
| GET | `/api/v1/portfolios/{pid}` | 详情（含 positions；V4-β 附 `market`/`currency`/`hk_connect`；P3 附 `tier`/`tier_cap`） |
| PUT | `/api/v1/portfolios/{pid}` | 更新（重跑校验 + 重新物化；带 positions 时同样校验分层上限） |
| DELETE | `/api/v1/portfolios/{pid}` | 归档软删（`status=archived`） |

> 列表/详情中的 `latest_run` 原样返回 `{run_uid, type, as_of, created_at, summary}`；
> 列表页四指标（当日·YTD·1年·MDD）取自 `latest_run.summary.portfolio_metrics`（仅 review run 具备）。
> V4-β：多市场组合 `base_ccy=CNY`，各持仓 `trade_ccy` 按标的币种（A股 CNY / 港股 HKD
> （港股通以港币报价、人民币结算）/ 美股 USD），折算口径用 workspace `market/fx.json` 汇率。

### 4.5 评估 / 回测 / 调仓（T2.3 / T3.2 / T4.1）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/portfolios/{pid}/review` | `202` job；数据门禁不阻断评估：验证未全绿时照常提交，响应与 `runs.summary.data_risk` 携带数据风险提示（全绿为 `null`） |
| POST | `/api/v1/portfolios/{pid}/backtest` | `{start?,end?,rf?,rebalance?,benchmark_secid?}` → `202` job；产物 `backtest.json` 含 `attribution`（Brinson 归因，见 §4.5.1） |
| POST | `/api/v1/portfolios/{pid}/rebalance-plan` | `202` job；产出 plan（`status=draft`，引擎永不直接动仓位） |
| GET | `/api/v1/plans/{plan_id}` | plan 详情 |
| GET | `/api/v1/portfolios/{pid}/plans` | 组合的 plan 列表 |

#### 4.5.1 回测归因 `backtest.json.attribution`

close 路径且基准标的在日线中时产出；基准缺失或 next_vwap 路径为 `null`（前端不渲染归因卡）。

- **分组**：默认按市场（secid 后缀 `SH`/`SZ`→`A`、`HK`、`US`，其余「其他」）；applib `run_backtest(groups={secid: 组})` 可覆盖（`group_by="custom"`）。`group_of` 给出 secid→组映射。
- **基准**：视为所在组满权买入持有（`w_bench=1`，组基准收益 = 基准日收益），其余组基准权重 0；组合权重和 ≠ 1 时现金单列为 `CASH` 组（收益 0）。
- **效应**（Brinson-Fachler，按日期初权重、毛收益口径）：配置 `(wp−wb)(rb,g−rb)`、选择 `wb(rp,g−rb,g)`、交互 `(wp−wb)(rp,g−rb,g)`——基准组配置效应恒 0。再平衡佣金单列为 `cost`（交易成本效应），不摊入组。
- **链接**（Carino，两级）：各持仓期内 `Σ(配置+选择+交互)+cost = 该期主动收益`；全期 `Σgroups.total + cost = active_total = excess.total`（算术超额）。因此各期效应之和与全期按组合计存在平滑差异。链接不改变效应符号。
- **窗口**：与「累计收益」同基期（首个交易日收盘净值为基期），即 `start = 次一交易日`。
- **结构**：`{method, group_by, benchmark_group, group_of, start, end, n_days, port_total, bench_total, active_total, groups[{group, w_bench, avg_weight, avg_active_weight, avg_drift, total_return, allocation, selection, interaction, total}], cost, n_periods, periods[{start, end, port_ret, bench_ret, active, cost, groups[{group, w_start, w_end, w_bench, ret, bench_ret, allocation, selection, interaction, total}]}], note}`。`periods` 以再平衡日收期（buyhold 为单期；daily 为逐日）；`w_end` 为期末再平衡前的漂移权重，`avg_drift` 为各期 `w_end − w_start` 的均值。
- `runs.summary` 字段冻结，不含归因；前端从 `backtest.json` 产物读取。

### 4.6 运行历史 / 任务 / 产物

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/v1/runs?type=&portfolio_id=&limit=` | 运行历史（最新在前） |
| GET | `/api/v1/runs/{run_uid}/artifacts/{file}` | 产物流；`content-type` 按扩展名（`report.html` 供 iframe 嵌入） |
| GET | `/api/v1/jobs/{job_id}` | job 状态/进度（§3.1） |

> review run 的 `summary.macro_liquidity`（引擎C 宏观流动性摘要，字段冻结）：
> 正常态 `{"markets": {"A": 1, "HK": -1, "US": 0}, "global": 0, "global_score": 0.12, "state": "neutral", "as_of": "2026-10-09"}`，
> 降级态 `{"status": "unavailable", "error": "..."}`（无 `markets` 键）。
> `markets` 为各市场档位（-2~+2，正=宽松；unavailable 市场不出现），`state` ∈
> `neutral | tight_stress | easy_froth`。引擎C 为市场级条件变量，不参与权重决策、不产生信号。
>
> **契约冻结**：引擎组件化重构（T-R1~T-R12）未改变 `runs.summary` 任何字段——三引擎
> 改为 `applib/engines/` 注册表驱动，变化的只是"配置从哪读"，输出逐位不变（web/core/
> bff/e2e 全量回归全绿为证）。

### 4.7 执行单 / 审计（T4.2 / T4.3 / T4.4）

`POST /plans/{plan_id}/exec-orders` 为**同步**返回（毫秒级机械换算，非 job）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/plans/{plan_id}/exec-orders` | `{capital_cny?}`（默认 ¥1,000,000）→ `201` 执行单；plan 不存在 `404`，plan 过老 `409` |
| GET | `/api/v1/exec-orders/{exec_id}` | 详情（完整 sheet + 状态时间线） |
| POST | `/api/v1/exec-orders/{exec_id}/confirm` | `{ack_discipline:true}` → `confirmed`；缺 ACK `422 ACK_REQUIRED`；非法跃迁 `409/422` |
| POST | `/api/v1/exec-orders/{exec_id}/fill` | `{fills:[{secid,price,shares}]}` → `executed`；secid 须在单内、价格 > 0、数量为 100 整数倍且方向一致，否则 `422`；允许部分成交 |
| POST | `/api/v1/exec-orders/{exec_id}/cancel` | `{reason?}` → `cancelled`（`draft`/`confirmed` 可取消） |
| GET | `/api/v1/portfolios/{pid}/exec-orders` | 该组合执行单列表（创建时间倒序） |
| GET | `/api/v1/portfolios/{pid}/rebalance-history` | plans + exec_orders + fills 归一化时间线 |
| GET | `/api/v1/audit?entity=&entity_id=&limit=` | 审计列表（时间倒序，`limit` ∈ [1,200]） |

状态机：`draft → confirmed → executed`，或 `draft/confirmed → cancelled`；每次跃迁写审计时间线。
本模块只做换算与状态/审计写入，**无券商/交易外发请求**（§7 不变量 1）。

### 4.8 单公司分析（M10；P0 数据完整度 + 研究笔记）

档案 = 一个 secid 的分析入口，创建时同步建「影子组合」`shadow_{aid}`（单标的 100% 权重），
回测/评估/调仓复用组合链路；删除档案 → 软删 + 影子组合级联归档。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/v1/analysis?include_archived=` | 档案列表（默认仅 active；附最近一次 run 摘要与 `note_rating` 研究笔记评级） |
| POST | `/api/v1/analysis` | `{secid, aid?, name?, note?, modules?}` → `201`（标的存在性校验 + 自动影子组合 + 触发一次增量同步） |
| GET / PUT / DELETE | `/api/v1/analysis/{aid}` | 详情 / 更新（name/note/modules）/ 软删 |
| POST | `/api/v1/analysis/{aid}/run` | `202` job（`type="analysis"`）→ 产物 `analysis_report.json` |
| GET | `/api/v1/analysis/{aid}/news?limit=` | 最近消息（直读 `news/stock_news.json`） |
| POST | `/api/v1/analysis/{aid}/news/refresh` | 刷新该标的新闻（小 job） |
| POST | `/api/v1/analysis/{aid}/backtest` | 影子组合回测（复用 `/portfolios/{pid}/backtest`，门禁一致） |
| GET | `/api/v1/analysis/{aid}/note` | 研究笔记；未写过 → `exists=false` 且 `content` 为空白模板（归档档案仍可读） |
| PUT | `/api/v1/analysis/{aid}/note` | 写入研究笔记（upsert，一个档案一份；归档档案 `404`） |

**分析模块**（`modules` 开关，默认全开；任一模块数据缺失 → `available=false` + `note`，不使 job 失败）：

| 模块 | 数据面 | 产出 |
| --- | --- | --- |
| `fundamental` 基本面 | `factors/fundamental_values.json` | 近 4 期 ROE / 营收同比 / 净利同比 / 利润率 / EPS |
| `industry` 行业趋势 | `industry/industry_index.json` | 行业 20/60 日收益、成交额趋势、个股相对行业 |
| `technical` 短线超卖 | `market/daily_bars.json` | RSI(14) / KDJ / 回撤 → 超卖判定 |
| `news` 最新消息 | `news/stock_news.json` | 最近 10 条 |
| `statements` 财务三表（P0） | `factors/financial_statements.json` | 近 8 期 income/balance/cashflow 关键科目 + 比率（同比/毛利率/资产负债率/OCF÷净利/FCF）+ TTM |
| `valuation` 估值（P0） | `dim/valuation.json` | PE(TTM) / PB / 总市值 + 历史分位（全历史 / 近五年）；无序列 → 由 EPS_TTM/BPS 推导（`source="derived"`） |
| `announcements` 公告（P0） | `news/announcements.json` | 最近 20 条（仅 A 股接入；港/美股 `reason="unsupported"`） |

**数据缺失检测**（`analysis_report.json → data_coverage`，始终执行）：逐数据面给出
`ok / degraded / stale / missing / unsupported` 与时点，并汇总为 `gaps` 清单写入
`runs.summary.data_gaps`（`data_status = ok | gap`）。数据面：`daily_bars / fundamentals /
financial_statements / valuation / announcements / industry_index / stock_news`。
`degraded` = 有数据但口径受限（美股三表仅年报、估值靠推导）；`unsupported` = 该市场无公开接口
（结构性缺失，透明声明而非静默）。

**研究笔记**（七段模板，`NoteContent`）：

```json
{
  "conclusion": {"rating": "overweight|neutral|underweight", "horizon": "6-12m", "summary": "一句话结论", "as_of": "2026-11-29"},
  "thesis":     [{"id": "t1", "text": "可被证伪的论点", "weight": "high|medium|low", "status": "tracking|confirmed|broken"}],
  "evidence":   [{"text": "证据", "thesis_id": "t1", "source": "财报|公告|调研|行情|研报", "ref": "2026Q3 季报", "url": null}],
  "valuation":  {"method": "PE", "assumptions": "关键假设", "fair_low": 12.0, "fair_high": 15.0, "upside_pct": 18.5, "note": null},
  "catalysts":  [{"event": "事件", "date": "2027-03-31", "impact": "high|medium|low"}],
  "risks":      [{"text": "风险", "severity": "medium", "monitor": "跟踪指标"}],
  "tracking":   [{"metric": "指标", "target": "≥60%", "current": "62%", "next_date": "2027-01-15"}]
}
```

校验（`422 VALIDATION_ERROR`）：评级枚举、证据 `thesis_id` 必须引用已存在论点、`fair_low ≤ fair_high`、
论点 `id` 非空。写入落审计 `entity="research_note"`（action `create` / `update`）。

## 5. curl 示例

```bash
BASE=http://localhost:8082          # 直连 core；经 BFF 时用 http://localhost:8081/api

# 健康检查
curl -s $BASE/healthz

# 登录（演示账号）
TOKEN=$(curl -s -X POST $BASE/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"z","password":"<your-password>"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["access"])')

AUTH="Authorization: Bearer $TOKEN"

# 标的检索 / 注册
curl -s "$BASE/api/v1/securities/search?q=5103" -H "$AUTH"
curl -s -X POST $BASE/api/v1/securities/register -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"code":"510300"}'

# 数据同步（异步 job）→ 轮询
JOB=$(curl -s -X POST $BASE/api/v1/data/sync -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"mode":"incremental"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["job_id"])')
curl -s $BASE/api/v1/jobs/$JOB -H "$AUTH"

# 数据状态 / 六项验证
curl -s $BASE/api/v1/data/status -H "$AUTH"
curl -s "$BASE/api/v1/data/verifications?limit=5" -H "$AUTH"

# 组合：列表 / 新建（多头权重须和≈100）
curl -s $BASE/api/v1/portfolios -H "$AUTH"
curl -s -X POST $BASE/api/v1/portfolios -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"name":"multi5 复刻","pid":"multi5_copy","positions":[
        {"secid":"510300.SH","weight":20},{"secid":"501018.SH","weight":20},
        {"secid":"518880.SH","weight":20},{"secid":"513100.SH","weight":20},
        {"secid":"511260.SH","weight":20}]}'

# 评估 → 轮询 → 拉产物
JOB=$(curl -s -X POST $BASE/api/v1/portfolios/multi5/review -H "$AUTH" | python3 -c 'import sys,json;print(json.load(sys.stdin)["job_id"])')
RUN=$(curl -s $BASE/api/v1/jobs/$JOB -H "$AUTH" | python3 -c 'import sys,json;print(json.load(sys.stdin)["result"]["run_uid"])')
curl -s "$BASE/api/v1/runs/$RUN/artifacts/report.html" -H "$AUTH" -o report.html

# 回测 / 调仓评估单
curl -s -X POST $BASE/api/v1/portfolios/multi5/backtest -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"rebalance":"monthly","benchmark_secid":"510300.SH"}'
curl -s -X POST $BASE/api/v1/portfolios/multi5/rebalance-plan -H "$AUTH"

# 执行单：生成（同步）→ 确认（需 ACK）→ 登记成交
PLAN=$(curl -s $BASE/api/v1/portfolios/multi5/plans -H "$AUTH" | python3 -c 'import sys,json;print(json.load(sys.stdin)[0]["id"])')
EXEC=$(curl -s -X POST $BASE/api/v1/plans/$PLAN/exec-orders -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"capital_cny":1000000}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["exec_uid"])')
curl -s -X POST $BASE/api/v1/exec-orders/$EXEC/confirm -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"ack_discipline":true}'
curl -s -X POST $BASE/api/v1/exec-orders/$EXEC/fill -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"fills":[{"secid":"510300.SH","price":4.432,"shares":-18000}]}'
curl -s $BASE/api/v1/exec-orders/$EXEC -H "$AUTH"          # 详情 + 时间线
```

## 6. 前端 SDK 生成

core 的 OpenAPI 冻结后，前端可生成类型与调用骨架（替换手写的 `web/src/api/types.ts`）：

```bash
# 需 core 已启动
pnpm -C web gen:api     # → web/src/api/generated/schema.d.ts
```

## 7. 附录：α 内核 MCP 工具（引擎组件化 T-R7）

core 服务不暴露指标管理端点（组合与其他组件保持现状）；指标增删改走 α 内核的
CLI（`ap metric …`）与 MCP 工具（`alphapocket/applib/tools.py` 的 `TOOLS` 注册表），
两者同源写 `sandbox/repo/factors/registry.json`（v2），经 merge 写保护（T-R6）与
hypothesis 门禁生效，重启评估即生效。

| MCP 工具 | 参数 | 返回 |
| --- | --- | --- |
| `engine.metrics.list` | `{engine?, status?}` | `{metrics: [{id, engine, dim, status, version, …}], changelog_n}` |
| `engine.metrics.add` | `{engine, spec, hypothesis_id, reason}` | `{ok, metric, warnings}`；`formula` 须引用 builtin 内置白名单，`hypothesis_id` 必填 |
| `engine.metrics.update` | `{id, patch, hypothesis_id?, reason?}` | `{ok, before, after}`；仅用户键可改（status/params/scorer/dim/权重/锚点），params/scorer 深合并，`version` 自增 |
| `engine.metrics.remove` | `{id, hypothesis_id, reason}` | `{ok, metric}`；软删（`status=inactive`，条目保留），可 `update` 复活 |

- CLI 等价命令：`ap metric list|show|add|update|remove`。
- 调试闭环（T-R8）：`ap metric test <id> --tool walkforward|sensitivity`、
  `ap metric diff <id>`，产物落 `sandbox/artifacts/`（人决策红线：调试只读引擎、
  只写 artifacts，绝不自动改注册表）。
- 参数契约详见任务包 `任务拆分-引擎与数据组件化/T-R7.md`。
