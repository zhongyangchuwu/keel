# Keel 单机验收

## v0.4.1 · 控制器隔离与可靠结算

2026-12-13 UTC。基线 `5f46e4ced3324c85fcea6f28019d4d076046d579`。七项问题均在 v0.4.0 安装包复现。以下回归使用真实 Linux 子进程、临时账本、模拟显存和假通知客户端。

|问题|v0.4.1 验收结果|
|---|---|
|P1 · Ctrl+C 越权取消|零领取控制器中断后，另一控制器的运行行和两条 ready 行原样保留。两个真实 CLI 各持一条许可时，SIGINT 只取消本地许可。同作业其余行可继续派发|
|P1 · coupled 假成功|四种末轮轮询或清理交错，包括异常退出 41、正常码提前自行退出和持有子进程的服务退出，全部结算为失败。`afterok` 不开放，`afterany` 正常放行。恢复时拒绝自相矛盾的成功收据|
|P2 · GPU 探针隔离|池外 GPU 抖动时，对该卡的 PID 查询次数为零。池内卡失稳、读数损坏或身份无法验证时排除此卡。只申请健康卡可激活，要求完整不健康卡组的任务继续等待|
|P2 · 取消和 429|standard 任务的明确未受理响应在有无退避额度两种情况下均封存为 `aborted`，用量为零，保留回包。恢复排空开关不能重开条目|
|P2 · 唤醒额度归还|两个事件共享一次额度。第一条确认未启动并返还额度，第二条在同一轮扫描后排队，收到一次假投递。已启动但结果未知的投递保留额度|
|P2 · 旧账本写入|版本 3 的 `ps`、`top` 和 `watch` 返回只读快照。v0.3.1 和 v0.4.0 真实安装包分别生成带热 WAL 的账本，五种写操作被拒，数据库、WAL 和 SHM 逐字节一致。直接结算旧许可时，版本门禁先于收据及对象发布|
|P2 · 负载评分|空闲 35 GiB、已用 45 GiB 且无计算 PID 的卡，与空闲 78 GiB、已用 2 GiB 的卡相比，同利用率下 30 GiB 请求选择后者。250 组角色图与穷举最优解一致|

[旧版红灯、开发复测和旧账本实录](evidence/v041_rechecks.log) · [最终 wheel 全量回归](evidence/v041_wheel.log) · [构建及安装](evidence/v041_install.log) · [静态计量](evidence/v041_sloc.log)

|指标|v0.4.0|v0.4.1|
|---|---:|---:|
|核心模块 / SLOC|22 / 3,554|22 / 3,669|
|通知模块 / SLOC|8 / 575|8 / 589|
|安装包 SLOC / 最大行宽|4,129 / 108|4,258 / 108|
|安装版测试|568|601 通过，0 失败，0 跳过|
|语句|3,336 / 3,336|3,434 / 3,434，100%|
|分支出口|1,100 / 1,100|1,158 / 1,158，100%|
|Hypothesis 状态机 / 实际步数|7 / 8,600|7 / 8,600|
|覆盖率排除行 / 部分覆盖分支|0 / 0|0 / 0|

[验收入口](../tools/verify.py)按安装路径计量，用时 526.84 秒。[AST 门禁](../tests/test_zero_hardcoding.py)、Ruff 和可读性门禁通过，覆盖率豁免为零。[历史 SLOC 计数器](../tools/sloc.py)仍以 1,718 行为目标，当前超过阈值，退出码 1。

验收覆盖物理卡 0–7 和 11 条真实计算进程记录。全量测试进程前后 GPU 显存均为 0 MiB。真实卡探针的作业激活数为零。向本轮创建的进程验证 Ctrl+C、故障退出和受管进程回收。通知使用临时 UUID 和假二进制，外部推理 API 调用为零。

`SOURCE_DATE_EPOCH=1797133200`，Python 3.14.7、setuptools 84.2.1、wheel 0.48.0。`dist/keel-0.4.1-py3-none-any.whl` 的 SHA-256 为 `5366937f302024a75f9de4448401b5f4845fb838a91726598127e0aa329b59cc`。独立目录构建两次的 wheel 相同。全新测试环境和运行环境 `.keel/prod/0.4.1` 均通过 `pip check` 与两个入口的版本检查。

