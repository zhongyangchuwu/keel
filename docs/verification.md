# Keel 0.3.0 单机验收

2026-12-12 UTC。基线为 `f9956eac275659a7363a81cd75ae5319e8f0aba0`。比较基线[原始 wheel 日志](evidence/v02_wheel.log)与[本次全新安装日志](evidence/v03_wheel.log)。历史故障 H01–H24 的回归映射保留在末尾。

## 结果

|指标|v0.2.0|v0.3.0|
|---|---:|---:|
|安装包模块|15|20|
|物理行 / 有效 SLOC|2,301 / 1,999|3,647 / 3,189|
|占固定 3,436 SLOC 基线|58.18%|92.81%|
|最大行宽|108|108|
|no cover / no branch 指示|0 / 0|0 / 0|
|测试|354 通过|466 通过，0 失败，0 跳过|
|语句|1,623 / 1,623|2,614 / 2,614，100%|
|分支出口|514 / 514|880 / 880，100%|
|Hypothesis 状态机 / 实际规则数|5 / 6,800|6 / 7,600|

本次运行用时 459.90 秒。启用严格标记和 `-W error`，禁用 pytest 第三方插件自动加载。[验收入口](../tools/verify.py)用 `config_file=False, source=["keel"], branch=True`。报告覆盖安装目录的全部 20 个模块。排除行、缺失行、缺失分支和部分覆盖分支均为零。计数来自测量进程，子进程路径另用私有文件描述符、受管会话、文件锁、日志和独立账单验证。

[原始计量及静态检查](evidence/v03_sloc.log)逐文件列出物理行、有效 SLOC 和最大行宽。内核增加 1,190 SLOC，距 3,436 行参考实现少 247 行。历史 `tools/sloc.py` 的 **1,718 SLOC 压缩门槛未达标，原始退出码 1**。沿用 v0.2.0 对计数范围、阈值和布尔值真实性的测试。`tools/sloc.py`、`tools/verify.py` 和[硬编码门禁](../tests/test_zero_hardcoding.py)与基线逐字节一致。47 段违规输入、合法动态值与全包 AST 检查通过。Ruff 格式和静态检查通过。安装包未加覆盖率排除项。

## 发布与复现

[安装记录](evidence/v03_install.log)来自两个独立 Git 暂存树导出目录。固定 `SOURCE_DATE_EPOCH=1797089600`，Python 3.14.7、setuptools 84.2.1、wheel 0.48.0 构建得到相同文件。`dist/keel-0.3.0-py3-none-any.whl` 的 SHA-256 为 `bd48ac88f0bc5512641487319191776a80c36cb01cff11331ee1471800c86de9`。成品遵循已有 dist 忽略规则，校验值同时写入本地 `dist/SHA256SUMS`。运行依赖和测试依赖分两次在全新 venv 离线安装，两次 `pip check` 均通过。安装包、wheel 与源码的 Python 文件集合及内容一致。

在已安装上述构建依赖的环境下复查。实际构建使用本机只读依赖缓存和 `--no-index`。验收脚本放在源码导出目录执行，以便发现对可编辑安装的依赖。

```bash
mkdir -p .keel/tmp
export TMPDIR="$PWD/.keel/tmp"
export SOURCE_DATE_EPOCH=1797089600
work=$(mktemp -d)
mkdir "$work/code"
git archive HEAD | tar -x -C "$work/code"
python -B -m pip wheel --no-deps --no-build-isolation -w "$work" "$work/code"
wheel="$work/keel-0.3.0-py3-none-any.whl"
sha256sum "$wheel"
python -B -m venv "$work/venv"
py="$work/venv/bin/python"
"$py" -I -B -m pip install "$wheel"
"$py" -I -B -m pip check
"$work/venv/bin/keel" --version --json
"$py" -I -B -m pip install "$wheel[test]"
"$py" -I -B -m pip check
"$py" -I -B -u "$work/code/tools/verify.py"
python -B tools/sloc.py --baseline /data/code/Spotter
```

`tools/verify.py` 的硬件验收要求可用的 nvidia-smi。无 GPU 时使用 `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -B -m pytest -q -s`，缺少硬件时相关测试显式跳过。此路径只代表离线验证。

## 负载与队列

