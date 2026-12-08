# `repair_quote_ab` 规格与数学契约

## 1. 数据契约与持久化表结构

### 1.1 工单请求契约 (`RepairQuoteRequest` -> `NormalizedQuoteRequest`)
- `ticket_id`: 非空字符串，经 NFKC 与零宽字符清洗。
- `appliance_type`: 标准化家电品类编码（`AIR_CONDITIONER`, `REFRIGERATOR`, `WASHING_MACHINE`, `WATER_HEATER`, `RANGE_HOOD`, `DISHWASHER`）。
- `fault_category`: 标准化故障大类编码（`COMPRESSOR_FAILURE`, `INVERTER_BOARD_FAULT`, `REFRIGERANT_LEAK`, `DRUM_BEARING_NOISE`, `HEATING_ELEMENT_FAULT`, `DRAIN_PUMP_CLOG`, `THERMOSTAT_DRIFT`）。
- `city_tier`: `T1 | T2 | T3 | T4`。
- `warranty_status`: `IN_WARRANTY | OUT_OF_WARRANTY | EXTENDED_WARRANTY`。
- `estimated_parts_cents`: 整数分，`>= 0`；`base_quote_cents`: 整数分，`> 0`。
- `request_ts_utc`: 支持 `Z` 或时区偏移（如 `+08:00`）ISO-8601 或非负 Epoch 秒，统一转换至 UTC Epoch 秒 `request_epoch_utc`。

### 1.2 SQLite WAL 持久化表
- `experiment_revisions(version, config_hash, policy_json, layers_json, status, author, reason, created_at_utc)`
- `active_pointer(singleton_id=1, active_version, config_hash, updated_at_utc)`
- `breaker_states(experiment_id, state, rework_rate_7d, complaint_rate_7d, sample_count, trip_reason, config_hash, updated_at_utc)`
- `ab_decisions(..., config_hash, prev_hash, entry_hash, created_at_utc, price_snapshot_json)`
- `breaker_vouchers(..., config_hash, prev_hash, voucher_hash, created_at_utc)`
- `subsidy_budgets(experiment_id, seeded_cents, consumed_cents, config_hash, updated_at_utc)`
- `price_reservations(ticket_id UNIQUE, decision_id UNIQUE, experiment_id, status_code, config_hash, recommended_quote_cents, subsidy_cents, margin_cents, snapshot_json, prev_hash, entry_hash, created_at_utc)`

### 1.3 定价与补贴策略契约 (`pricing_policy`)
- `margin_floor_rate`：毛利底线比例（相对基准价），默认 `0.15`；`min_margin_cents`：绝对毛利底线，默认 `2000`。底线取二者较大值。
- `max_discount_bps`：单笔优惠上限（相对基准价），默认 `1500`（15%）。
- `max_subsidy_per_ticket_cents` 与 `max_subsidy_budget_share`：单工单补贴上限，取二者较大值，防止单笔深度优惠挤占后续工单额度。
- `default_subsidy_budget_cents` 与 `subsidy_budgets[experiment_id]`：各实验补贴预算种子额度。
- `compression_enabled`：预算不足时是否允许收缩优惠以保住部分实验暴露。
- 规则层 `pricing.price_adjustment_bps`（有符号）：负值折扣、正值加价，仅主策略生效；`pricing.extended_warranty_discount_bps`：命中延保优惠，仅在归一化 `warranty_status == EXTENDED_WARRANTY` 时按策略价计息。

## 2. 核心算法与数学公式

### 2.1 确定性 SHA-256 盐值正交分桶
$$\text{bucket\_id} = \text{uint64\_be}(\text{SHA256}(\text{salt} \parallel \text{routing\_key} \parallel \text{layer\_id})_{0:8}) \bmod N_{\text{buckets}}$$

其中 $\text{routing\_key} = \text{ticket\_id} \mid \text{city\_code} \mid \text{fault\_category}$，默认 $N_{\text{buckets}} = 1000$。

### 2.2 正交/互斥优先仲裁与半开时间窗
- 优先级序：`GLOBAL_EMERGENCY_STOP (0) > MUTEX_DOMAIN (1) > ORTHO_LAYER (2) > BASELINE_FALLBACK (3)`，同级按 `(-priority_boost, layer_id, rule_id)` 升序，确保输出与规则输入顺序无关。
- 时间窗生效判定严格半开：`start_epoch <= req_epoch < end_epoch`。
- 同层同分桶段重叠判定：`max(s_a, s_b) < min(e_a, e_b)` 且 `max(b_a0, b_b0) < min(b_a1, b_b1)`。

### 2.3 SRM 卡方检验与单趟 Welford 方差
- Pearson 卡方统计量：$\chi^2 = \sum_{i=1}^k \frac{(O_i - E_i)^2}{E_i}$，其中 $E_i = N \cdot r_i / \sum_j r_j$，通过正则化不完全伽马函数计算上尾 $p$ 值，当 $p < \alpha$（默认 `0.001`）判定 `SRM_SKEW_DETECTED`。
- 单趟 Welford 更新：
  $$\delta_1 = x_n - \mu_{n-1},\quad \mu_n = \mu_{n-1} + \frac{\delta_1}{n},\quad \delta_2 = x_n - \mu_n,\quad M_{2,n} = M_{2,n-1} + \delta_1 \delta_2$$
  标准差计算采用 $\sigma = \sqrt{\max(0, \text{var}) + \varepsilon}$，当原始方差为 $0$ 时返回 `z_score = 0.0` 与诊断码 `ZERO_VARIANCE_BUCKET`。