升级新建数据库版本 4 的队列和通知目录，旧账本沿用原安装核账。当前验收限于 Keel。停机信号送出前后的瞬时正常退出以 Linux 可观测的进程状态为边界。全机诊断仍校验完整进程快照，调度的单卡隔离只适用于卡池探针。业务级完训、真实 GPU 混跑、实验配套服务以及真实会话唤醒未在本轮演练。

## v0.4.0 · 单机显存准入、整组放置与进程回收

2026-12-12 UTC。基线 `4f35e4e614e25a9a58b05258becac1eaca201ce9`。本轮只验证 Keel。真实 GPU 上只执行只读查询。需要分配设备的作业使用模拟读数和本轮启动的 CPU 子进程。通知使用隔离的假客户端和随机测试 UUID。

[安装版完整回归](evidence/v04_wheel.log) · [构建和独立安装](evidence/v04_install.log) · [分配与看板](evidence/v04_cli.log) · [通知与确认](evidence/v04_notify.log) · [静态计量](evidence/v04_sloc.log) · [旧版红灯、开发期修正和竞争复测](evidence/v04_rechecks.log)

|指标|v0.3.1|v0.4.0|
|---|---:|---:|
|内核模块 / SLOC|20 / 3,199|22 / 3,554，增加 355|
|独立通知模块 / SLOC|8 / 575|8 / 575|
|安装包 SLOC / 最大行宽|3,774 / 108|4,129 / 108|
|安装版测试|511|568 通过，0 失败，0 跳过|
|语句|3,048 / 3,048|3,336 / 3,336，100%|
|分支出口|974 / 974|1,100 / 1,100，100%|
|覆盖率排除行 / 部分覆盖分支|0 / 0|0 / 0|
|Hypothesis 状态机 / 实际规则步数|7 / 8,600|7 / 8,600|

[验收入口](../tools/verify.py)按安装路径计量，禁用外部 pytest 插件和覆盖率配置。本次用时 525.14 秒。内核 2,905 条语句、1,006 个分支出口，通知包 431 条语句、94 个分支出口。没有 `pragma: no cover` 或 `no branch`。保留原套件，同步版本、原路径执行、显存样本和取消语义断言。篡改启动脚本的检查独立成用例。无改动的 [AST 门禁](../tests/test_zero_hardcoding.py)、[可读性检查](../tests/test_redteam.py)、Ruff 和格式检查均通过。[计数器](../tools/sloc.py)仍按整个 `src/` 统计。相对 3,436 行历史基准增加 20.17%，**历史压缩阈值 1,718 行未达到，计数器退出码为 1**。

### 从复现到复验

