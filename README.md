# 持久工作流版次迁移台

巡展档案要先预留库位，再等外借许可，然后封装与交接。许可死线可能恰好撞上许可消息。巡展方可以在等待期间迁到新版，但库位仍由旧供应方保管。交接失败时，系统必须按实际发生的顺序解除封装和库位，并保留供应方未能确认时的悬停状态。

工作台使用合成命令、SQLite 和 Python 3.11+ 标准库。供应方回执由调用方提交，应用只产生可持久化派工凭据。示例中的时间均为同一逻辑时间轴上的整数刻度。

## 运行

在项目根目录直接运行，离线场景无需安装。

```text
python -B -m workflowdesk --db demo.sqlite demo
python -B -m workflowdesk --db demo.sqlite state
python -B -m workflowdesk --db demo.sqlite audit
python -B -m unittest discover -s tests -v
```

`demo` 由库位预留开始。v1 等待中的许可卡在第 12 刻度，迁到 v2 后仍以旧死线裁定并进入新版封装。第 19 刻度交接超时。反向派工先解封，再归还原库位。第一次解封回执不确定，查证为失败后可重试。演示在全新数据库最后返回 `compensated`。

### 单独运行子系统

每个入口都提供 `setup`、`normal`、`failure` 文件。用新库分别运行正常和失败组合。

| 入口 | 准备文件 | 对应正常与失败文件 | 主要实体 |
| --- | --- | --- | --- |
| `definitions` | `definitions-setup.jsonl` | `definitions-normal.jsonl`、`definitions-failure.jsonl` | 定义、步骤、升级映射 |
| `runtime` | `runtime-setup.jsonl` | `runtime-normal.jsonl`、`runtime-failure.jsonl` | 实例、等待、信号、转移 |
| `migration` | `migration-setup.jsonl` | `migration-normal.jsonl`、`migration-failure.jsonl` | 映射、迁移收据 |
| `effects` | `effects-setup.jsonl` | `effects-normal.jsonl`、`effects-failure.jsonl` | 正向效果、补偿、尝试、回执 |

```text
python -B -m workflowdesk --db effects.sqlite apply workflowdesk/fixtures/effects-setup.jsonl
python -B -m workflowdesk --db effects.sqlite effects workflowdesk/fixtures/effects-failure.jsonl
python -B -m workflowdesk --db effects.sqlite audit
```

`apply` 接受跨子系统命令，一个 JSON 对象占一行。子系统入口限制允许的操作。同命令 ID 重交等价 JSON 会返回原结果。若要在环境修复后重试曾明确拒绝的动作，使用新命令 ID。结构错误和命令 ID 内容冲突终止该次文件加载，之前已提交的命令仍保留。

## 输入和裁决

所有命令形如 `{"id":"confirm-17","op":"signal","args":{"instance":"folio-17","visit":2,"signal":"permit","at":12,"payload":{"permit":"P-7"}}}`。`id` 为证据身份，使用 ASCII 字母数字、点、下划线和连字符，首字母或数字。有效命令的业务拒绝保存为 `rejected` 与 `code`，并提交空业务变更。选定实例前请先查询 `state` 中当前版次和 `visit`。

| 操作 | `args` 字段 | 裁决和持久结果 |
| --- | --- | --- |
| `publish` | `family, version, start, required, steps` | 连续版次。所有步骤从入口可达，边必须闭合，无环。 |
| `authorize` | `family, source, target, approver, wait_map, data_map` | 为相邻版本登记不可变映射。每对等待须使用相同信号名。新数据的必填字段必须可构造。 |
| `start` | `instance, family, version, at, data` | 明确绑定版本，必填数据齐全，实例 ID 不可复用。 |
| `signal` | `instance, visit, signal, at, payload` | 准入开放等待的信号，时间在等待开启与死线之间，且严格大于关闭前沿。 |
| `advance` | `instance, through` | 声明此前事件均已提交，推进前沿。按事件时间和收据 ID 选最早信号。在死线同刻按已锁定的 `tie` 裁定。 |
| `cancel` | `instance, visit, at` | 运维显式关闭尚未到期且截止时刻内无已登记信号的等待，生成补偿。 |
| `migrate` | `instance, expect_version, expect_visit, target` | 以等待地址和版次做原子比较交换。保持等待开启、死线、同刻策略和既有信号。写新步骤和新数据。 |
| `dispatch` | `instance, direction, visit, at` | 正向只能派当前待执行效果。补偿只能派最高 `visit` 的未完成确认效果。命令 ID 为尝试令牌。 |
| `receipt` | `token, provider, result, at` | 供应方必须符合派工。明确成功、明确无效果失败或未知。未知暂停后续动作。 |
| `reconcile` | `token, provider, result, at` | 查证未知尝试为成功或无效果失败。补偿明确失败才取得重试资格。 |

