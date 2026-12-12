# Keel 0.2.0 单机验收

2026-12-12 UTC。冷启动目标为 `f98d0513341a4a9990a8412bcb41b9945b6e2227`，独立的红灯提交为 `87dccf3782fc68134c9a8b7f7db7dc2555f4312e`。可以用 `git diff f98d051 87dccf3 -- src pyproject.toml tools` 验证当时这些路径无改动。完整旧版行号、失败用例和相反证据见[红队审计](redteam_audit_v01.md)。

## 结果与范围

|项目|基线 v0.1.0|单机 v0.2.0|
|---|---:|---:|
|受控安装包模块|11|15|
|物理行 / 有效 SLOC|1,540 / 1,354|2,301 / 1,999|
|占固定 3,436 SLOC 的比例|39.41%|58.18%|
|相对该基线的减少量|60.59%|41.82%|
|最大行宽|117|108|
|no cover / no branch 指示|0 / 0|0 / 0|
|各自发布套件|235 通过|354 通过，零跳过|
|语句覆盖|1,047 / 1,047|1,623 / 1,623|
|分支出口覆盖|312 / 312|514 / 514|

[全新 wheel 验收日志](evidence/v02_wheel.log)记录耗时 242.66 秒，pytest 开启 `-W error`。覆盖率 JSON 的排除行数、缺失行数和未覆盖分支数均为零。五个 Hypothesis 状态机本次执行 2,200 + 1,200 + 1,200 + 1,200 + 1,000 = 6,800 步。最后一个状态机有 691 次独立测试进程在自检会话身份后向自身发送 SIGKILL，覆盖全部 14 个切点。另有 14 + 8 个确定性崩溃恢复案例。随机轨迹和计数只说明此次运行。

[原套件](evidence/v01_baseline.log)实测 235 通过。[独立冷启动红灯](evidence/v01_red.log)有 30 失败、6 通过，包含缺能力、错误分类与可维护性断言。按单机需求，发布版删除多机路由、SSH、旧 NVML 示例和旧格式支持。原版测试的节点、协议、解封意图和资源断言已迁移，旧 SSH 和 NVML 路径对应的用例已替换。235 是旧代码的原样运行结果。

安装包增加 645 SLOC。新增执行器、进程监督、物理库存和事件校验均计入。原始 [sloc.py](../tools/sloc.py) 与基线逐字节一致。通过禁止可选锁和懒抓取的 Git 读取固定修订的 13 个对象。原脚本的 **1,718 SLOC 门槛未达标，退出码 1**，见[原始计量](evidence/v02_sloc.log)。测试中的体量断言已改为校验模块全集、逐文件计数、汇总值、原门槛和 passed 布尔值的真实性。没有沿用旧版要求 passed 必须为真的断言。此调整独立于 AST 零硬编码策略。

[静态门禁](../tests/test_zero_hardcoding.py)在体量测试之前的全部字节与原提交相同，SHA-256 为 `883e4b53f0c513e23e3e11bc8f1aac805ba986dc30a06217a79c9c2d2e012bb8`。全包遍历、47 个应判违规的片段和合法动态值均经测试。核心包没有分号拼行、同一行多个语句或嵌套推导式。唯一宽泛的 Exception 在 CLI 错误封装处。三处 BaseException 均释放许可锁并重新抛出。没有项目覆盖率排除项。

|模块|物理行|有效 SLOC|最大字符数及位置|
|---|---:|---:|---|
|`__init__.py`|4|2|63 @ 1|
|`__main__.py`|3|2|24 @ 3|
|`cli.py`|253|230|104 @ 40、112、216|
|`codec.py`|105|81|104 @ 21|
|`engine.py`|334|302|106 @ 57|
|`execution.py`|97|83|94 @ 90|
|`history.py`|78|72|108 @ 12|
|`ledger.py`|371|333|108 @ 203|
|`resources.py`|131|111|97 @ 27、66|
|`runner.py`|21|15|93 @ 11|
|`smi.py`|190|156|108 @ 169|
|`spec.py`|224|188|106 @ 203|
|`storage.py`|211|181|107 @ 104|
|`supervisor.py`|146|119|96 @ 1|
|`views.py`|133|124|102 @ 115|
|合计|2,301|1,999|108|

## 交付物与复查