- [显存归属](../tests/test_owned_memory.py)在旧版 wheel 上复现了 24 GiB 请求被拒。现用真实监督器、真实子进程 PID 和模拟显存计数检验 `35 − 4 − (52 − 45) = 24 GiB`。允许 24 GiB，增加 1 MiB 即拒绝。领取后外部显存再增 1 MiB，激活前复采收回许可。开关 `avoid_busy` 两种情况均通过。另用 300 个随机场景对照独立的峰值模型。PID 复用、许可未激活、未知身份、计数波动和损坏的归属文件均不会带来额外可用量。
- [整组打分](../tests/test_balancing.py)在空闲 35、70、78、53 GiB 时将 30 GiB 作业从旧版的第一张改选到第三张。250 个异构角色图与穷举最优解一致。多卡屏障覆盖 78/78/78/10 和 50/50/50/50 两个反例。额外用两个调度进程与三个定向控制器争抢一个临时队列。CPU 及无重叠双卡作业先完成。模拟压力解除后，四卡组先获许可，再启动三个重叠作业。六个作业共六次激活，审计无异常。
- [队列状态机](../tests/test_queue_stateful.py)执行 800 步，实际授予 283 次，八轮均通过有限步进展和排空检查。崩溃状态机执行 1,000 步，在 14 个切点对新建测试进程执行 691 次 SIGKILL。独立测试还覆盖 SQLite 锁竞争、签名对账、并发控制器、日志跟随和轮转。
- [嵌套会话](../tests/test_subsessions.py)在取消、主程序提前退出、超时与控制器被杀时，验证两层独立 `setsid` 后代均收到存盘信号，未退出的持锁叶进程经强制回收后释放锁，三个进程均消失，同轮独立对照进程未受影响。插件路径也在返回前收割后代。[存盘](../tests/test_native.py)经 `SIGUSR1` 后从第 37 步恢复。`cancel` 进入终态 `aborted`，`drain` 保留暂停与续跑语义。服务端退出码 41 时客户端及持锁后代零残留。
- [本地启动](../tests/test_local_policy.py)验证直接脚本的 `__file__`、相邻导入、`python -m` 和命名环境模板。签批后环境漂移及激活后脚本篡改均被拦截。用户不能覆盖设备掩码。standard 取消保留成功行，strict 激活后缺失有效收据依然进入 `uncertain`。
- [通知故障](../tests/test_notify_faults.py)再次证明两个观察器只启动一个假客户端，投递中途被杀只记 `delivery_unknown`，重启无重发，主账本 SHA-256 前后都是 `99fbec37f8f2c99441c4724c0a137177edfb818ce7fa5540078c5fc3afab2fa6`。额外安装版演练由六个客户端并发重复登记十二次，只收到一份恢复警告，原测试会话 `ack` 后变为 `handled`。未运行真实 Codex 客户端，未接触 daemon，推理 API 请求数为零。
- [只读硬件](../tests/test_nvidia_probe.py)使用 `nvidia-smi` 采集物理索引 0–7、利用率、显存和 21 条计算进程记录，核实 21 个进程指纹。带签名的实卡探针记录八张卡，激活次数为零。全套回归 PID 1268531 在前后计算进程表均不存在，显存 0 → 0 MiB。没有导入 GPU 计算框架，没有向外部进程发送信号。

### 固定版本与局限

Python 3.14.7、setuptools 84.2.1、wheel 0.48.0，`SOURCE_DATE_EPOCH=1797102000`。两次从独立干净目录生成的 `dist/keel-0.4.0-py3-none-any.whl` 逐字节相同，SHA-256 为 `74bd6e48ad6f1e51a2439ec7dc0ee19f792a0586dd3469a889ff14a6ac42ab04`。复验沿用下节的离线构建命令，把版本替换为 `0.4.0`，使用本节时间戳，在依赖目录中加入 `psutil`（本次为 7.2.2）。全新测试环境和只含运行依赖的 `.keel/prod/0.4.0` 分开安装，`pip check` 与两个入口版本检查均通过。已核对 30 个模块的安装字节、wheel 来源和内核摘要。没有在生产目录启动队列或通知服务。升级应新建队列，在旧版环境结清原有账单。

硬件采样没有原子快照，不能阻止其他软件在复采后分配显存。峰值承诺仍须可靠，严格屏障可使低优先级工作长期等待。直接脚本保留原路径，最后一次校验到实际读文件之间仍须使用不可变部署。跨会话回收依赖 Linux pidfd、可见的 procfs 子进程树和监督器存活。真实训练、仿真、外部计费与真实会话唤醒均未演练。

## v0.3.1 · 只读作业快照和独立通知

2026-12-12 UTC，基线 `6a18e8cdef875ee1f168e1924e1a0a6f00787c23`。从同一 Git 暂存树独立构建两次，使用全新 venv 安装其中一份，在导出的源码目录运行原有测试和新增回归。以下为[完整验收输出](evidence/v031_wheel.log)、[构建与安装](evidence/v031_install.log)、[隔离 CLI 实录](evidence/v031_cli.log)、[静态计量](evidence/v031_sloc.log)和[开发期故障与复测](evidence/v031_rechecks.log)。

