# v0.1 验收记录

## 重跑

在仓库根目录和激活的 Python 虚拟环境中运行。下列命令不需要实际设备、供应商账号或 SSH 服务器。只在需要重新取证旧库时才传 `--baseline`。

```bash
python -m pip install -e '.[test]'
python -m pip check
python -B -m pytest -q -s --tb=short
python -B -m pytest -q tests/test_zero_hardcoding.py
python -B tools/sloc.py
python -B tools/sloc.py --baseline /data/code/Spotter
python -B examples/spotter_adapter_blueprint/dry_run.py
```

测试默认发现所有门禁。缺少 Hypothesis 会使收集失败。状态机使用 `database=None, derandomize=True`，关闭逐例时间上限，故障由规则本身注入。验证真实子进程的 14 个固定切点另有确定性用例，不依赖抽样命中。

## 缺陷和可执行回归的逐项对应

旧修订、路径、行号及反例时序见 [尸检报告](postmortem_archaeology.md)。下表中的状态机均位于 [test_stateful.py](../tests/test_stateful.py)，由 `test_interleavings` 运行。规则完成后执行独立模型检查。为便于阅读，D、R、S、C、K 分别表示 DispatchMachine、ResourceMachine、StackMachine、ContractMachine、CrashMachine。

|编号|旧问题|状态机规则|应保持的性质与补充检验|
|---|---|---|---|
|H01|卡数、标签和端口绑定|R.contend、C.issue、S.reserve|同一套字段覆盖 CPU、单设备、异构整组及 DDP。另用排列穷举检验角色匹配|
|H02|路径、卡号、预算和模型散落|C.tamper、C.issue|只使用审批过的参数和输入，执行前校验替换。另有全包 AST 静态门禁|
|H03|两把设备锁被算成两项作业|R.contend、S.reserve|竞争四设备两槽时二者最多各占一整组。按 token 计数，按设备边排斥|
|H04|过早释放预留和采样窗口|S.pressure、S.activate、R.missing_sample|复查完整承诺及余量。读数变化只返还未发出的许可，叠跑要求全部同意|
|H05|外部 PID 被合并或复用|R.external_allocation、S.pressure|逐设备对照 20 GiB 跳变、启动身份和最低空闲。另测同一身份在两卡、计数器缺失和 PID 复用|
|H06|清理期误取消已完成项|R.finish_during_pressure、S.complete、D.finish|外部压力无法取消已激活项或覆盖终态。另用运行时哨兵拒绝信号和 PID 操作|
|H07|中断代替按条排空|D.switch_drain、D.finish、K.kill_and_race_recovery|停止补位、允许乱序闭合，排空和异常消失有不同恢复语义|
|H08|启动时固化护栏|D.hot_limits、D.tick、D.restart|每次许可按新额度、首次启动时间和持久冷却计算。另测签名扩额与重复启动|
|H09|在途成本被漏算|D.admit、D.check、S.check|独立核算已用、预留和隔离项，输入及输出分别受限。另测实际账单超界后的冻结|
|H10|固定线程池机械补位|D.hot_limits、D.admit、D.finish|降并发不撤回，扩容可补位。阻塞式假服务验证运行中 1→4→1→drain|
|H11|计费后无闭合证据|K.kill_and_race_recovery、D.interrupted、S.reconcile|独立无去重账本按 item 和 K 均只出现一次。丢回执冻结并须签名对账|
|H12|429 文本误判和退避竞态|D.finish、D.tick、D.admit、K.kill_and_race_recovery|无副作用凭据才有重试资格。作业内冷却持久化，换 token 保留 K。另测歧义 429|
|H13|临时文件冲突及掉电窗口|K.kill_and_race_recovery、K.read_snapshot|未发布文件不能成为证据。另测多线程发布相同或冲突的字节、初始化中断及磁盘写满|
|H14|半截 JSON 破坏总索引|K.kill_and_race_recovery、C.torn_cas、D.finish|半截收据只隔离对应条目。已封存对象损坏要报错并阻断消费，不能重发上游|
|H15|只能按连续前缀续跑|D.finish、D.restart、K.concurrent_reopen|按主键取差集，任意顺序完成都不可退回，分母不变|
|H16|决策和回放绑在本机目录|C.sign_stage、C.issue|单独审批各阶段。菱形依赖按条目、内容和版本跨节点交接，不会补发决策|
|H17|reader 版本和旧回执漂移|C.tamper、C.issue、D.finish|同时把生产者和消费者改成 v2 也无法通过原 v3 签批，响应版本不符时隔离|
|H18|pickle 及工厂参数失配|C.tamper、C.issue|插件签名漂移在执行前失败。阶段间只传可验证 JSON，真实业务依赖仍须独立烟测|
|H19|领域语义校验多加条件|C.issue、C.check|多句、中英文、换行和长文本由输入到父对象完整保留。核心不额外解释标点|
|H20|无关提交误拦，审批标记可伪造|C.forged_approval、C.unrelated_changes_and_readonly_restart、C.sign_stage|无关文件不影响运行。错误密钥、摘要、阶段、伪造数据库标记或代码漂移均不能启动|
|H21|组合参数和 Path 序列化|C.issue、C.tamper|组合旗标和 Unicode 参数作为数据原样传送。另测带引号解释器路径、换行和 SSH 参数边界|
|H22|来源回执被最后一个包覆盖|C.tamper、C.unrelated_changes_and_readonly_restart|分别校验四份阶段、两份探针哈希及 manifest。对包外解释器和依赖明确保留信任前提|
|H23|混合时点状态与脆弱文本|C.unrelated_changes_and_readonly_restart、K.read_snapshot|对比观察前后整棵状态目录，另测未合并 WAL、命令错误、帮助、长列表和损坏审计|
|H24|分离队列与旧尝试回执|R.contend、S.reopen、K.concurrent_reopen、D.restart|同账本内全局串行准入，忙锁跳过，未知远端占位，旧 token 无权提交。不同账本不协调|