### 2.4 平移 LogSumExp、Helmholtz 自由能与数值容限
- 平移 LogSumExp：$m = \max_j (z_j / T)$，
  $$\text{LSE}(z; T) = m + \ln \sum_j \exp\left(\frac{z_j}{T} - m\right)$$
  相对 60 位高精度 `decimal.Decimal` 参考基线误差要求 `< 1e-6`。
- Helmholtz 自由能：$E(x; T) = -T \cdot \text{LSE}(z; T)$；当 $E(x; T) > E_{\max}$ 或最高校准概率低于阈值或品类/故障不在允许集合内时，触发 `OOD_REJECTED` 并回退人工核价基线。

### 2.5 推荐价、毛利底线与补贴预算
设基准价 $B$（分），配件成本 $C$（分），主策略调整 $\Delta_1 = \text{bps}(B, a_1)$，第 $i$ 层延保优惠 $\Delta_i^{ext}$ 仅在归一化保内外状态为 `EXTENDED_WARRANTY` 时取 $\text{bps}(B+\Delta_1, d_i)$，否则为 0；bps 采用半远离零的确定性取整（±0.5 分）。

- 策略价：$P_s = B + \Delta_1$。
- 名义优惠：$D_{nom} = \max(0, \sum_i \max(0, -\Delta_i) + \sum_i \Delta_i^{ext})$，其中第一层含主策略负向调整，其余层调整恒为 0。
- 实际优惠：$D = \min(D_{nom}, \text{bps}(B, \text{max\_discount\_bps}))$；若 $D < D_{nom}$ 标记 `discount_compressed`。
- 推荐价：$Q = B - D$。
- 毛利底线：$F = \max(\text{min\_margin\_cents}, \text{bps}(B, \text{margin\_floor\_rate}))$。
- 毛利：$M_0 = Q - C$，最终 $M = M_0 + \text{subsidy}$；差额 $\text{deficit} = \max(0, F - M)$，出价后 `deficit` 应为 0。
- 补贴：若 $\text{deficit} \le \text{cap}$ 则 `subsidy = deficit`，否则在 `compression_enabled` 时把优惠收缩到 $D' = \max(0, \text{cap} + B - C - F)$ 后重新补贴；若仍不足，则退化为 `PRICE_FALLBACK_BUDGET_EXHAUSTED`（$D=0$, $Q=B$, `subsidy=0`），绝不为亏损报价动用实验预算。
- 单工单预算上限 $\text{cap} = \max(\text{max\_subsidy\_per\_ticket\_cents}, \lfloor \text{seeded} \cdot \text{max\_subsidy\_budget\_share} \rfloor)$，并与剩余预算取小。
- 预算扣减在 SQLite `BEGIN IMMEDIATE` 事务内完成，先按 `ticket_id` 查预留：命中即原样重放历史快照（`replayed=true`，不再扣预算）；未命中才计价、扣减并写入预留，`ticket_id` 唯一约束保证并发重试只扣一次。

### 2.6 旧报价对账
对账只读取报价当时写入的 `snapshot`，逐层重放 `price_adjustment_cents` 与 `warranty_discount_cents`，不读取当前实验版本：$P_s' = B + \sum_i \Delta_i$，$D_{nom}' = \max(0, \sum_i \Delta_i^{ext} - \sum_i \Delta_i)$，并校验 $Q = B - D$、`subsidy = max(0, F - (Q - C))`、`budget_after = budget_before - subsidy`、`applied_discount` 各层之和等于 $D$。任一不符即 `RECONCILIATION_MISMATCH`，全部通过为 `RECONCILED_OK`。

## 3. 退化状态码清单
- `VALIDATION_FAILED` / `VALIDATION_REJECTED_FALLBACK`
- `TIME_WINDOW_OVERLAP`
- `SRM_SKEW_DETECTED` / `EMPTY_TRAFFIC_BUCKET`
- `ZERO_VARIANCE_BUCKET` / `EMPTY_SERIES`
- `REWORK_RATE_7D_BREACH` / `COMPLAINT_RATE_7D_BREACH`
- `EMPTY_BUCKET` / `ZERO_CONVERSION_CONTROL` / `DEGENERATE_ZERO_VARIANCE_UPLIFT`
- `OOD_REJECTED` / `POLLUTED_TRAFFIC_ISOLATED`
- `STALE_REVISION_CONFLICT`
- `PRICE_QUOTED` / `PRICE_QUOTED_DISCOUNT_COMPRESSED` / `PRICE_BASELINE_REFERENCE`
- `PRICE_FALLBACK_BUDGET_EXHAUSTED` / `PRICE_FALLBACK_MANUAL`（重试命中历史预留时响应 `replayed=true`，不重复扣预算）
- `RECONCILED_OK` / `RECONCILIATION_MISMATCH`
