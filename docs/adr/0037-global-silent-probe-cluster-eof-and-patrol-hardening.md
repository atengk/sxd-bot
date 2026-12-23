# 37. 全局持久化静默探测调度、多号 EOF 闪断分流与巡检零元宝加固

- **状态**: Accepted
- **日期**: 2026-12-23
- **决策者**: Ateng
- **关联 ADR**: 修订 ADR-0022、ADR-0028、ADR-0036

---

## 背景与问题陈述 (Context)

基于线上容器 `/data/sxd-bot`（`sxd-bot-server`）的真实运行日志与 SQLite 状态库排查，暴露出以下稳定性、安全与可观测性问题：

1. **全员避让后永不重连的静默探测死锁**：
   - `AccountSessionManager.trigger_evade()` 同时将 `hosting_enabled` 置为 `0`、把探测到期时间仅写入内存字典 `_silent_probes`，并取消 `_hosting_worker`；
   - 全仓库仅在 `_hosting_worker` 内部调用 `check_silent_probes()`。当所有账号同时进入避让态时，无任何活跃协程检查探测到期时间，账号永久离线（线上双号停机超过 55 小时），且前端因 `Math.max(0, ...)` 长期卡在“预计 0秒 后静默探活自愈”。
2. **多账号同秒 EOF 误判为玩家顶号**：
   - 线上日志确认大号与小号在 `2026-12-21 02:42:11` 同秒收到服务端 EOF，因各自 15 秒心跳睡眠相位不同，大号于 `02:42:13`、小号于 `02:42:20` 相继触发避让，将区服维护/网络闪断误判为双号同时微端顶号。
3. **巡检频率过高与零元宝红线缺口**：
   - `_hosting_worker` 实际每 180 秒（而非注释与 ADR-0022 所述的 30 分钟）执行全套 12 项巡检，并无差别盲开 31~42 个未知 `type=2/11` 道具；
   - 小号 `tb_audit_log` 累计 26 条 `-2 / -4 / -6` 递增元宝扣减记录（大号 0 条），时间高度集中在 `peach_pet` 执行瞬间及其后 31~49 秒；同时查明 `farm.py` 重复调用 `Mod 13 Act 12/13` 且未校验 `ingot_cost == 0`，`peach_pet.py` 盲发 `Mod 48 Act 2` (`feed_pet_animal(0)`)；
   - `core/security.py` 将 `(13, 25)` 误标为元宝招财神符（字典实为 `Farm.harvest_new`）。
4. **协议契约、异步阻塞与可观测性缺陷**：
   - `protocol/contracts/mod_13_farm.py` 的 `FarmGetFarmlandinfoListResp` 误用 `read_json()` 导致每 3 分钟刷 `WARNING`；`farm.py` 经典收获 `Mod 13 Act 6` 与 `practice.py` 旧版 `Mod 0 Act 37` 持续超时；
   - `_hosting_worker` 在事件循环内同步调用 `WebAuthFetcher.resolve_credentials()`；
   - `web/app.py` 日志桥接器仅挂载 `"sxd_bot"` 导致 SSE 控制台收不到业务日志，且访问日志暴露明文 `?token=`；
   - 前端首页“小助手达成率”误用在线托管率计算，且 `Mod 52 Act 0` 存库快照字段明显错位。

---

## 架构决策 (Decision)

### 1. 全局持久化静默探测调度器（解决重连死锁）
- 在 SQLite `tb_accounts` 增加 `evade_probe_at REAL NOT NULL DEFAULT 0.0` 与 `evade_reason TEXT NOT NULL DEFAULT ''` 列，触发避让时持久化，解除避让时清零，确保跨容器重启不丢失恢复计划。
- `AccountSessionManager` 维护独立于单个账号协程之外的全局后台探测协程（每 15 秒轮询 SQLite 中 `evade_state='evading'` 且到期 `evade_probe_at <= now` 的账号并触发恢复），即使全员离线或避让也持续运行。
- 前端在倒计时归零后准确展示“即将静默探活恢复…”，不再永久停在 `0秒`。

