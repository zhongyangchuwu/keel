# Keel 0.4.1 · 单机多卡实验队列

Keel 在一台 Linux 服务器上统一运行训练、耦合评测和分条批处理。所有作业共用一个 SQLite WAL 账本、一套准入规则和 Linux subreaper 监督器。支持 CPU、整组独占 GPU、声明峰值后的叠跑，以及需签批和对账的付费阶段。

|模式|入口|一次许可的范围|
|---|---|---|
|`continuous`|[四卡训练](examples/research_workloads/ddp.json)|一个长任务。可由外部启动器管理工作进程，或由 Keel 每卡启动一个 rank|
|`coupled`|[异构双卡](examples/research_workloads/pair.json)|多个角色一起拿卡，按依赖和健康检查启动，结束时逆序清理|
|`batch`|[Checkpoint 扫描](examples/research_workloads/sweep.json)、[签批批处理](examples/research_workloads/api.json)|每个输入条目的每个阶段独立领取、记录和结算|

## 安装和离线体验

需要 Python ≥ 3.11、Linux pidfd、可读的 procfs 子进程列表，以及支持 WAL、flock、硬链接与 fsync 的本地文件系统。直接依赖为 cryptography 和 psutil。先用仓库中的离线示例验证环境。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
keel --version
keel-notify --version
python -I -B examples/research_workloads/demo.py
```

演练使用虚拟卡、四个真实 CPU rank、回环套接字和本地模拟账单。脚本会发出排空请求、核对保存步数、续训、跑评测和扫描、热调并发，再对丢失响应的单条账单执行签名解封。临时账本自动清理。详见[四套蓝图](examples/research_workloads/README.md)。

### 部署固定版本

生产环境给每个版本单独安装 wheel。调度、提交和审计使用同一版本、同一环境。修改 editable 安装中的源码会改变内核摘要，旧作业可能因校验失败而停止派发。部署时先核对[发布校验值](docs/verification.md)。以下命令只安装和检查版本。

```bash
release="$PWD/.keel/prod/0.4.1"
python3 -m venv "$release"
"$release/bin/python" -m pip install dist/keel-0.4.1-py3-none-any.whl
"$release/bin/python" -m pip check
"$release/bin/keel" --version --json
"$release/bin/keel-notify" --version --json
```

## 建队、提交和观测

```bash
umask 077
work=$(mktemp -d)
export KEEL_HOME="$work/ledger"
demo=examples/research_workloads
keel init "$demo/machine.json"
keel submit "$demo/fit.json"
keel submit "$demo/sweep.json"
keel ps
keel scheduler --until-idle --poll 0.2
keel logs fit --role rank0 --tail 5
keel watch sweep --json
keel audit sweep
```

`standard` 提交即批准，以上流程不需要密钥。`sweep` 的 `afterok` 等待 `fit` 全部成功。`afterany` 在父作业成功、失败、封存或因前置失败跳过后放行。隔离和暂停都不会解锁后继。父作业须先提交。依赖可写一个 ID 或 ID 数组。

同一卡池的所有进程使用同一个 `KEEL_HOME`，也可指定 `--home DIR`。默认目录是当前目录下的 `.keel`。命令协议为 `keel/v3`，新数据库版本为 4。版本 3 的账本仍可通过 `ps`、`watch` 和 `logs` 查看，JSON 快照显示 `read_only: true`。用匹配的旧版本核账。升级须新建队列和通知目录，新的队列 UUID 会改变调用键。机器拓扑、主机 PATH 和选中的环境值须在提交、领取、执行与审计期间保持一致。

|命令|作用|
|---|---|
|`keel scheduler --poll 1`|前台服务整个队列，可从另一终端继续提交。加 `--until-idle` 等完本控制器在途工作及冷却，当前无可发许可时退出|
|`keel tick`|进行一轮调度，最多发出机器槽数个许可，等待本轮完成。长任务会占用本次命令|
|`keel run ID [--stage NAME] [--wait]`|只处理指定作业，仍须通过依赖、预留和资源检查。`--wait` 可等待容量与护栏变化|
|`keel top`、`keel ps --json`|读取已提交的资源快照和作业状态，包括排队原因、当前阶段、经过时间与卡绑定|
|`keel top --live`、`keel ps --live --json`|使用内置只读探针即时叠加全部物理卡，包括池外卡。离线自定义探针不支持此选项|
|`keel watch ID --json`|读取状态、`open` 尝试、费用、`latest.execution` 中的退出码、信号、日志尾部和失败角色|
|`keel logs ID --role R --tail 50 -f`|查看历史日志并跟随当前在途输出。省略角色则合并展示。`--json -f` 逐行输出 JSON|
|`keel drain ID`、`keel resume ID`|停止补位或清除排空。连续任务收到存盘信号，耦合和分条任务允许在途完成。保留起点、用量和隔离|
|`keel cancel ID`|请求停止并排空。standard 未启动行直接封存，正在退出的本地任务等待信号宽限后结算为 aborted。已完成行与待核账行保留。strict 激活后无可靠收据仍隔离|
|`keel requeue ID`|为已停止的 standard 作业重开墙钟窗口，保留完成行、状态目录和历史。已被后继消费或仍有未决账单时拒绝|
|`keel recover ID`|检查失锁的未结尝试。可重演落盘收据。仅靠 PID 和时间不能释放占位|
|`keel audit ID [--anchor HEAD]`|核验清单、签名、父产物、事件链和对账封印。可要求先前保存的可信链头仍在链上|

`run`、`scheduler` 和 `tick` 的 Ctrl+C 请求停止该控制器的在途许可。整作业停止和封存使用 `keel cancel ID`。

每个命令支持 `--json`。单次结果包含 `protocol, command, ok, data`，命令错误返回非零和 `error.type, error.message`。审计异常返回非零、`ok=false` 与 `data.issues`。SQLite 写锁超时还返回 `error.code="SQLITE_BUSY"` 和 `retryable=true`。检查 `data.jobs[].state` 和各阶段计数来判断作业结果。先查账再重试账本命令，勿自行重复收费调用。

## 在原会话接收实验结果

`keel watch ID --json` 和 `keel ps --json` 的每个作业都返回 `queue_id`、`generation`、`event_seq`、`terminal` 和 `uncertain_count`。以 `terminal` 判断是否结案。批处理中部分行失败时仍可能有可运行的行。即使整体仍为 running，`uncertain_count` 也能提前标出待核账行。

同一个 wheel 提供独立的 [keel-notify](docs/notifications.md)。它读取已提交快照，在独立目录持久化订阅、额度与回执。普通 `keel` 命令不启动通知服务。以下是**真实唤醒**示例，启用后可能消耗原会话的模型额度。仅在准备好接收消息时使用。离线演练见上文。

```bash
# 两个终端从仓库根目录使用相同环境和配置
export KEEL_NOTIFY_CONFIG="$PWD/examples/notify.json"
export KEEL_HOME="$PWD/.keel/demo-notify/ledger"

