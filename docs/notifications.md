# 实验结束后通知原 Codex 会话

`keel-notify` 与 `keel` 一同安装。它只观察显式登记的作业。调度器可以单独运行，通知服务故障不会占用调度槽位、改变结算或解除任何隔离。下面的接入命令会向指定会话真实排队，可能触发推理和额度消耗。只想验证程序时请使用文末的假客户端测试。

## 配置与启动

从仓库根目录查看 [示例配置](../examples/notify.json)。所有路径都以配置文件所在目录为基准，支持 `~`。每个队列只使用一份持久通知目录。升级到新账本时为新队列配置独立的 `state_dir`。两个终端都设置相同的 `KEEL_HOME` 和 `KEEL_NOTIFY_CONFIG`，也可在命令的前后传入 `--config FILE`。

|配置项|含义|
|---|---|
|`keel_home`|已由 `keel init` 初始化的队列，须与普通作业命令使用的目录相同|
|`state_dir`|私有收件箱，位于主账本外。首次创建为 0700，保留 `notify.db` 及 SQLite 恢复文件|
|`codex_binary`|可信的本地可执行文件。服务读取配置时解析链接，投递时直接传 argv|
|`codex_home`|与原会话共用的、已配置的 Codex 数据目录。必须存在、可写且位于主账本外|
|`poll_seconds`|扫描周期，示例 5 秒。队列最大事件序号和订阅集合均未变化时跳过明细扫描|
|`delivery_timeout_seconds`|一次投递中执行外部命令和启动重试的总时限，示例 30 秒。服务不等待模型完成推理|
|`max_auto_wake`|示例为 1，每个工作流最多自动唤醒一次。设为 0 只留本地记录|
|`max_start_retries`|仅在能够证实程序未启动时允许追加的启动次数。示例为 2，即最多尝试启动三次|

配置是本地操作者的信任边界。八项均由外部文件提供，禁止未知字段。变更配置后重启服务。服务检查文件类型、执行权限，并实际在两个数据目录创建、写入、同步和移除小型探测文件。预检不调用客户端，不验证登录、daemon 连接或具体会话是否可用。

```bash
export KEEL_NOTIFY_CONFIG="$PWD/examples/notify.json"
export KEEL_HOME="$PWD/.keel/demo-notify/ledger"

# 第一个终端。首次初始化示例队列，之后直接启动服务
keel init examples/research_workloads/machine.json
keel-notify serve --json
```

通过预检后，前台服务输出一行含 `service_active=true` 和队列 UUID 的就绪消息。可用 Ctrl+C 停止。`serve --once` 也会实际投递，扫描一次后退出。已有服务运行时，第二个实例会因同一目录的排他锁而退出。

```bash
# 第二个终端。在原会话内，使用和上面相同的环境
keel-notify submit examples/research_workloads/fit.json --wake --json
keel run fit
keel-notify ps
keel-notify ps --json
```

`submit` 读取 `CODEX_THREAD_ID`，也可在登记时用 `--thread UUID` 明确指定。只接受规范 UUID。若使用现有队列，运行 `keel-notify attach ID --wake` 即可。服务启动时无需继承原线程 ID。`keel-notify detach ID` 停止观察，保留历史和已用额度。已经开始投递时须等待该次结果。

服务离线、心跳过期或配置不符时，成功登记仍返回 `ok=true`、`data.service_active=false` 和明确的 `data.warning`。人类视图显示 WARNING。心跳使用单调时钟，还会检查服务锁。若提交成功但登记失败，请先用 `keel watch ID --json` 确认，再执行 `attach`。两个数据库各自提交，进程在两次提交之间中断时也应这样检查。

## 哪些事件会唤醒

