# 历史缺陷与隐式假设尸检报告

> 归档资料，保留 v0.1 立项时的范围、假设和取证口径。当前单机实现见[六条不变量](invariants_and_architecture.md)和[验收记录](verification.md)。

取证基线为 Spotter 的 `main` 提交 `6f9f451df3b45a3337998e83930b71cd8f850705`，可达历史 921 个提交。下文路径均相对该仓库。未标修订的行号固定在这一提交，`^` 表示该提交的第一父提交。可用 `GIT_OPTIONAL_LOCKS=0 git show <修订>:<路径> | nl -ba` 复查。检查了调度器、监督器、准备、派发、回放、收据、历史 diff 和仓库内的事故记录。只读，未导入项目、未读取运行中进程或查询设备。反例均可用离线夹具复现，不要在线上重放。

**证据分级**　“事故”有运行记录，“历史”有可定位的旧实现或回归修复，“风险”可由现有控制流构造。风险时序不等于已发生重复扣费、外部进程死亡或线上数据损坏。尤其要保留旧实现已有的优点，含 pidfd 身份检查、设备准入复查、冻结回执和独立回放审批。

## 先冻结计量边界

取执行链中职责为调度、进程隔离、资源监督、并发阶段、审批与收据的完整模块。第一组是队列与延迟批处理的直接入口及其工作单元。第二组负责同一执行链的宿主隔离、锁、启动审批、成对启动和并行回放。以文件为单位，业务判断与调度混写的行也保留。排除测试、文档、模型传输和解析器 `astra.py`、业务逻辑 `learning_demo_pair.py`、训练、仿真、历史审计脚本和其它批处理副本，避免重复入账。新侧计整个安装包，包含 CLI、SSH、校验和所有内嵌执行代码。

|旧文件|物理行|有效行|
|---|---:|---:|
|shared/mini_scheduler.py|465|409|
|shared/scheduler_runtime.py|481|443|
|shared/scheduler_worker.py|212|178|
|astra_repair/workflows/eval/supervise.py|341|305|
|astra_repair/learning_deferred.py|478|429|
|astra_repair/offline_repair/deferred_inputs.py|348|306|
|astra_repair/offline_repair/deferred_rate.py|127|106|
|astra_repair/offline_repair/decisions.py|116|97|
|**以上八文件**||**2,273**|
|shared/isolated_run.py|365|315|
|shared/artifacts.py|88|72|
|astra_repair/offline_repair/launch_policy.py|184|155|
|astra_repair/workflows/eval/launch_astra_demo_pair.py|406|367|
|astra_repair/offline_repair/parallel.py|286|254|
|**合计**||**3,436**|

按 Python token 覆盖的非空物理行去重，去除仅注释、缩进、换行及模块、类、函数文档字符串。多行 SQL、装饰器和单独闭合的括号计入。冻结上限 **1,718 SLOC**。复算见 `tools/sloc.py`，测试在没有旧仓库时也按固定分母验收。

## 设备、租约与终态

### H01　卡数、角色和端口互相推断〔历史 + 风险〕

`eda3a5f:shared/mini_scheduler.py:19` 只有两个卡槽。`356c642^:astra_repair/workflows/eval/launch_astra_demo_pair.py:148-153,202-206` 拒绝非 [0,1]。扩到八卡的 `f01bef2` 之后，`shared/mini_scheduler.py:16-27,341-357` 仍按 tag 枚举数量并将端口绑定到单卡，`shared/scheduler_worker.py:86-91` 要两类 GPU 列表相同，`astra_repair/offline_repair/launch_policy.py:38-45` 则要求两张不同的卡。`docs/mini_scheduler.md:17` 写 9440，但 GPU 1 的当前公式给 9431。

**反例时序**　给定三张不同型号的空卡 → 申请三 rank 被参数层拒绝 → 改用推理标签也被拒绝 → 另一个进程按说明连接旧端口。角色、可见设备及服务端点分别需要显式契约。旧测试 `tests/test_mini_scheduler.py:354-394` 覆盖八卡扩容。