## 计量和隔离

- [固定分母](postmortem_archaeology.md) 中的 13 份旧模块直接从 Git 对象取回，按同一算法验证每个文件。98 处带行号的引文对应 48 个文件及修订组合。检查过路径存在、各段首尾行未越界。没有导入旧项目。
- `tools/sloc.py` 对 `src` 下每一个 Python 源文件计数。分母为 3,436 SLOC，分子为 1,354 SLOC，占 39.40628638%，减少 2,082 行，压缩 60.59371362%。前后均不计测试和示例。原项目的业务判断与调度同处一个文件时将整个模块记入，范围可逐项复算。
- [AST 测试](../tests/test_zero_hardcoding.py) 包含 47 个应触发红灯的源码片段、一个合法动态配置例、一次全包遍历和一个体量门禁。覆盖字面量、拼接、命名、导入、赋值、容器、关键字、比较式、默认值、设备选择调用和端口绑定。静态策略用于拦截配置回流，不能证明任意混淆代码的运行语义。
- 旧库只经禁用可选锁的 Git 读取。测试只运行自己的 CPU 子进程和假计费服务。真实设备、外部进程、真实 SSH、付费服务和仿真均未参与。SSH 参数经过内存截获和本地解释器回环，NVML 参考插件只使用替身模块和虚拟文件。
- 离线蓝图的拓扑、两份作业及输入共 62 行。验证双卡整组 4/4 和四并发决策重开账本后再回放 16/16。两组模拟实耗均为 92 输入单位、28 输出单位，未结预留均为零。另用已安装 CLI 只签批 prepare 和 decide，确认零预算、drain、resume 后停在 8/16 待签，采样事件为零。

|安装模块|有效行|
|---|---:|
|`__init__.py`、`__main__.py`|2 + 2|
|`cli.py`|165|
|`codec.py`|65|
|`engine.py`|263|
|`ledger.py`|265|
|`resources.py`|137|
|`runner.py`|20|
|`spec.py`|164|
|`storage.py`|138|
|`views.py`|133|

## SIGKILL 故障矩阵

[注入器](../tests/crash_worker.py) 仅允许当前测试子进程向自身发送 SIGKILL，不接收 PID。独立假服务在单独文件追加并 fsync 账单，无幂等缓存，不借调度器的去重结论做证明。下表是测试进程死后首次恢复的结果，尚未再次执行新任务。

