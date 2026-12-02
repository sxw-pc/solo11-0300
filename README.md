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

## 封装台订位

使用 `desks` 子系统或 `apply` 提交命令。`publish_window` 记录工位、半开时间窗和席数（`window, desk, opens, closes, seats`），同一工位的有效窗口不能重叠。`book_desk` 给一个仍待派工的效果保留一席（`window, instance, visit, at`）。订位用命令 ID 标识，`release_desk` 接受 `booking` 释放尚未用掉的席位。`check_in` 接受 `booking, at`，在对应窗口内按原效果合同派工，可直接把签到命令 ID 作为供应方回执令牌。已使用的席位占用该窗口容量；传统派工入口仍可处理未预约的业务。

### 成组择窗

值班员一次安排多份作业时，逐份下单会把只有单一可达窗口的订单挤出。成组路径把一组待订位订单作为整体裁决，每笔订单在自己的 `windows` 候选内择窗：

| 操作 | `args` 字段 | 裁决和持久结果 |
| --- | --- | --- |
| `preview_group` | `orders, require_all, at` | 只按当时实际剩余容量给出建议，不保留任何席位。每个 `orders` 元素为 `instance, visit, windows`（可选 `booking`），返回 `seated`、`unseated` 与各窗 `remaining`。预览不是预约，重放同一命令 ID 只返回原裁决。 |
| `book_group` | `orders, require_all, at` | 在写事务内按实际剩余席位重新裁决并一次成组确认。`require_all` 为真时全组到齐才落账，否则整组拒绝（`desk_group_unmatched`，空业务变更），绝不留下半组；为假时尽最大容量成交，未取得席位的订单列入 `unseated` 并注明原因。 |

择窗是订单到多席窗口的容量二分匹配，窗口按最早开窗优先。全组模式按 `(instance, visit)` 内容序处理，因此同一组需求在任何输入顺序下都得到相同的完整分配；尽力模式保留值班员的输入顺序作为偏好。容量始终从 `held`/`used` 订位实时统计：先前发出的预览在另一连接占走最后一席后不会被当成新预约，成组确认会用当下剩余席位重新裁决。成交生成的 `desk_bookings` 行与单笔 `book_desk` 完全一致，可继续 `check_in` 或 `release_desk`；订位 ID 默认为 `<命令ID>.<instance>`，也可用每笔订单的 `booking` 显式指定。