- [公开蓝图](../tests/test_blueprints.py)按原样运行 [demo.py](../examples/research_workloads/demo.py)。四个标准库 CPU rank 绑定相同的回环会合端口 49215、独立 PGID 及同一组四个虚拟 UUID。排空时均以 SIGUSR1 存盘退出，同步保存第 1 步并从该步恢复。扫描作业最初被 `waiting_dep: fit` 阻塞，成功后读取三个存档，三个评分进程的时间段真实重叠。收费演练通过各模拟请求记录的单调时钟区间算出实际并发峰值 4。
- [真实进程边界](../tests/test_native.py)分别触发 cancel、drain、墙钟到期，工作进程在信号处理器内延迟 0.25 秒再写状态。实测从请求到文件可读分别为 0.325s、0.298s、0.336s，后续均续到第 37 步，进程和监督器无残留。控制器遭 SIGKILL 后监督器先存盘回收，恢复按有限策略只重排一次。一个 rank 非零时其他三个被收割。非白名单、疑似 OOM、重启次数耗尽都停止重排。
- 耦合蓝图通过回环 54199 完成握手。覆盖 TCP、HTTP 2xx 与文件就绪，也验证服务自行选端口后从就绪文件传递真实地址。服务端退出 41 后，客户端及拒绝 TERM 的后代被回收，临时锁可以重新获取。另一组[多层进程树实验](../tests/test_process_tree.py)覆盖超时、取消、Ctrl+C、控制器或工作进程被杀、正常排空、提前退出和部分启动。
- [队列实验](../tests/test_queue.py)在两个安全补位后保护四卡组，重启后仍阻挡重叠的高优先级作业，CPU 任务可过。父失败沿两级 afterok 传播，afterany 才能运行。两个独立 CLI 调度进程同时管理同一账本，前两份双卡许可互斥且会合端口不同，第三份显示 `waiting_gpus: need 2 exclusive, avail 0`，三者各激活一次。
- [日志实验](../tests/test_observation.py)使用另一个 CLI 进程在任务结束前读到两路日志，确认最后一行出现一次。每流灌入 4 MiB，设置每段 512 字节，各只保留两段。另测低磁盘可用性、文件轮转、角色筛选、链接拒绝和实时读取前后账本无变化。
- [命令行实录](evidence/v03_cli.log)来自安装后的 `keel`。独立演练 standard 的免签、四卡排空和重开窗口，以及 strict 的签批、并发变化、签名扩额、本地模拟丢单及补录。6 张模拟账单中 1 条隔离，重复 tick 后仍为 6 张。签字补录后结清 input 42 和 output 18，占位归零，锚点审计 0 项异常。实录中提交输出仅摘录 job、state 和 sha，resolve 保留完整 JSON。此独立演练不计入测试总数。

## 状态机和失效注入

[QueueScheduler](../tests/test_queue_stateful.py)以独立模型跟踪任务、父子顺序、在途集合与显存承诺。8 段随机轨迹共 800 步，混合两线程竞争领取、并发提交、外部显存突占、失败、排空与恢复。每段结束后撤销外部压力，检查所有可满足任务均可收敛。再持续引入更高优先级小任务，检查两次 GPU 补位后的预留、CPU 通行和四卡优先获取。8 次均通过。这些检查覆盖有限轨迹。永久外部占用、隔离和不可行规格不承诺排队上界。

其余[五个状态机](../tests/test_stateful.py)分别执行 2,200、1,200、1,200、1,200、1,000 步。CrashMachine 的 691 次受控自杀覆盖全部 14 个切点。另有 14 + 8 个确定性崩溃恢复用例。每次故障注入先验证子进程会话归属，再写入所到切点并向自身发信号。审批、超额、SQLite 写冲突、截断、429、时钟回拨与对账竞争继续运行基线回归。

## 开发中发现的反例

这些失败来自开发中的 v0.3 候选版本。

1. [准入反例](evidence/v03_admission_red.log)发现可变的策略字段、受损的 afterok 对象和定向领取绕过预留。提交首事件现在固定摘要和策略。父产物在领取、激活及深审计复核，手动入口也遵守预留。
2. [长期运行反例](evidence/v03_queue_red.log)发现手动小任务没有推进等待计数、已消费的间接跳过链能重开、激活前漂移会终止整个队列、长任务在途时其他失锁占位得不到恢复。四项均有独立回归。
3. [真实双调度器竞态](evidence/v03_sensor_red.log)中完全相同的两帧倒序返回。较早一帧未能写回就撤销了 B 的许可，使 C 抢先运行。现在只允许内容完全相同的、无告警且有效的新帧支持原许可。更新读数出现 PID、水位不足、未来时间或采样失败均拒绝。修复后的[八轮竞争实测](evidence/v03_sensor_recheck.log)每轮 7 项均通过。
4. [首次 wheel 验收](evidence/v03_fixture_red.log)的临时进程在发布对象窗口超过 20 秒，后续清理等待也超时。管道和未等待的子进程在垃圾回收时触发了第二个用例的资源告警。随后确认该 PID 已不存在，原 wheel 单独复跑 30 次均通过。未能确定宿主延迟的具体原因。保留 20 秒原超时，夹具在核验归属和强制退出后等待收割，使用上下文管理器关闭管道。新增真实超时回归，核对原错误、两条管道关闭及进程消失。未屏蔽告警。

## 宿主机只读验收

同一 pytest 进程 PID 917996 在测试前后均未出现在计算进程表，自身 0 → 0 MiB。没有导入 GPU 计算框架。通过[内置探针](../tests/test_nvidia_probe.py)独立核对 8 个 UUID、11 条计算进程记录、11 个进程身份。真实队列验证设置每卡 floor 等于总量，实际业务激活 0 次。`top --live` 查询真实硬件且源账本无改动。以下为该次快照，驱动可能另有保留空间。

|GPU|总 MiB|已用 MiB|空闲 MiB|进程数|
|---:|---:|---:|---:|---:|
|0|81920|45446|35708|1|
|1|81920|45124|36031|1|
|2|81920|45173|35981|1|
|3|81920|45135|36019|1|
|4|81920|63509|17645|1|
|5|81920|57729|23425|1|
|6|81920|81103|51|3|
|7|81920|75498|5657|2|

没有启动真实 DDP、仿真、付费推理或旧调度器。Spotter 只读。未检验实际通信库、物理 OOM、供应方 429、计费幂等性、主机掉电或驱动挂死。进程主动改组、监督进程自身被杀和不可中断内核等待需要额外系统隔离。真实部署前的差异见[接管清单](spotter_handoff.md)。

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