|指标|v0.3.0|v0.3.1|
|---|---:|---:|
|内核模块 / SLOC|20 / 3,189|20 / 3,199，增加 10|
|独立通知模块 / SLOC|无|8 / 575|
|安装包 SLOC / 最大行宽|3,189 / 108|3,774 / 108|
|测试|466|511 通过，0 失败，0 跳过|
|语句|2,614 / 2,614|3,048 / 3,048，100%|
|分支出口|880 / 880|974 / 974，100%|
|状态机 / 实际规则步数|6 / 7,600|7 / 8,600|
|覆盖率排除行 / 部分覆盖分支|0 / 0|0 / 0|

[验收入口](../tools/verify.py)关闭外部 pytest 插件，移除会话、供方和队列环境变量，使用 `config_file=False`、`source=["keel","keel_notify"]` 和 `branch=True` 计量安装包。运行 483.96 秒。内核 2,617 条语句和 880 个分支出口，通知包 431 条语句和 94 个分支出口。子进程场景另用独立进程、文件锁、进程身份、收费记录和假 CLI 的调用日志校验。两个包都没有覆盖率豁免指令。原有 466 项仅同步两处版本断言。[AST 门禁](../tests/test_zero_hardcoding.py)及 [SLOC 计数器](../tools/sloc.py)与基线逐字节一致。新增检查拒绝内核中出现会话标识和投递模块引用。Ruff 检查及格式检查通过。

历史 `tools/sloc.py` 统计整个 `src/`，包括通知包。相对 3,436 行历史基准，总量增加 9.84%。**历史 1,718 行压缩阈值仍未达标，计数器返回 1。** 通知包高于初步估算，主要额外实现了独立进程组监督、重启恢复和多根依赖的共享额度。内核无新表、迁移或写入路径。

### 关键边界

- [只读视图](../tests/test_terminal_views.py)在有未合并 WAL 的情况下对照 `watch` 和 `ps`，检查整个目录的文件字节、大小和修改时间。一个批任务显示失败但仍有行可运行时 `terminal=false`。仍有在途条目时，已隔离的条目单独计数。未启动的子作业能从父作业失败推导终态。
- [真实故障](../tests/test_notify_faults.py)中两个观察器只有一个启动测试 CLI。在后者持有子进程时向已核验的测试观察器发送 SIGKILL，监督器收到 EOF，回收自建会话。重启得到 `delivery_unknown`，没有第二次启动，也没有残留后代。主账本 `queue.db` 前后 SHA-256 均为 `411dc5893d91d73abc4b126cbca6ebe4cf095aaca817a4ea9e3dc344e8abeb6c`。另验真超时、假 CLI 自杀、异常返回、错误目标、过大输出、只读目录、不可执行文件和预检通过但解释器缺失。后者尝试启动三次，未占用额度。
- [登记与回执](../tests/test_notify.py)覆盖离线警告、strict 保持 pending、原会话确认、跨会话拒绝、重复确认、不同根的汇合和重排额度。批中隔离数 1 → 2 → 3 仅一次提前唤醒。签名结清后因同一工作流额度已用完，仅记录终态。回调消息不包含业务输出或私钥变量。
- [独立状态机](../tests/test_notify_stateful.py)执行 1,000 步。对照按工作流分别维护的额度模型，核验重复观察、领取、禁用、重新登记、确认和崩溃恢复。进程边界另由 [两个安装后入口](../tests/test_notify_console.py)演练。额外 CLI 实验中六个客户端并发重复登记十二次，只有一个入队回执，恢复警告由原测试会话确认后转为 handled。
- 本次仅使用隔离的假二进制、临时 UUID 和临时数据目录。没有接入真实 Codex daemon、发送真实消息或调用推理 API。只读 `nvidia-smi` 采集 8 张卡和 17 条计算进程记录，硬件队列激活 0 次，测试进程 PID 1161794 的显存为 0 → 0 MiB。
- 开发中已复现并修复两个问题。未投递的旧领取可能先占用新代次额度，现在重启先复核旧领取。提交后通知库写入失败时曾只报告 SQLite 错误，现在说明主作业已存在并提示使用 attach。另一次仅运行原 466 项时，`CrashMachine` 的 `linked` 切点一次超出原 20 秒，重放未复现，根因未确定。未放宽时限。该切点单独连续 30 次通过，最慢 0.442 秒。14 个确定性切点和 1,000 步崩溃状态机再次通过。