### H02　路径、模型、预算与协议揉进代码〔历史 + 风险〕

`ecd24e7^:shared/configs/paths/server.yaml:1-5,11-14` 固化安装位置。`shared/scheduler_runtime.py:181-205,227-239` 按入口选解释器、目录形状和固定 worker 数。`astra_repair/offline_repair/deferred_inputs.py:61-89,95-119` 要求特定目录、名称、图像大小、模型及 parser。`astra_repair/offline_repair/parallel.py:24-41` 固化端口和预算。

**反例时序**　搬同一份数据至主机 B → 同 SHA 的配置因绝对目录不等被拒 → 只改模型名也必须发版 → 新版代码引入无关变化。薄适配应注入参数、设备图和内容引用，路径与设备不能由实验名推出。

### H03　两把同伴锁被算成两个作业〔历史 + 风险〕

`shared/scheduler_runtime.py:165-178` 把外部 infer 锁逐卡展开，却把外部 train 全部合并。`shared/mini_scheduler.py:173-191,372-375` 按列表长度扣标签槽。`c3976cb` 引入 `astra_repair/workflows/eval/supervise.py:187-221`，仅对能证明身份的特定同伴做合并。`tests/test_astra_dual_track.py:127-154` 覆盖该特例。

**反例时序**　队列 A 的一项作业独占 a、b → 队列 B 观察到两个 infer 锁 → 并发上限 2 已满，空闲 c、d 无法开工。反向给两个独立 train 各一把锁又少算一项。作业身份必须和设备边数量分开表示。

### H04　就绪即抹去全部预留，采样存在时间差〔历史 + 风险〕

`shared/mini_scheduler.py:166-167,191,217-220,255-283` 只扣 LAUNCHING 预留。`shared/scheduler_runtime.py:253-260,340-342` 启动复查可防一次变化，但自定义就绪仅凭文件存在。`356c642` 为特定入口加了双采样，现见 `astra_repair/workflows/eval/launch_astra_demo_pair.py:158-176`。`shared/gpu_budget.py:1-5` 已明确分配器上限的限制。

**反例时序**　采样空闲 30 GiB → A 声明峰值 18，实用 2 即写 ready → B 需 18 被接纳 → A 再增长 16 或外部进程抢走 20 → 显存不足。双采样只能缩窄检查窗口，还需持有全周期承诺和余量。

### H05　外部 PID 与设备的多对多关系丢失〔风险〕

`shared/isolated_run.py:154-166` 依赖进程环境角色，`shared/scheduler_runtime.py:160-179` 不列出无标记外部 PID。`astra_repair/workflows/eval/supervise.py:33-59,162-177` 会逐卡采样，但汇总字典按 (pid,ticks) 覆盖，读不到 ticks 则跳过。`astra_repair/experiments/astra_seed100_h50_astra62_grounded_b72_r01_closeout.md:44-46` 记录四个外部身份消失，原因未知。

**反例时序**　一个未打标进程在 a/b 同时分配 → 采样先 a 后 b → 摘要只剩 b → PID 复用后仅看 PID 又会串人。应保留节点、设备、启动身份和每次水印。没有因果证据不能把外部退出归咎于调度器。

### H06　原生完成后在清理期被误取消〔事故，已修复〕

`astra_repair/experiments/step0c_segmented_residual_fidelity.md:54-56` 记录故障。旧临时监督脚本未在 `d099b8b^` 版本化，不虚构其行号。可定位修复为 `astra_repair/workflows/eval/supervise.py:62-66,91-110,139-148`，粘性取消来自 `shared/mini_scheduler.py:98-107,205-216`。回归 `tests/test_astra_supervise.py:15-66`。

**反例时序**　native 写 completed → GPU context 释放，队列仍 RUNNING → 空闲 18.5 GiB 高于运行线却低于启动线 → 旧监督器 cancel → 完成被覆盖。另见 `astra_repair/experiments/astra_seed100_h50_astra62_seg_edit_b31_r01_closeout.md:24` 的 stopped 与队列 FAILED 双重语义。任务终态、是否继续派发、资源告警应相互独立。