# 终端一，在独立示例队列首次使用时初始化
keel init examples/research_workloads/machine.json
keel-notify serve

# 终端二，在原 Codex 会话中执行
keel-notify submit examples/research_workloads/fit.json --wake --json
keel run fit
keel-notify ps --json
# 原会话只读核验后，将 EVENT_ID 设为通知中的 event_id
keel-notify ack "$EVENT_ID" --json
```

为现有作业使用 `keel-notify attach ID --wake`。默认示例每条依赖链最多唤醒一次，重排和重新登记保留额度。服务离线时登记仍会保存，并显示警告。入队回执和实际处理回执分别记录。遇到 `delivery_unknown` 时先检查原会话和本地记录，服务不会自动重复投递。通知不赋予签批或重试权限。

## 声明任务与环境

使用严格 UTF-8 JSON，作业和机器配置相对各自文件定位。`command` 是 argv 数组，Keel 不拼接 shell 命令。`cwd` 相对作业文件，`sources` 和脚本参数相对 `cwd`。推荐在固定、只读的代码目录中使用 `python -m 包.入口` 并列出 `sources`。直接指定的 `.py`、`.sh` 在原路径执行，保留 `__file__` 和相邻导入。提交和启动前均核对脚本、可执行文件与声明来源的 SHA。未列出的间接依赖以及最后一次核验后到程序实际读文件之间的变更仍须由部署方防止。

```json
{
  "id": "train", "mode": "continuous", "seconds": 7200,
  "priority": 100, "strict_priority": true,
  "gpus": 4, "exclusive": true, "mib": 57344, "launch": "per_device",
  "command": ["python", "-m", "experiment.train"],
  "stop_signal": "SIGUSR1", "grace_seconds": 90,
  "max_restarts": 1, "transient_exit_codes": [75]
}
```

- `launch` 默认 `single`，适合单进程或已有启动器。`per_device` 直接提供 `RANK`、`LOCAL_RANK`、`WORLD_SIZE` 和 `LOCAL_WORLD_SIZE`。同组共享一个动态 `MASTER_ADDR`、`MASTER_PORT` 和相同的有序 UUID 掩码 `CUDA_VISIBLE_DEVICES`。内置探针同时提供 `KEEL_GPU_INDICES` 和 argv 替换值 `{gpu_indices}`。应用根据本地 rank 选择掩码内的设备。
- `KEEL_ATTEMPT_DIR` 每次每角色独立。`KEEL_CHECKPOINT_DIR` 在同一条目间复用，后续尝试通过 `KEEL_RESUME_DIR` 取得该目录。程序负责原子发布、识别并载入完整 Checkpoint。未声明的业务非零、疑似 OOM 和墙钟到期停止自动重排。
- 耦合角色用 `depends_on` 声明服务依赖。被依赖者必须有 `ready`，支持 `tcp`、`http` 的 2xx 和 `file`。每个角色用 `KEEL_ADDR`、`KEEL_PORT` 或 `KEEL_READY_FILE`，客户端可用 `KEEL_SERVER_PORT` 或 `{role.server.port}`。服务自主选端口时，可用 `{role.server.ready_file}` 传递就绪文件路径。角色单独设置 `profile` 和资源。
- 原生批处理指定 `inputs`、`workers` 和 `command`。输入是带唯一 `id` 的对象数组。支持 `{item.step}`、`{dep.fit}` 等单次参数替换。结构化内容可从 `KEEL_REQUEST_FILE` 读取。`requires` 声明派发前检查是否存在的路径，`pre_dispatch` 指定有限次重试等待秒数。
- 机器 `profiles` 为每个角色或阶段复用环境及资源。`path` 是由绝对目录组成的 PATH，`env` 是静态字符串，`inherit` 列出从控制器读取的变量。机器级 `environment` 适用于所有工作，不应在此放专属密钥。默认只传入受审 PATH 和必要的内核变量，拒绝覆盖设备掩码、rank、加载器和签字变量等保留名。
- 只有命名模板可以通过 `env` 或 `inherit` 声明 `HOME`、`PYTHONPATH` 和 `PYTHONHASHSEED`。前两者须为绝对路径，模块搜索路径不能含空段。种子为十进制无符号 32 位整数或 `random`。实际值进入审批摘要。`-I` 隔离解释器仍按 Python 规则忽略 Python 环境变量。含凭据的 HOME 应按角色分开。

```json
{
  "train_env": {
    "path": "/opt/train/bin:/usr/bin",
    "env": {"NCCL_DEBUG": "WARN", "PYTHONHASHSEED": "19", "PYTHONPATH": "/opt/train/project"},
    "inherit": ["DATA_ROOT"],
    "resources": {"gpus": 4, "exclusive": true, "mib": 57344}
  }
}
```

把上段对象放入机器配置的 `profiles`，在任务内写 `"profile":"train_env"`。示例目录和资源值须按本机调整。每个角色的 `stdout.log` 和 `stderr.log` 各保留当前文件与一份 `.1`，每份默认 8 MiB，机器 `log_bytes` 可改。日志和检查点需要按实验生命周期归档。不要把密钥写进配置、日志或证据。

## 真实卡池与排队规则

```bash
keel probe examples/machine.json --json
```

用[内置探针配置](examples/machine.json)取得实际 UUID，填写 `devices`、逐卡 `kind` 和安全水位 `floor` 后再初始化生产账本。`pool` 可限制参与分配的 UUID 子集。CPU 主机只需 `{"slots":4}`。离线样例的虚构探针和水位仅供演练。

1. `priority` 越大越优先，同级按提交顺序。每次许可占一个机器槽，所需 GPU 一次配齐。大任务暂时放不下时，CPU 和安全的小任务可以先走。
2. 每被其他作业授予许可越过一次，增加一次等待计数。达到机器 `backfill` 阈值后进入优先队列，保护可以在本机在途工作退出后凑齐的一组卡。外部长期占用、未解封的占位和不可满足的规格不保证进度。
3. `strict_priority:true` 是可选的作业级屏障。经授权、满足前置条件且静态布局可行的候选在等待期间保护其候选卡集。低优先级作业即使已等待多轮或通过 `keel run ID` 定向启动也须避让。同级、其他卡和 CPU 可继续竞争。屏障不抢占已有许可。外部占用长期不释放时，重叠的低优先级工作可能长期等待。
4. 放置器对整组打分。依次减少与更高优先级任务重叠的卡数、已有显存压力（驱动报告的已用量加未兑现的预留）、缺失利用率的卡数与利用率总和，再最大化最紧张的卡的剩余空间，最后以物理序号确定顺序。`keel top --live` 展示 `utilization.gpu`。不支持此字段的驱动可从查询中移除该列，未知值显示为 `?`。
5. 原生命令默认独占，避开已有计算进程的卡。叠跑须双方显式设置 `exclusive:false` 并声明每卡峰值 `mib`。`avoid_busy:true` 排除有外部或归属不明计算进程的卡。每张卡可新分配的 MiB 为 `free - floor - Σ max(0, 已声明峰值 - 已核实占用)`。只有内置探针能按受管进程树抵扣。未激活、隔离、测量变化或无法证明身份时按完整峰值保留。例子中空闲 35 GiB、安全水位 4 GiB、声明 52 GiB、确认 45 GiB，可再分配 24 GiB。
6. 领取和激活分别采样。内置探针只调用配置中的 `nvidia-smi` 查询，按 UUID 关联显存和计算进程，并以开机 ID 与进程启动刻度识别 PID。调度先按卡池 UUID 筛选，单卡缺失或读数不可靠时，该卡暂停分配，其余卡仍可参与。激活还会核对物理序号和水位。外部进程只读，采样不能阻止随后抢占显存。

## 付费批处理和签名解封

在另一份临时账本中运行离线例子。真实使用时请为签批人单独保护密钥。

```bash
work=$(mktemp -d)
export KEEL_HOME="$work/ledger"
export KEEL_SIGNING_KEY="$work/reviewer"
demo=examples/research_workloads
keel keygen
keel init "$demo/machine.json"
keel submit "$demo/api.json"
keel watch api
```

`keygen` 独占创建私钥及 `.pub` 文件。私钥须为本人所有、仅一个硬链接，通常为 0600。`--key FILE` 优先于 `KEEL_SIGNING_KEY`。初始化依次查找显式 `--public-file FILE` 或 `--public HEX`、`KEEL_PUBLIC_KEY_FILE`、私钥路径加 `.pub`。公钥写入账本后，运行和观测无需私钥。机器上有同账户读权的代码仍可读私钥。

`strict` 作业需要 Ed25519 签批。带 `cost` 的阶段强制使用此档。核对代码、输入、主机配置和清单后，将 `SHA` 设为提交返回的 64 位摘要。可以只签某个 `--stage`。

```bash
keel approve api --sha "$SHA"
keel control api --stage decide --workers 2
keel control api --stage decide --workers 4 --seconds 90 --sha "$SHA"
keel scheduler --until-idle
keel watch api --json
```

`control` 可热改 `--input`、`--output`、`--seconds`，或 `--stage NAME --workers N`。超过已批上限须带经复核的 `--sha` 和签字密钥。降低上限仅限制新授许可，连续作业还会响应墙钟截止。签批插件在专用目录运行，`run(request)` 返回值走限长独立描述符，`reply_bytes` 默认 8 MiB。每次独立收费对应一个条目和逻辑 `key`，须禁用插件内部盲重试。参见[多阶段插件契约](examples/spotter_adapter_blueprint/README.md)。

示例故意让一条请求在本地开票后丢失响应。`uncertain` 保留费用、槽和已分配设备。取 `data.jobs[0].open[]` 的 `token`、`key`，独立核对账单后提供证据。离线示例的原始响应在 `<run>/decide/invoice.json`，可参考[演练脚本](examples/research_workloads/demo.py)。

```json
{
  "token": "<本次尝试的 token>",
  "proof": "<可核验的账单凭据>",
  "response": {
    "status": "ok", "key": "<逻辑键>", "contract": "answer/v1",
    "data": {"decision": "lost"}, "usage": {"input": 7, "output": 3}
  }
}
```

|`keel resolve api evidence.json --as …`|`response` 与处置条件|
|---|---|
|`succeeded`|补录核准的成功结果并结清。已有超额账单须完全一致|
|`requeue`|`{"status":429,"key":"…","admitted":false,"proof":"…"}`。须明确未受理且仍有签批的退避档，冷却后换 token 重用 key|
|`aborted`|`{"status":"aborted","key":"…","usage":{"input":1,"output":0}}`。按最终账单封存|

```bash
keel resolve api evidence.json --as succeeded --json
keel audit api --anchor "$HEAD" --json
```

`data.sha` 是结果摘要，`data.seal` 是签名记录摘要。将 `data.head` 另存为可信的 `HEAD` 供复查。查无记录不足以证明未受理。不要直接修改 SQLite。监督器还会通过子进程树核验和 pidfd 回收自行 `setsid()` 的后代。可信应用应尽量留在受管进程组中。主机管理员仍可整体回滚本地状态。

[六条不变量与架构](docs/invariants_and_architecture.md) · [发布验收和已知边界](docs/verification.md) · [旧版审计](docs/redteam_audit_v01.md) · [历史基线](docs/postmortem_archaeology.md)