### 构建和复验

Python 3.14.7、setuptools 84.2.1、wheel 0.48.0，`SOURCE_DATE_EPOCH=1797098400`。归档 `dist/keel-0.3.1-py3-none-any.whl` 的 SHA-256 为 `ec25dfb8dea77ac6634f0c2a5ffc677378b83bd16de29d670d50b509e8cf7331`。本地 `dist/SHA256SUMS` 记载校验值，沿用已有 dist 忽略规则。28 个模块在源码、wheel 和安装目录之间逐字节一致。仅装运行依赖及追加测试依赖后分别执行 `pip check`，均通过。可在已有构建依赖和离线 wheel 目录的环境中复验，`WHEELHOUSE` 指向依赖目录。

```bash
mkdir -p .keel/tmp
export TMPDIR="$PWD/.keel/tmp" SOURCE_DATE_EPOCH=1797098400
work=$(mktemp -d)
mkdir "$work/code"
git archive HEAD | tar -x -C "$work/code"
python -B -m pip wheel --no-index --no-deps --no-build-isolation -w "$work" "$work/code"
wheel="$work/keel-0.3.1-py3-none-any.whl"
sha256sum "$wheel"
python -B -m venv "$work/venv"
py="$work/venv/bin/python"
"$py" -I -B -m pip install --no-index --find-links="$WHEELHOUSE" "$wheel"
"$py" -I -B -m pip check
"$work/venv/bin/keel" --version --json
"$work/venv/bin/keel-notify" --version --json
"$py" -I -B -m pip install --no-index --find-links="$WHEELHOUSE" "$wheel[test]"
"$py" -I -B -m pip check
PATH="$work/venv/bin:$PATH" "$py" -I -B -u "$work/code/tools/verify.py"
```

实机验收入口需要 `nvidia-smi`。无硬件时请按[通知手册](notifications.md)运行离线回归。真实投递和会话恢复仍需在有授权的目标环境核实。服务只订阅当前快照，可能错过在两次扫描之间已经解封的短暂隔离。投递结果未知时优先避免重复。独立通知库与主账本不共享事务，提交窗口异常后应检查订阅。一个账户无法通过线程 UUID 实现密钥隔离。

## v0.3.0 · 单机调度验收

2026-12-12 UTC。基线为 `f9956eac275659a7363a81cd75ae5319e8f0aba0`。比较基线[原始 wheel 日志](evidence/v02_wheel.log)与[本次全新安装日志](evidence/v03_wheel.log)。历史故障 H01–H24 的回归映射保留在末尾。

### 结果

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

### 发布与复现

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

### 负载与队列