### 2. 单号避让与多号 EOF 闪断分流（修订 ADR-0028）
- 收到明确顶号通知包（`Mod 100 Act 22`；保留 `Mod 0 Act 15` 兼容检查）时，立即触发永久避让让位。
- 收到活跃态纯 TCP EOF/Reset 时：
  - 若 15 秒滑动窗口内仅单个账号断开，仍遵循 ADR-0028 立即避让（避免误顶手动上号的玩家），由全局静默探测 60 分钟后自动恢复；
  - 若系统启用账号 ≥ 2 且 15 秒滑动窗口内已有 ≥ 2 个账号收到纯 EOF，则判定为区服维护或网络闪断：**自动回滚窗口内首个刚被设为避让的账号**，并将受影响账号全部切换为指数退避自愈重连（5s、15s、30s、60s）。

### 3. 巡检节奏归位与零元宝双重加固
- 常规业务巡检周期恢复为 30 分钟（1800s），仅按低频（默认 180s）执行只读 `query_all` 态势同步；移除自动巡检中的无差别背包盲开调用（保留手动【一键使用】与空间不足时的安全清理）。
- 移除 `farm.py` 中重复且未校验元宝成本的摇钱树 `Mod 13 Act 12/13` 逻辑（统一交由 `money_tree.py` 管控）。
- `peach_pet.py` 默认跳过 `Mod 48 Act 2`（神龙培养）发包，同时在 `IngotFirewall` 默认拦截 `Mod 48 Act 2`（除非 `allow_ingot=True`）。
- 修正 `core/security.py` 中误标 `(13, 25)` 的防火墙条目（`Farm.harvest_new` 非元宝动作）。
- 在 `SXDClient` 内维护最近 10 条出站 `(mod, act, payload_hex)` 环形缓冲；一旦 `Mod 0 Act 3` 捕获元宝减少，自动将该轨迹写入 `tb_audit_log.details` 以便精确取证。

### 4. 契约修复、异步登录与安全可观测性
- 修复 `FarmGetFarmlandinfoListResp` 契约编解码（匹配官方二进制字段结构而非 `read_json()`）。
- `farm.py` 经典收获增加连续超时熔断与土地调试摘要；`practice.py` 仅在 `Mod 584` 不可用时才回退探测旧版 `Mod 0 Act 37`。
- 将 `WebAuthFetcher.resolve_credentials()` 迁入 `asyncio.to_thread()` 执行，消除事件循环阻塞。
- 日志桥接器挂载至 root logger（过滤 `uvicorn` 与无关噪声）并对 `token`、`password` 等敏感字段统一掩码；同时为 `uvicorn.access` 添加轻量脱敏过滤器掩码 `?token=` 查询参数。
- 首页卡片语义修正为“在线托管率”，并在 `QueryService.query_assistant()` 中额外留存 `raw_payload_hex` 供后续实机校准 `Mod 52` 字段。

### 5. Web 控制台前端重构
- 彻底移除不稳定/开发态 CDN `tailwindcss.min.js`，改用自包含原生 CSS 设计令牌、明暗双模 `color-scheme` + `light-dark()` 变量、响应式 Grid/Flex 布局与清晰层级，保留 Vue 3 单页零构建特性与全部业务交互。

---

## 影响与权衡 (Consequences)

### 正向收益
- 全员维护断线不再导致永久停机：多号同秒 EOF 可在 15 秒窗口内自动识别并回滚重连；即便单号避让或容器重启，持久化全局探测也会准时自愈。
- 零元宝防线补齐漏洞并具备出站轨迹取证能力；药园/练功无效超时与切面报错大幅下降。
- SSE 实时日志恢复可见且访问口令不再明文落盘；前端不再依赖不可靠脚本 CDN，视觉与交互显著改善。

### 权衡与后续动作
- **神龙培养暂跳过**：`Mod 48 Act 2` 在确认真实免费条件前默认拦截，宁可少一份微薄神龙经验也不冒扣元宝风险。
- **远端线上保持现状**：本次决策仅落盘本地仓库并经测试验证，待维护者审阅发布新镜像后再更新远端容器。
- **待校准项**：待下次连接实机后采集 `Mod 52 Act 0` 的 `raw_payload_hex` 与经典药园土地字段，完成最终协议校准。
