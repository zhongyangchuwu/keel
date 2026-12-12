# keel · 龙骨

Keel 0.2.0 管理**一台 Linux 服务器**上的 CPU 和多张物理 GPU。前台命令在同一本 SQLite 账本上领取任务、保留预算、回收进程组并核对收据。退出后无需常驻服务。

协议为 `keel/v2`。已经删除多机路由、SSH 后端和旧格式支持。请新建账本。旧任务须在原环境查清状态，新建队列会生成新的调用键，不能当作续跑。

## 安装和试运行

需要 Python 3.11 以上版本和支持 WAL、flock、硬链接与 fsync 的本地文件系统。生产安装只声明 cryptography 一项直接依赖。在仓库根目录执行以下命令。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
keel --version
python -B examples/spotter_adapter_blueprint/dry_run.py
```

[离线示例](examples/spotter_adapter_blueprint/README.md) 在临时目录完成真实签批、子进程派发、分阶段回放与审计。任务、设备和账单使用合成数据。预期两个作业分别完成 4/4 和 16/16。

## 从待审到执行

下例用仓库里的合成作业体验单机流程。请留在同一个 shell，先审查配置、输入、插件和清单摘要。

```bash
umask 077
work=$(mktemp -d)
export KEEL_HOME="$work/ledger"
export KEEL_SIGNING_KEY="$work/reviewer"
demo=examples/spotter_adapter_blueprint
keel keygen
keel init "$demo/topology.json"
keel submit "$demo/paired.json"
keel watch paired
```

`keygen` 创建独占私钥和对应的 `.pub` 文件。重复执行不会覆盖密钥。真实使用请在稳定的私有目录保存密钥，私钥须归当前签批人所有、单个硬链接、无组和其他用户权限，通常为 0600。显式 `--key FILE` 优先于 `KEEL_SIGNING_KEY`。初始化按显式 `--public-file FILE` 或 `--public HEX`、`KEEL_PUBLIC_KEY_FILE`、私钥路径附加 `.pub` 的顺序发现公钥。初始化后公钥固化在账本中。

将 `SHA` 设为核准的 64 位摘要。签批人可以只批准某个阶段。Agent 运行与观测时无需私钥。若使用不同系统账户，应为账本和运行环境配置适当的访问权限，不能依靠环境变量隐藏同一账户可读的密钥。

```bash
keel approve paired --sha "$SHA"
keel run paired
keel watch paired --json
keel audit paired
```

同一服务器的所有进程应使用同一个 `KEEL_HOME`，也可显式给出 `--home DIR`。未指定时使用当前目录下的 `.keel`。切换目录或虚拟环境可能改变账本位置或已签批的 PATH。

## 运行中控制

|命令|行为|
|---|---|
|`keel approve ID --stage NAME --sha SHA`|仅授权指定阶段。省略阶段则签批整个作业|
|`keel run ID [--stage NAME] [--wait --poll 1]`|先恢复失锁许可，再前台执行。默认等完在途和已确认未受理的退避。加 `--wait` 可等容量、额度或并发变化|
|`keel control ID --stage NAME --workers N`|调整并发，零表示停止给这个阶段补位|
|`keel control ID --input N --output N --seconds N`|调整累计护栏，可只改一项。已领许可保留，首次领取后的暂停和退出时间也计入墙钟|
|`keel control ID --seconds N --sha SHA`|签批人扩额。仅配置了私钥路径不会自动扩额|
|`keel drain ID`|停止新领取，等在途自然结束|
|`keel cancel ID`|停止新领取，撤掉尚未激活的许可，并通知控制进程终止在途任务组。返回值 requested 为请求数|
|`keel resume ID`|清除暂停标记。需要时再运行 `keel run ID`。保留消耗、冷却和隔离|
|`keel top`、`keel watch ID`|读取已记录快照和告警，不刷新采样、不恢复任务|
|`keel audit ID [--anchor HEAD]`|核对签批、父链、收据、事件与签名对账。可要求先前可信的事件摘要仍在链上|

`--json` 可置于子命令前或后，标准输出只有一个 JSON 对象。成功包含 `protocol, command, ok, data`。命令错误返回非零和 `error.type, error.message`。写锁冲突还提供 `code="SQLITE_BUSY", retryable=true`。重试账本命令前先检查 `watch` 和 `recover`，不要自行重发业务调用。审计发现损坏时返回非零、`ok=false`，细节在 `data.issues`。命令成功与作业完成分开判断，请检查 `data.jobs[].state` 和各阶段计数。

## 采集和分配显卡

```bash
keel probe examples/machine.json
keel probe examples/machine.json --json
```

`probe` 使用[配置中的只读查询](examples/machine.json)列出全部物理卡，无需初始化队列。把示例中的占位 UUID 换成实机完整 UUID，逐卡设置 `kind` 和安全余量 `floor`，再用于 `keel init`。只运行 CPU 时用 `{"slots":4}` 即可。不要用离线演示的虚构余量调度实际工作。

- `probe.command` 设为可信的 nvidia-smi 可执行文件。可指定绝对路径、`proc_root`、查询列顺序和有无单位。参数必须是指定的两种查询与无表头 CSV。没有 shell 拼接。
- `data.devices[]` 包含 `index, uuid, total, used, free, pids`。显存以 MiB 计。每个计算进程含 `pid, name, mib, start`，启动身份由本次开机 ID 和进程启动时钟刻度构成。同一 PID 可出现于多张卡。驱动保留空间使 used 与 free 之和可能小于 total。
- 没有可用工具、驱动或设备时，清单返回 `available=false` 和原因。缺卡、读数畸形、身份不可见、采样超期都会阻止相关设备任务启动。准入和激活分别采样，`max_age` 为秒。
- 机器级 `slots` 限制活动尝试总数。`roles` 为各角色声明单卡峰值 `mib`，还可指定 `count, kind, devices, share`。一个任务所需设备一次配齐并且互异。不同任务仅在双方同意且有足够余量时共享。未结算尝试继续占槽并保留峰值。
- 只读取外部进程的显存和身份，不对其发送信号。采样无法阻止其他用户在下一瞬间分配显存。

## 插件与签批范围

[配置示例](examples/spotter_adapter_blueprint/split.json)和输入使用 UTF-8 JSON。相对文件名按所在 JSON 文件定位。每阶段必须有 `plugin, contract, timeout, workers`，可有 `cost, needs, params, roles`。插件必须是经审查的单文件 Python，只有一个 `run(request)` 入口。请求包含 `protocol, kind, job, stage, key, token, item, params, parents, contract, cost, roles, devices`。每个父项提供 `sha, contract, data`。

```python
def run(request):
    return {
        "status": "ok", "key": request["key"], "contract": request["contract"],
        "data": request["item"], "usage": {"input": 0, "output": 0},
    }