- `done`、`failed`、`aborted` 和上游失败导致的 `dependency_failed` 使用调度器的作业级终态判定。失败但仍有可执行行的批任务继续等待。
- `uncertain_count > 0` 会优先产生 `uncertain` 警报，即使其他条目正在运行。一个代次内再次出现隔离项只更新主账本。签名解封后的终态是独立事件，仍受总额度限制。
- 等待签批、冷却、主动排空和暂停不会单独唤醒。应直接登记需要及时核账的作业。只订阅下游作业不会收取上游的隔离警报。
- 一个作业的所有依赖根都参与额度检查。兄弟节点共享根额度，多个根汇合时同时占用每个根的额度。对于没有依赖关系的后续提交，给每一份登记传相同的 `--workflow NAME` 可再共享一份额度。例如先提交训练、再提交依赖训练的扫描，仅希望在最终结果就绪时唤醒，就只对扫描执行 `attach`。
- `requeue`、服务重启、`ack`、`detach` 和原身份重新登记都不清除已用额度。已登记的会话、显式工作流和清单不能被替换。上限针对服务发起的投递次数，不能限制人工另建的独立工作流或绕开服务的调用。

[通知账本](../src/keel_notify/book.py)固定所属队列 UUID。每个作业按 `(job, generation, event_kind)` 去重。事件 ID 还绑定队列和清单 SHA。`event_seq` 表示观察时的作业事件序号，普通控制事件不会重置去重。服务重启后读取当前快照，不补发已经消失的短暂状态。终态与隔离事件都会在启动 CLI 前再次核验。投递之后的重排仍可能使已入队消息过时。

## 处理回执与故障

`keel-notify ps --json` 使用 `keel-notify/v1` 信封。`data.watches` 表示长期订阅和已占用额度，`data.events` 表示逐事件回执。`state` 展示处理进度，`delivery` 保留实际投递结论。`message_id` 是客户端的队列消息 ID，与 Keel 的 `queue_id` 分开。进程中断导致实际尝试次数不明时 `attempts` 为 `null`。

|状态|动作与保证|
|---|---|
|`watching`|等待符合条件的快照，不启动实验|
|`waiting_budget`|额度暂被同一工作流的事件预留。确定未启动的投递释放额度后，等待事件可依序领取。未知投递保留额度。|
|`claimed`|独立写事务内去重并预扣额度，尚未允许外部投递。重启先核验遗留领取，过期代次归还额度|
|`delivering`|落盘后才启动独立监督进程。超时或观察器消失时清理本次启动的客户端进程组|
|`queued`|客户端成功退出，回执中的消息 ID 和目标线程可核对。尚未证明原会话已经处理|
|`queued_resume_warning`|入队成功但有警告，可能未恢复会话。检查原会话和本地 daemon，勿重复投递|
|`delivery_unknown`|超时、崩溃、观察器中途死亡、非零退出或回执不可信。保留额度，禁止自动重发|
|`failed`|已确认未执行或禁止发出。查看 `reason`，例如 `wake_limit`、`superseded`、`detached` 或启动错误。仅留本地记录，不计入已用次数|
|`handled`|登记的原会话已显式确认。重复确认返回同一结论，保留首次确认时间和原始投递状态|

[投递器](../src/keel_notify/transport.py)使用 `codex queue --resume --thread UUID --message TEXT`。按 [Codex CLI 的入队语义](https://learn.chatgpt.com/docs/developer-commands?surface=cli#codex-queue)，恢复失败仍可能成功退出。任何已启动但结果不明的客户端都可能已经入队。这里优先防重复，接受需要人工核验的漏唤醒风险。

原会话先核对 `queue_id`、`sha`、`generation`、最新作业结果和处理记录。核验完成后执行以下命令。`EVENT_ID` 取消息给出的完整事件 ID。重新打开的 shell 如未继承配置，应显式传 `--config FILE`。

```bash
keel watch fit --json
keel audit fit --json
keel-notify ack "$EVENT_ID" --json
```

`ack` 校验当前 `CODEX_THREAD_ID` 与原登记一致，也适用于手工核验后的不确定投递。它不会签名、重试或修改实验。消息仅包含固定提示、标识、摘要和数值，不拼接日志、插件数据、异常文本或任意命令。客户端进程只收到最小环境。会话 ID 不能提供对同一系统账户的密码学隔离。请让自动唤醒的账户无法读取签批私钥及付费凭据，限制其实际权限。`strict` 作业继续在 `pending` 等待独立的 Ed25519 签批。

## 仅用隔离客户端验收

在安装好 `.[test]` 的环境中，从仓库根目录运行下列测试。它们生成临时配置、临时 UUID 和测试专用可执行文件，不需要真实 daemon 或凭据。

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -B -m pytest -q tests/test_terminal_views.py tests/test_notify*.py
```