### H07　按进程取消替代按条排空〔历史 + 风险〕

`5fc085e^:shared/scheduler_worker.py:147-166` 在取消后直接进入清理。修复后 `shared/scheduler_worker.py:176-197` 对 train 有特例。`astra_repair/offline_repair/decisions.py:64-100` 的中断仍向所有在途操作传 cancel，`astra_repair/offline_repair/astra.py:563-592` 清理该 CLI。原来的 `shared/scheduler_worker.py:35-49` 已有 pidfd 和 token 保护，不能误报它会给任意外部 PID 发信号。

**反例时序**　四条已被接受 → 想在这批结束后停 → 发送中断 → 尚未写完成事件的 CLI 退出，服务器仍可能收费。正常排空只能阻止后续领取。

## 派发、预算和崩溃恢复

### H08　预算只在启动时读取，延长额度要另造运行目录〔事故记录中的操作限制〕

`astra_repair/learning_demo_pair.py:976-985,994-1009,1015-1030` 固定 limits 和 epoch。`astra_repair/learning_deferred.py:199-209,293-298` 也构造一次 Guard。`astra_repair/experiments/astra_learning_seed100_h50_astra63_r01_continuation.md:11,50-54` 明载原提交启动只读一次，需等到自然止损后由另一提交继承时钟与已闭合前缀。`2824def` 和 `tests/test_astra_budget_extension.py:63-90,152-173` 做了专门约束。

**反例时序**　第十条后扩额获批 → 原 worker 仍读旧上限 → 作业止损 → 只有连续闭合的前缀可接续。若新目录直接重置时钟和累计值，预算会被重复授予。控制修订应与实验身份分开，保留第一次派发的时钟。

### H09　并发检查未为在途用量预留〔风险〕

`astra_repair/learning_deferred.py:212-230,250-258,300-314` 汇总已报告用量，锁只保护检查和报告。`astra_repair/learning_demo_pair.py:887-899` 对未报告项只计 unreported。`astra_repair/experiments/astra_learning_seed100_h50_astra63_r01.md:37` 明示单请求可跨线。

**反例时序**　剩 100，四线程先后看见剩 100，各需最多 80 → 全部派发 → 结算到 320。提前停的前十条 barrier 不能代替额度预留。需要串行核算已用、预留和本次上界，并保守处理未知用量。

### H10　固定线程池和立即补位阻止平滑降并发〔风险〕

`astra_repair/offline_repair/decisions.py:30-44,60-86` 固定 effective，一完成就补满。`astra_repair/learning_deferred.py:275-280,453-470` 要求决策 worker 数与批准时相同，回放只准单 worker。`tests/test_astra_deferred.py:71-83,143-164` 把该限制写入测试。

**反例时序**　四个任务在途 → 人要求降至 1 → 第一个完成立即补位 → 改命令重开又因 worker 值不匹配被拒。并发应作为有签批上限的独立运行控制，降容不撤回已经授予的许可。

### H11　已受理但未闭合与从未发出不可判别〔风险〕

`astra_repair/offline_repair/astra.py:422-457,533-556,593-619` 先写 request、started，再 spawn、写 process，最后写 transport 和完成证据。`astra_repair/offline_repair/launch_policy.py:15-21` 采用零额外重试。旧代码会尝试 harvest 并在证据不足时触发 TransportPending，不能据此声称它必然重发。`tests/test_astra_deferred.py:299-320` 仅在验证和封存之间抛 OSError。

**反例时序**　A 写 request 后尚未发送就断电。B 已发送且远端计费，返回途中断电。两次重启都只剩 started → 重试会在 B 重扣，不重试会在 A 漏派。若父进程死在 spawn 与 process.json 之间还可能遗留子进程。需要在途隔离、稳定幂等键及只闭合不重发的对账入口。