- [公开蓝图](../tests/test_blueprints.py)按原样运行 [demo.py](../examples/research_workloads/demo.py)。四个标准库 CPU rank 绑定相同的回环会合端口 49215、独立 PGID 及同一组四个虚拟 UUID。排空时均以 SIGUSR1 存盘退出，同步保存第 1 步并从该步恢复。扫描作业最初被 `waiting_dep: fit` 阻塞，成功后读取三个存档，三个评分进程的时间段真实重叠。收费演练通过各模拟请求记录的单调时钟区间算出实际并发峰值 4。
- [真实进程边界](../tests/test_native.py)分别触发 cancel、drain、墙钟到期，工作进程在信号处理器内延迟 0.25 秒再写状态。实测从请求到文件可读分别为 0.325s、0.298s、0.336s，后续均续到第 37 步，进程和监督器无残留。控制器遭 SIGKILL 后监督器先存盘回收，恢复按有限策略只重排一次。一个 rank 非零时其他三个被收割。非白名单、疑似 OOM、重启次数耗尽都停止重排。
- 耦合蓝图通过回环 54199 完成握手。覆盖 TCP、HTTP 2xx 与文件就绪，也验证服务自行选端口后从就绪文件传递真实地址。服务端退出 41 后，客户端及拒绝 TERM 的后代被回收，临时锁可以重新获取。另一组[多层进程树实验](../tests/test_process_tree.py)覆盖超时、取消、Ctrl+C、控制器或工作进程被杀、正常排空、提前退出和部分启动。
- [队列实验](../tests/test_queue.py)在两个安全补位后保护四卡组，重启后仍阻挡重叠的高优先级作业，CPU 任务可过。父失败沿两级 afterok 传播，afterany 才能运行。两个独立 CLI 调度进程同时管理同一账本，前两份双卡许可互斥且会合端口不同，第三份显示 `waiting_gpus: need 2 exclusive, avail 0`，三者各激活一次。
- [日志实验](../tests/test_observation.py)使用另一个 CLI 进程在任务结束前读到两路日志，确认最后一行出现一次。每流灌入 4 MiB，设置每段 512 字节，各只保留两段。另测低磁盘可用性、文件轮转、角色筛选、链接拒绝和实时读取前后账本无变化。
- [命令行实录](evidence/v03_cli.log)来自安装后的 `keel`。独立演练 standard 的免签、四卡排空和重开窗口，以及 strict 的签批、并发变化、签名扩额、本地模拟丢单及补录。6 张模拟账单中 1 条隔离，重复 tick 后仍为 6 张。签字补录后结清 input 42 和 output 18，占位归零，锚点审计 0 项异常。实录中提交输出仅摘录 job、state 和 sha，resolve 保留完整 JSON。此独立演练不计入测试总数。

### 状态机和失效注入

[QueueScheduler](../tests/test_queue_stateful.py)以独立模型跟踪任务、父子顺序、在途集合与显存承诺。8 段随机轨迹共 800 步，混合两线程竞争领取、并发提交、外部显存突占、失败、排空与恢复。每段结束后撤销外部压力，检查所有可满足任务均可收敛。再持续引入更高优先级小任务，检查两次 GPU 补位后的预留、CPU 通行和四卡优先获取。8 次均通过。这些检查覆盖有限轨迹。永久外部占用、隔离和不可行规格不承诺排队上界。

其余[五个状态机](../tests/test_stateful.py)分别执行 2,200、1,200、1,200、1,200、1,000 步。CrashMachine 的 691 次受控自杀覆盖全部 14 个切点。另有 14 + 8 个确定性崩溃恢复用例。每次故障注入先验证子进程会话归属，再写入所到切点并向自身发信号。审批、超额、SQLite 写冲突、截断、429、时钟回拨与对账竞争继续运行基线回归。

### 开发中发现的反例

这些失败来自开发中的 v0.3 候选版本。

1. [准入反例](evidence/v03_admission_red.log)发现可变的策略字段、受损的 afterok 对象和定向领取绕过预留。提交首事件现在固定摘要和策略。父产物在领取、激活及深审计复核，手动入口也遵守预留。
2. [长期运行反例](evidence/v03_queue_red.log)发现手动小任务没有推进等待计数、已消费的间接跳过链能重开、激活前漂移会终止整个队列、长任务在途时其他失锁占位得不到恢复。四项均有独立回归。
3. [真实双调度器竞态](evidence/v03_sensor_red.log)中完全相同的两帧倒序返回。较早一帧未能写回就撤销了 B 的许可，使 C 抢先运行。现在只允许内容完全相同的、无告警且有效的新帧支持原许可。更新读数出现 PID、水位不足、未来时间或采样失败均拒绝。修复后的[八轮竞争实测](evidence/v03_sensor_recheck.log)每轮 7 项均通过。
4. [首次 wheel 验收](evidence/v03_fixture_red.log)的临时进程在发布对象窗口超过 20 秒，后续清理等待也超时。管道和未等待的子进程在垃圾回收时触发了第二个用例的资源告警。随后确认该 PID 已不存在，原 wheel 单独复跑 30 次均通过。未能确定宿主延迟的具体原因。保留 20 秒原超时，夹具在核验归属和强制退出后等待收割，使用上下文管理器关闭管道。新增真实超时回归，核对原错误、两条管道关闭及进程消失。未屏蔽告警。

### 宿主机只读验收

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

### 缺陷和可执行回归的逐项对应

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