[安装记录](evidence/v02_install.log)包含两次独立打包、全新环境仅安装运行依赖及随后安装测试依赖的结果。固定 `SOURCE_DATE_EPOCH=1797083747`，用 Python 3.14.7、setuptools 84.2.1、wheel 0.48.0 构建。产物 `dist/keel-0.2.0-py3-none-any.whl` 的 SHA-256 为 `7678853408cd50f05aaf3578fb106fa22ff4aaec3b4eae6b0f86a54f38432277`。两次独立构建与从 Git 暂存树导出后再构建的第三份产物相同，归档文件和安装后的 15 份 Python 源文件均已逐字节核对。成品沿用仓库 dist 忽略规则。

在有可信 GPU 驱动、nvidia-smi 和可读本机进程信息的 Linux 机器上，可在仓库内重验。构建环境应预装上述构建依赖。下面的命令假设使用新建的验收目录。

```bash
mkdir -p .keel/tmp
export TMPDIR="$PWD/.keel/tmp"
export SOURCE_DATE_EPOCH=1797083747
python -B -m pip wheel --no-deps --no-build-isolation -w dist .
sha256sum dist/keel-0.2.0-py3-none-any.whl
python -B -m venv .keel/accept
.keel/accept/bin/python -B -m pip install 'dist/keel-0.2.0-py3-none-any.whl[test]'
.keel/accept/bin/python -B -m pip check
.keel/accept/bin/python -B tools/verify.py
python -B tools/sloc.py --baseline /data/code/Spotter
```

[硬件验收入口](../tools/verify.py)在同一进程的 pytest 前后严格检查计算进程表和已导入模块，指定仓库内临时目录，禁用第三方 pytest 插件自动加载。没有驱动时改用 `python -B -m pytest -q -s`，两项真实采集测试会显式跳过，不能作为硬件验收。覆盖率只计算当前解释器，子进程路径另以真实文件描述符、独立子进程、工作目录和锁验证。获批执行的是合成任务。没有初始化计算框架、调用付费服务、启动业务仿真或修改主机 SSH 设置。

## 边界验证

真实只读采集得到 8 张物理卡，计算进程共 11 行，按 PID 和启动指纹去重后为 11。pytest PID 740361 在测试前后均未出现在计算进程表中，检测为 0 → 0 MiB，增量 0 MiB。以下是测试当时的瞬时样本，显存单位均为 MiB。省略外部进程名和身份，避免把宿主运行细节写入仓库。

|物理索引|总量|已用|空闲|计算进程数|
|---|---:|---:|---:|---:|
|0|81920|45446|35708|1|
|1|81920|45124|36031|1|
|2|81920|45173|35981|1|
|3|81920|45135|36019|1|
|4|81920|63509|17645|1|
|5|81920|57729|23425|1|
|6|81920|81103|51|3|
|7|81920|75498|5657|2|

[命令行实录](evidence/v02_cli.log)来自同一个 wheel 的已安装入口。测试脚本在临时目录签批一个先写账单再退出的纯 CPU 插件，使用环境变量发现签字密钥，签字扩大墙钟额度。再次执行 run 仍然只有一笔模拟账单。成功补录后实耗为 4 和 2，预留均为零，锚点审计通过。实录中的临时根目录用 `$WORK` 表示，submit、watch、run 和 audit 的长 JSON 摘录了所核对的值，resolve 保留完整 JSON。该独立演示不计入上述 354 项。