### H12　把错误文本当作未受理证明，冷却和派发分离〔风险〕

`astra_repair/offline_repair/deferred_rate.py:20-59,70-84,97-127` 排除了多类不安全证据，但仍会匹配最后的 CLI 诊断文本，marker 与全局冷却分两次写。`astra_repair/learning_deferred.py:172-177,250-253` 等待结束与真正发起调用分离。`tests/test_astra_deferred.py:174-227` 已覆盖常见 429 误判。

**反例时序**　代理曾见上游 429，后一次转发账单未知 → 客户端退出，stderr 留有 HTTP 429，事件为空 → 正则命中 → 重发有重复计费风险。另一时序为 W2 已通过 wait → W1 发布退避 → W2 仍能发起请求。只有明确未受理、零副作用的结构化证据才能重试，冷却与准入要共用事务边界。

### H13　同名 tmp 与 rename 缺少掉电持久化〔风险〕

`shared/artifacts.py:24-29`、`shared/scheduler_worker.py:17-20` 用固定临时文件后 replace，无文件或目录 fsync。`astra_repair/offline_repair/astra.py:310-322` 原文直接写入，完成回执另写。`astra_repair/offline_repair/launch_policy.py:132-140` 对共享账本已有独占锁。

**反例时序**　对无共同锁的目标 W1 打开 tmp → W2 截短同一 inode → W1 rename → W2 继续写已发布文件。另一时序为 rename 返回 → 断电 → 目录项或内容未持久。单纯 SIGKILL 不能模拟控制器丢失写缓存。应唯一临时名、文件同步、原子发布、目录同步，最后提交引用。

### H14　协议、回执和总索引分步落盘，半截 JSON 破坏恢复〔风险〕

`astra_repair/learning_deferred.py:94-150,281-298,311-335` 多文件重算 SHA 并校验集合。`astra_repair/offline_repair/astra.py:249-252,270-271` 逐行解码 reader，`shared/artifacts.py:21-22,56-60` 直接解码。`tests/test_astra_deferred.py:249-297` 验证回放前整批复核。

**反例时序**　已收到 turn.completed → reader 最后一行只写了左花括号 → 解析抛错，未形成 binding → 重建整批索引受阻。另一条有完整证据也可能被同一入口挡住。应以条目为单位隔离，不能因总索引缺失重新计费。

### H15　前缀式恢复无法表达乱序闭合〔事故 + 历史〕

`95c52a1:runs/debug/step0c_segmented_residual_fidelity/replay.py:145-150,190,241,258` 每次遍历整批。`astra_repair/experiments/step0c_segmented_residual_fidelity.md:52` 记载第九条 SIGTERM 后只补两条。`0140485:runs/debug/step0c_segmented_residual_fidelity/replay.py:151-163` 增加严格前缀恢复。`astra_repair/learning_demo_pair.py:454-490,994-1018` 也有前缀约束。新延迟入口在 `astra_repair/learning_deferred.py:281-292,309-312` 已按条目跳过。

**反例时序**　并发 A/B/C，B 先落盘 → 断电 → 连续前缀为空 → 旧脚本整批重跑或拒绝续接。需求是按稳定条目身份取差集，连同已拒收、已隔离项保留分母。

## 契约、审批与观测

### H16　决策、回放与本地目录相互锁死〔历史 + 风险〕

`astra_repair/learning_demo_pair.py:794-839,1012-1036` 在同一轮中决定、等显存、启动回放、发布组合回执。`586e747` 增加延迟阶段，`6f9f451` 只改 README。`astra_repair/learning_deferred.py:69-91,323-350,352-379` 仍依赖 B、固定文件名、本地策略 URL、原轨迹路径和双卡。`astra_repair/offline_repair/deferred_inputs.py:122-143` 甚至核对样本路径字符串。

**反例时序**　决策已完成但 GPU 忙 → 耦合入口阻塞下一决策。将已封存的结果按原字节拷到另一台机器 → 目录绝对路径变更 → 延迟入口也可能拒绝。跨机消费应只传递显式输入和内容摘要。

