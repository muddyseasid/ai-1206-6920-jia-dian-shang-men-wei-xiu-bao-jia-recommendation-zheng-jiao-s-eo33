> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 家电上门维修报价推荐正交实验分流与返修率熔断 (`repair_quote_ab`)

纯 Python 3.11 标准库实现的家电上门维修报价推荐正交实验分流引擎与返修率护栏熔断系统。面向家电售后调度员与报价策略工程师，提供确定性 SHA-256 盐值正交分桶、多实验层优先级仲裁、半开时间窗校验、样本比例失衡（SRM）卡方检验、单趟 Welford 返修率波动监控、7 日返修率自动熔断回切、平移 LogSumExp 报价转化评估、分布外工单拒判以及防篡改哈希链台账导出。

## 核心子系统

- `repair_req_router`：工单故障大类、家电品类、城市等级、保内外状态归一化校验，以及基于 SHA-256 盐值的确定性正交分桶。
- `quote_ortho_matrix`：实验层与安全护栏优先级仲裁（全局急停 > 互斥实验域 > 正交实验层 > 基线兜底）与半开 UTC 时间窗 `[start, end)` 重叠检查。
- `srm_skew_monitor`：Pearson 卡方样本比例失衡（SRM）检测与单趟 Welford 在线返修率均值/方差监控。
- `rework_breaker_gate`：7 日返修率与客诉率护栏状态机，超限自动熔断并生成回切基线指令。
- `uplift_margin_eval`：平移 LogSumExp 转化概率与利润差评估，支持极端 Logits 防溢出与空桶安全统计。
- `quote_exp_registry`：基于 SQLite WAL `BEGIN IMMEDIATE` 乐观锁的实验换版与回滚控制器，换版后计算新 `config_hash` 并广播失效下游缓存。
- `repair_ab_ledger`：分流裁决单与熔断回切凭证 SHA-256 哈希链账本，支持同目录临时文件 + `os.replace` 原子快照导出。
- `quote_oos_probe`：基于温度缩放校准与 Helmholtz 自由能的分布外工单及流量污染离线诊断探针。
- `quote_price_margin`：按基准价 + 主策略 + 命中延保优惠计算推荐价，按配件成本核算毛利；毛利低于底线时以实验补贴预算补足差额，预算不足时优先收缩优惠、再退化基线参考价；同工单并发重试幂等重放不重复扣预算，并支持按报价当时各层实际生效金额复算旧报价。

## 快速运行

### 运行单元测试（零第三方依赖）

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 运行 CLI 示例与退化场景

```bash
PYTHONPATH=src python3 -m repair_quote_ab.cli demo
PYTHONPATH=src python3 -m repair_quote_ab.cli degraded
```

### 启动 HTTP JSON 服务

```bash
PYTHONPATH=src python3 -m repair_quote_ab.cli serve --host 0.0.0.0 --port 8000
```

或使用 Docker Compose（容器内端口 `8000` 映射宿主 `19420`）：

```bash
docker compose up --build -d
curl -s http://127.0.0.1:19420/healthz
```

## 主要 HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 服务健康检查、当前版本与 `config_hash` |
| `GET` | `/routes` | 接口清单 |
| `POST` | `/api/ab/decide` | 执行完整上门维修报价正交分流裁决并落账 |
| `POST` | `/api/router/bucket` | 单工单归一化校验与正交盐值分桶 |
| `POST` | `/api/matrix/arbitrate` | 正交/互斥规则仲裁与时间窗重叠诊断 |
| `POST` | `/api/srm/check` | SRM 卡方检验与 Welford 返修序列统计 |
| `POST` | `/api/breaker/evaluate` | 7 日返修率/客诉率评估与自动熔断回切 |
| `POST` | `/api/uplift/evaluate` | 转化提升置信评估与极端 Logits 稳定计算 |
| `POST` | `/api/registry/publish` | 实验策略换版与乐观锁版本推进 |
| `GET` | `/api/ledger/entries` | 读取并校验哈希链裁决单与熔断凭证 |
| `POST` | `/api/ledger/export` | 原子导出账本 JSON 快照 |
| `POST` | `/api/oos/probe` | 分布外故障工单与污染流量诊断 |
| `GET` | `/api/price/budget` | 读取实验补贴预算、定价策略与补贴预留链校验状态 |
| `POST` | `/api/price/reconcile` | 按报价当时各层实际生效金额复算旧报价 |

`POST /api/ab/decide` 的响应新增 `price` 字段，包含 `recommended_quote_cents`、`margin_cents`、`subsidy_cents`、`discount_compressed`、`replayed` 以及完整的按层金额 `snapshot`，可直接用于事后对账。