- [读卡测试](../tests/test_nvidia_probe.py)独立对比 index 和 UUID，并核对每行进程的身份和用量。把每张卡的 floor 设为该卡总量后，通过真实签批、采样和放置路径留存结果，确认零业务激活。配置外的任意变更选项在执行前拒绝。另有单位进位、未知名称、空表、同卡多进程、重复行、消失和 PID 复用测试。
- 补强过程中另行构造[设备映射红灯](evidence/v02_admission_red.log)。开发中的自定义采样器曾允许 UUID 与登记键不符，或两张卡复用一个物理索引。修复后的 [test_inventory_must_represent_distinct_physical_devices](../tests/test_resources.py) 要求整帧拒绝。这两项不计入旧版的 30 个红灯。
- 追加[账务损坏红灯](evidence/v02_accounting_red.log)复查了候选版。原本只检查任务行中当前引用的账单，超额账单引用一旦丢失，就可能签下冲突的重排。另一次测试把完成、隔离、已经封存或重试耗尽的状态改成 ready，或损坏持久化的 429 凭据，候选版仍能再次调用。现在隔离事件绑定当时的整行摘要，重试时复核历史及同一逻辑键、尝试号的未受理证据。合法的重试即使在激活前中断，也能安全恢复。相关测试为 `test_a_lost_overrun_reference_cannot_be_signed_as_non_admission` 和 `test_a_ready_flag_alone_cannot_authorize_a_repeat_call`。
- [进程树测试](../tests/test_process_tree.py)记录控制器、监督进程、工作进程、中间进程和持独占锁的末端进程。除自然排空之外，末端收到 TERM 后仍然存活，必须升级 KILL。独立检查锁可重新获取，测试记录的进程均消失，每个场景只写一笔独立模拟账单。超时、SIGTERM、Ctrl+C、CLI cancel、控制器 SIGKILL、工作进程 SIGKILL 均经过保留额度、禁止重发、签名补录成功、锚点深审计。提前返回时后代也被回收。排空时没有发信号，第二个条目未激活。
- 一次[中间验收](evidence/v02_startup_red.log)在 early 场景的就绪检查处失败，8 秒内未记录中间进程。当次工作进程最终超时，已退出的监督进程由测试父进程收养，在 pytest 退出后确认消失。未查明启动延迟的确切来源。随后将测试改为先建树，明确观察全组身份和文件锁后才允许提前退出。保留 2 秒任务超时、0.25 秒宽限和控制器退出后 3 秒的残留检查。新增只注册到工作进程时杀死控制器的场景，夹具退出时按已登记的 PID 收割，不再依赖整棵树已就绪。
- [真实写者竞争及核账测试](../tests/test_reconciliation.py)覆盖收据持久化后的 SQLITE_BUSY、两个进程同时对账、三种明确处置、旧版本库及热 WAL 的无写入拒绝。另测冷却期回拨、不可覆盖的对账检查点、修改历史后签批拒绝和不匹配锚点。控制器被杀后的隔离解封走本地 CLI，发布版不含远端执行。
- [授权与启动](../tests/test_execution.py)覆盖核验完毕后替换插件、输入、声明变量和内存中的请求。已经激活的调用只使用冻结字节，下一次领取遇到漂移拒绝。专门验证错误 PGID、不受信的子进程回收处理器、已退出的组长、宽限期和响应长度边界。

## 失效模型的限制

未检验实际付费 API 的幂等性、真实 429、设备内存分配、节点掉电、驱动挂死或存储设备不兑现 fsync。样本不能锁住未来的空闲量。进程强杀覆盖工作进程与控制器，不能替代对恶意改组、监督进程本身被强杀或不可中断内核等待的系统隔离。对账依赖签批人核实外部证据。抵御管理员整库回滚需要保存在本机账本之外的可信锚点。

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
|H16|决策和回放绑在本机目录|C.sign_stage、C.issue|单独审批各阶段。菱形依赖按条目、内容和版本在本机交接，不会补发决策|
|H17|reader 版本和旧回执漂移|C.tamper、C.issue、D.finish|同时把生产者和消费者改成 v2 也无法通过原 v3 签批，响应版本不符时隔离|
|H18|pickle 及工厂参数失配|C.tamper、C.issue|插件签名漂移在执行前失败。阶段间只传可验证 JSON，真实业务依赖仍须独立烟测|
|H19|领域语义校验多加条件|C.issue、C.check|多句、中英文、换行和长文本由输入到父对象完整保留。核心不额外解释标点|
|H20|无关提交误拦，审批标记可伪造|C.forged_approval、C.unrelated_changes_and_readonly_restart、C.sign_stage|无关文件不影响运行。错误密钥、摘要、阶段、伪造数据库标记或代码漂移均不能启动|
|H21|组合参数和 Path 序列化|C.issue、C.tamper|组合旗标和 Unicode 参数作为数据原样传送。另测引号、换行、原生输出和独立回复通道|
|H22|来源回执被最后一个包覆盖|C.tamper、C.unrelated_changes_and_readonly_restart|分别校验四份阶段、一份探针摘要及 manifest。对包外解释器和依赖明确保留信任前提|
|H23|混合时点状态与脆弱文本|C.unrelated_changes_and_readonly_restart、K.read_snapshot|对比观察前后整棵状态目录，另测未合并 WAL、命令错误、帮助、长列表和损坏审计|
|H24|分离队列与旧尝试回执|R.contend、S.reopen、K.concurrent_reopen、D.restart|同账本内全局串行准入，忙锁跳过，未结算尝试占位，旧 token 无权提交。不同账本不协调|