### H17　reader v2/v3 与回执重新解释〔历史 + 风险〕

`45d39c4^:astra_repair/offline_repair/astra.py:26,180-189` 按数量和参数拒收。v3 在 `astra_repair/offline_repair/astra.py:115-159,273-281,347-379` 有证据地对账，未 pin 的旧回执会被重新分类。`astra_repair/experiments/astra_seed100_h50_astra62_demo_b31_r01.md:103` 有两次实际缺失完成事件。`tests/test_astra_reader_errors.py:78-92,202-230`、`tests/test_astra_dual_track.py:191-223` 回归历史判据。

**反例时序**　reader 两个相同调用，CLI 第一条丢 completed，第二条成功 → v2 拒绝 → 未锁 parser 的消费方升级 → 相同证据得出不同结论。契约版本与实现都要进入审批和产物，迁移需要显式新阶段。

### H18　私有 Python 类型和隐式函数签名造成回放故障〔两起事故〕

`b3372af:shared/pi05_trajectory.py:42,355,510-513` 使用带模块名的 pickle。`astra_repair/experiments/astra_seed100_dev42_demo_pair_r01.md:52-54` 记录找不到 rpc.pi05_trajectory。`2f987cf:shared/learning_rollout/runtime.py:25-32` 替换三参工厂，`2f987cf:shared/eval_pi05_robocasa.py:89-95` 无条件传四参。见 `astra_repair/experiments/astra_seed100_h50_astra62_seg_edit_b31_r01_closeout.md:3-7,20-24` 和修复 `e96fea4`。

**反例时序**　旧快照随包移动 → 反序列化在第一例即失败。另一次为两条付费决策均有效 → 回放时工厂多收一个参数 → 2/31 闭合、0 回放。版本化 JSON 可消除跨 Stage 的 Python ABI 依赖，插件内部依赖仍须做离线烟测。

### H19　提示、Schema 和消费者校验不一致〔事故，已修复〕

`1a59ce4^:astra_repair/offline_repair/forward.py:69-78,88-89,99-104,176` 在文本长度之外加了句数限制。`astra_repair/experiments/astra_seed100_h50_astra62_fwd2x25_b31_r01_summary_bug_audit.md:3-9` 记录六条误拒。

**反例时序**　返回动作合法且摘要三短句，长度符合 Schema → 校验器按标点拒收 → 已收费却未执行。核心应只核验声明的封装与版本，领域语义放在已冻结的薄插件，保留可重验结果。签名不保证业务校验正确。

### H20　主分支变化有时误杀，有时又不代表批准〔事故 + 风险〕

`acc2ef5:astra_repair/workflows/eval/launch_astra_demo_pair.py:45-60` 将任意非 Markdown 变化拦下。`astra_repair/experiments/astra_seed100_dev42_demo_pair_r01.md:58-72` 记录无关 YAML、启动期间文档提交、20 对后 dirty 三个事件。基线 `astra_repair/workflows/eval/launch_astra_demo_pair.py:61-105` 放宽部分目录。通用 `shared/scheduler_runtime.py:98-135` 只验证 commit 和跟踪文件。`astra_repair/offline_repair/deferred_inputs.py:239-283,286-323` 已验证单一审批标记和多项 SHA，仍依赖能写入 main 的人遵守流程。

**反例时序**　合法输入未变 → 无关 YAML 提交 → 旧版等待失败。反向让配置与审批标记由同一写入者一起改，重算 SHA → 单纯比对文本无法证明是指定签批人。另见 `astra_repair/experiments/astra_seed100_h50_astra63_grounded_b103_r01.md:3-11`，决策批准不等于回放批准。

### H21　Python 入口解析和 Path 序列化阻断派发〔历史，已修复〕