|切点|本地最后证据|预期状态|
|---|---|---|
|transaction|领取 W 未提交|ready|
|reserved、arming|领取 W 已提交，激活 W 尚未提交|ready，退回本次尝试|
|activated|刚提交激活，尚未模拟扣款|uncertain，即使测试知道没有发送也不能自动猜测|
|billed、partial、temporary|已独立记账，收据缺失、残损或只有临时名|uncertain，保留预算和资源|
|linked、receipt、publishing、object、closing|完整收据已链接，覆盖目录同步前后、对象发布途中、提交账本之前|done，从收据完成结算|
|committed|结算 W 已提交|done，无恢复副作用|
|rejected|明确未受理的 429 收据已封存|ready，等待持久冷却，后续重试沿用 K|

每个切点还要通过并发恢复和两个新 Python 进程重启。另选八个切点，父进程完全不先读写队列，直接让两个新解释器竞争恢复。进程死亡无法模拟断电丢失控制器写缓存。尤其 linked 在目录 fsync 前断电，名称可能丢失，此时按缺失证据隔离。更多物理边界见 [状态机规格](invariants_and_architecture.md)。

## 本次安装包实测

2026-12-12，Linux，Python 3.14.7，cryptography 51.0.1、[Hypothesis 6.151.9](https://pypi.org/project/hypothesis/6.151.9/)、pytest 9.2.0 和 coverage 7.18.0。用 `pip wheel --no-deps --no-build-isolation` 构建，在全新虚拟环境中只从本地 wheel 安装，`pip check` 通过。安装目录中 11 份 Python 文件与源目录逐字节一致。此次交付的 wheel SHA-256 为 `be08bc5c0dff4f78a7c9e45d20d5fae4f9a9af49adcca65fb770538111a4ec5a`。构建时间戳可能让再次打包的文件摘要变化。

```bash
python -B -m coverage run --branch --source=keel -m pytest -qs --tb=short
python -B -m coverage report -m
```

**235 passed**，无跳过。安装包测得 1,047 条可执行语句与 312 个分支出口，未覆盖均为零。覆盖率按测试进程统计，worker 入口另有进程内协议检查。覆盖率和模型检查都不构成对真实硬件、远端或供应商行为的保证。

|用例文件|通过数|
|---|---:|
|test_approval_dag.py|40|
|test_chaos.py|32|
|test_cli.py|27|
|test_control_and_billing.py|49|
|test_nvidia_probe.py|6|
|test_resources.py|26|
|test_stateful.py|5|
|test_zero_hardcoding.py|50|

|状态机|轨迹配置上限|实际执行规则数|
|---|---:|---:|
|DispatchMachine|10 × 220|2,114|
|ResourceMachine|6 × 200|1,200|
|StackMachine|6 × 200|1,200|
|ContractMachine|6 × 200|1,200|
|CrashMachine|5 × 200|1,000|
|合计||**6,714**|

计数使用每次执行规则之后的模型检查，扣除初始检查，不把最大步数当实测。Hypothesis 允许提前结束某段轨迹，版本、种子和测试源码也会影响采样。上述统计只取最后一次安装包全量运行，没有累加调试轮次。另有 `@given` 的排列穷举对照，最多生成 160 例，不计入转换步数。

**真实 SIGKILL 共 165 次**。其中 143 次来自状态机，14 次来自逐切点必测，8 次来自不经父进程恢复的双进程竞争。状态机本身命中 transaction 10、reserved 9、arming 14、activated 12、billed 13、partial 12、temporary 6、linked 7、receipt 9、publishing 10、object 10、closing 10、committed 7、rejected 14 次。超时、429、外部显存跳变和签名漂移用独立测试替身注入。

在上述 pytest 统计之外，额外让八个前台控制器实例并发消费同一账本的 96 个输入。decide 和 audit 合计闭合 192 项，实测同时执行峰值为四，假账本记录 96 个不同收费键，每键一次。该检查使用同进程的八个控制线程，和独立进程重启测试分开计量。