步骤对象的字段按种类区分。

- `{"kind":"wait","signal":"permit","delay":10,"tie":"signal","on_signal":"pack","on_timer":"undo"}`
- `{"kind":"effect","provider":"vault","action":"reserve_v1","undo":"release_v1","next":"permit"}`
- `{"kind":"end","outcome":"complete"}` 或 `{"kind":"end","outcome":"unwind"}`

`wait_map` 允许仅为安全停点授权。`data_map` 的每个目标字段映射为 `{"from":"crate"}` 或 `{"const":"glass"}`，只允许引用源版保证存在的字段。输出对象只含映射构造的字段。补偿沿用每次已确认正向操作锁定的供应方、反向动作、数据和成功收据。

前沿语义是包含性的。若确认至第 12 刻度的所有信号已到齐，之后无法补录第 12 或更早的信号。账面 `settled_at` 是胜出事件的时刻；下一个节点的开启时刻取前沿命令的 `through`。新等待使用新定义的死线和同刻规则。供应方命令时间至少达到实例当前前沿，受理后会推进前沿。`failed` 表示供应方已确认该尝试没有效果，`unknown` 表示不能安全重派或推进。

## 状态与恢复

- `definitions.py` 校验不可变图和升级授权。`runtime.py` 管理事件前沿与关闭。`machine.py` 管理实例步骤与效果创建。
- `migration.py` 同时检查预期版次、等待地址、映射和当前阶段。`effects.py` 管理供应方凭证、结果查证和逆序补偿。
- `journal.py` 用 `BEGIN IMMEDIATE` 序列化写入。业务状态与原始命令、当时裁决同提交。业务拒绝用保存点隔离，意外中断会回滚整个命令。
- `audit` 从持久化的原始 UTF-8 命令行重建另一个临时磁盘库，逐表比较包括历史和已拒绝收据在内的全部行。它不会修改被审计的状态。磁盘库本身是本地信任边界，重演用于发现状态和输入不一致。
- 合成供应方层没有真实网络投递。`effect_key` 是逻辑效果身份，`token` 是此次尝试身份。外部执行器应依据两者和持久派工结果实现幂等。图上限为 128 步，只有等待步骤是活迁移停点。

## 运输温控记录

`transit` 子系统记录箱内合成温度。`register_monitor` 登记半开校准有效区间与读数修正量（`monitor, opens, closes, shift`）。`read_monitor` 接受 `calibration, at, raw`，保存当时校准后的整数值。`assess_travel` 接受 `instance, calibration, opens, closes, minimum, maximum, max_gap`，凭选定的单次校准出具 `within_limits`、`excursion` 或 `gap`；返回值额外带 `intervals`，逐段指出超温样本点或超过间距上限的空档 `[start, end]`。边界也计入相邻样本间距，既有核准记录可随 `audit` 重演。CLI 例子可加载 `transit-setup.jsonl` 后运行 `transit-normal.jsonl` 或 `transit-failure.jsonl`。

### 换机交接验收（两台温度计、同一条运输刻度）

途中换过一次温度计后，两批读数分属各自的 `monitor_calibrations`。`assess_travel` 只能用一段校准验收整段运输；`acceptance` 子系统（`workflowdesk/acceptance.py`，同时并入 `transit` 组）办理一次换机验收，先把两只表的时钟换算和责任交接放进同一条运输刻度，再枚举**合法交接链**：