`1fe6b50^:shared/isolated_run.py:140-146` 逐个剥离旗标，实际调用可见 `astra_repair/workflows/eval/launch_astra_demo_pair.py:308-310`。`51b30c5^:shared/mini_scheduler.py:86,367,403` 将 Path 直接放入 spec。回归 `tests/test_mini_scheduler.py:328-353`。

**反例时序**　解释器收到组合参数 -Bu → 旧包装器误当脚本路径。另一条是显式 checkpoint 被解析为 Path → 写队列 json.dumps 抛 TypeError → 默认路径测试仍绿。跨界只传经过校验的 JSON，调用约定固定，参数保持数据类型和原文。

### H22　来源回执变量被覆盖，命名空间包判错〔历史，已修复〕

`267f44f^:shared/isolated_run.py:53-58` 要求每一个模块都有 __file__。`37d4d0d^:shared/isolated_run.py:45-60` 复用 origins，把包名到来源的映射覆盖成最后一个模块路径列表。修复位置 `shared/isolated_run.py:45-65`。

**反例时序**　加载命名空间子包 → 无文件路径导致误拒 → 支持多路径后又复写同名局部变量 → 回执无法逐包证明来源。需要验证实际运行字节并固化有明确键名和类型的来源映射。

### H23　队列只保留最后状态，读路径难以自动对账〔风险〕

`shared/mini_scheduler.py:40-58,109-135,306-331,430-443` 的 status 已使用 mode=ro，但输出为拼接表格。note 可覆盖 reason。`shared/scheduler_runtime.py:22-26,459-481` 要额外读取进度文件，`shared/mini_scheduler.py:233-237` 的容错只在 refresh 路径。旧测试 `tests/test_mini_scheduler.py:510-532` 检查只读和分母。

**反例时序**　队列先读取旧状态 → 写方完成并替换 summary → 展示混合两个时点。若 JSON 截断可中断整屏。Agent 解析包含空格的 reason 也无法稳定分列。应在一个一致快照里返回版本化对象，读路径不修复数据，不创建 WAL 辅助文件。

### H24　分离队列、启动许可和旧尝试回执〔风险〕

`shared/mini_scheduler.py:119-135,255-290,457-462` 的 daemon 锁以队列目录为界，claim 条件只检查单行。`astra_repair/workflows/eval/supervise.py:307-315,331-333` 中央查询和独立 queue.db 插入分离。`shared/isolated_run.py:41-42,169-181` 锁域随 runs 根变化。`shared/scheduler_runtime.py:213-217,344-361` 校验 boot 与 token，但超时缺回执只能判 FAILED。

**反例时序**　两个不同根的协调器都见同一空卡 → 不同 DB 和锁路径各自成功 → 各自在对方进程可见前通过复查 → 重复放置。另一时序是启动后主机重启 → 旧收据无法证明当前在途 → 人工全量重投有重复副作用风险。单个受管拓扑只设一本本地账，失联必须保留占位，禁止从 PID 消失推导可重发。

## 回归索引

`tests/test_stateful.py` 中的规则与不变量按下表覆盖上述故障类别。状态机测试的是通用机制，真实业务解析和仿真语义仍归适配器。具体规则、SIGKILL 切点与复跑计数见 [验收记录](verification.md)。

|状态机|历史编号|必须长期保持的性质|
|---|---|---|
|ResourceMachine|H01–H06、H24|角色可行才整组占位，按尝试计数，保留设备水印及外部身份，采样和清理不撤销完成|
|StackMachine|H03–H06、H09、H11、H24|单卡共享的真实活跃项和全程峰值承诺分别核算，复采失败只释放尚未启动的许可，未知项不能腾空资源|
|DispatchMachine|H06–H15、H24|准入串行核算，降容与排空不杀在途，未知不重发，只在明确未受理后退避，闭合不可逆|
|ContractMachine|H02、H14–H23|冻结身份、独立阶段、版本与证据全匹配，篡改与半截文件不引起重计费，观测不改状态|
|CrashMachine|H07、H11–H15、H24|真实子进程崩溃及重启争用，已计费键最多一次，有完整收据就恢复，否则隔离|