```

审批摘要绑定主机配置、内核、源码、输入、参数和运行环境摘要。默认不继承控制端环境。必要变量名在机器配置 `environment` 数组声明，值和 PATH 在启动前重新核对。禁止传入签字、解释器加载和设备控制等保留变量。请固定解释器、可执行文件和第三方依赖，秘密值不要放进配置、输出或证据。不得让插件内部静默重试收费操作。请把逻辑键传给支持幂等的服务。

插件在独立会话和临时目录执行，标准输出和错误输出丢弃，返回值走专用文件描述符。机器配置 `reply_bytes` 可限制接收长度，默认 8 MiB。超时、Ctrl+C、取消或控制器消失时，监督进程对自己创建且核验归属的组发 SIGTERM，等待 `grace` 秒后向仍存活的组发 SIGKILL，再收割后代。默认宽限 0.5 秒。监督机制要求工作进程留在受管组中。

## 解除 uncertain

```bash
keel recover ID
keel watch ID
keel watch ID --json
```

仅预留的失锁许可可安全归还。已经激活的许可若缺少可验证的响应，保留资源和费用。用 `data.jobs[0].open[]` 中的 `key` 查询该次逻辑操作，记录本次 `token`。确认工作已停止并独立核实账单后，写一份证据文件。下面的占位值须替换成真实记录。

```json
{
  "token": "<本次尝试的 token>",
  "proof": "<可查验的外部凭据>",
  "response": {
    "status": "ok", "key": "<逻辑键>", "contract": "decision/v3",
    "data": {"action": "example"}, "usage": {"input": 23, "output": 7}
  }
}
```

|处置|证据中的 response|结果|
|---|---|---|
|`succeeded`|如上，契约、内容、计费须已核实。已有超额收据时须与原件完全一致|写入补录对象，状态 done|
|`requeue`|`{"status":429,"key":"<逻辑键>","admitted":false,"proof":"<明确未受理的证明>"}`|须仍有已批准的退避档。状态 ready，冷却后使用相同 key 和新 token|
|`aborted`|`{"status":"aborted","key":"<逻辑键>","usage":{"input":1,"output":0}}`|按最终账单入账并终止，状态 aborted，依赖该结果的后续阶段不能执行|

以下命令以补录成功为例。同一 token 只接受一次处置。签字前要核对隔离记录，重新发放许可前还会核对上一次未受理凭据、逻辑键和尝试号。记录损坏时先运行 `audit`，不要修改数据库状态。单纯查不到记录不能证明可以重试。

```bash
keel resolve ID evidence.json --as succeeded --json
keel audit ID --anchor "$HEAD" --json
```

```json
{"protocol":"keel/v2","command":"resolve","ok":true,"data":{"job":"ID","token":"…","action":"succeeded","state":"done","sha":"…","seal":"…","head":"…"}}
```

`sha` 标识结果对象，`seal` 标识签名记录，`HEAD` 取自返回的 `data.head`，请另存至可信位置。原收据保留。对账只改账本，后续执行由 `run` 负责。

**信任边界**　插件和签批人须可信。进程组与环境变量不能约束主动逃离会话的代码。事件只追加，签名和摘要可揭示受损记录，但拥有整机权限的人可以回滚整份账本和本地公钥。账外锚点、可靠存储与外部查单依然必要。

[六条不变量](docs/invariants_and_architecture.md) · [旧版红队审计](docs/redteam_audit_v01.md) · [发布验证](docs/verification.md) · [历史基线](docs/postmortem_archaeology.md)