- `register_clock_sync`（`monitors.py`，操作名也接受 `sync_clock`）登记新表时钟凭据：`calibration, slow_offsets`（或单个 `slow`），含义为 `运输刻度 = 本机刻度 + slow`（新表比运输慢的刻数）。已交付同步凭据可给出候选集合（如 `[1, 2]`，`authority:"credential"`）；可信原件只确认一个偏移（`authority:"original"` 且必须单值）。
- `register_handoff` 登记交接记录：`instance, old_calibration(A), new_calibration(B), handoff_times`（运输刻度上的候选交接刻），可选 `clock_sync` 绑定 B 的时钟凭据、`authority`（`evidence`/`original`）与 `evidence`（一对交接证据身份列表）。
- `accept_handoff`（别名 `accept_swap`、`assess_handoff`、`handoff_acceptance`）接受旅程 `opens, closes`、温限 `minimum, maximum`、`max_gap`，以及 `handoff` 记录引用或内联 `old_calibration/new_calibration/handoff_times/slow_offsets/clock_sync`。它对每个 `(slow, handoff)` 候选链分别裁定：A 只为 `[opens, handoff]` 作证（含交接当刻），B 换算后只为 `[handoff, closes]` 作证（含交接当刻，该刻两表均可提交读数）；每段沿用同一间距与温限规则。

裁决 `decision`：

- 唯一合法链（可信原件同时钉死偏移与交接刻）：链合格为 `release`（可整段卸货，`can_unload=true`）；交接后有效读数超温为 `excursion`；存在超过上限的空档为 `insufficient_evidence`。后两者都在 `intervals`/`blocked_intervals` 中给出使卸货不能确认的区间。
- 多条候选链且结果混合：出具 `partial` 部分验收。`quarantine` 是把所有候选链中**可能违规的最短区间**合并后的隔离区（同一超温读数在不同时钟候选下的位置取包络），`accepted_intervals` 是其余已确认合格、可照常入库的区段；`release_candidates` 列出一旦原件确认即可整段放行的 `(slow, handoff)` 链。若所有候选链都只有空档则直接 `insufficient_evidence`，若所有候选链的交接后有效读数都超温则直接 `excursion`。

每次验收以命令 ID 为主键写入 `handoff_verdicts` 并保存完整结果；旧放行结论不被后续补件改写。司机合法补交晚到的校准或读数并重开工作台后，新命令 ID 只能产生一条新的复验结论；旧命令 ID 重放返回当时结果，`audit` 从原始命令日志重建并逐表比对，旧结论仍能按当时证据复核。

0→12、间距上限 3 的标准场景见 `tests/test_acceptance.py` 与 `workflowdesk/fixtures/acceptance-{setup,normal,failure}.jsonl`：A 在运输刻度 0、3、6 合格；B 本机记 4、7、10（首样本超温，后两个正常），同步凭据只确定慢 1 或 2 刻，交接可能在第 5 或第 6 刻。枚举四条链得 `(1,5) excursion`、`(1,6) within_limits`、`(2,5) excursion`、`(2,6) excursion`：原件在途时部分验收把最短可能违规区间 `[5,6]` 隔离、`[0,5]` 与 `[6,12]` 入库；可信原件同时确认慢 1 刻与第 6 刻交接后签 `release`，B 本机第 4 刻（换算到运输第 5 刻）的超温读数因落在交接前而排除出有效接管（`excluded_evidence` 注明 `before_handoff_responsibility`），但仍保留在 `monitor_readings` 中留档。

`test_naive_sorted_splice_counterexample_has_no_legal_handoff_chain` 固定了反例：A 仅在运输刻度 0 有合格读数，B 本机 3、6、9 均合格；把两批原始时间戳常规排序拼合得到 `[0,3,6,9,12]`、间距恰好 3，看似连续合格，但在 `slow∈{1,2}`、`handoff∈{5,6}` 的任一合法链下 A 责任段 `[0,h]` 都有 5/6 刻空档，验收只能给 `insufficient_evidence` 与区间 `[0,6]`。未被同一条合法交接链覆盖的两份读数，不能拼成无断档的一路合格证据。

```text
python -B -m workflowdesk --db accept.sqlite apply workflowdesk/fixtures/acceptance-setup.jsonl
python -B -m workflowdesk --db accept.sqlite acceptance workflowdesk/fixtures/acceptance-normal.jsonl
python -B -m workflowdesk --db accept.sqlite audit
python -B -m unittest discover -s tests
```
