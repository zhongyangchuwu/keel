# keel · 龙骨

Keel v0.1 为一台控制机和少量本地或 SSH 执行节点提供可签批、可排空、可对账的实验执行。它使用单机 SQLite WAL、文件锁、Ed25519 签名和不可覆盖的内容对象。前台命令退出后不需要维护后台服务。

## 安装和离线验证

在 Linux、Python 3.11 及以上环境执行。生产运行只依赖 cryptography。测试额外安装 pytest 和 Hypothesis。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
keel --version
python -m pytest -q -s
python tools/sloc.py
python examples/spotter_adapter_blueprint/dry_run.py
```

示例在临时目录生成专用测试密钥和队列。两个节点都由本地 CPU 子进程模拟，设备名和数值全是虚构数据。不会连接 SSH、加载模型或读取显卡。见 [适配说明](examples/spotter_adapter_blueprint/README.md)。

## 第一次从命令行运行

下面只执行示例的本地合成双卡流程。预先设置 `KEEL_HOME` 或使用 `--home DIR`。真实工作区应由签批人单独保管密钥，Agent 只能获得公钥和已签批许可。

```bash
work=$(mktemp -d)
export KEEL_HOME="$work/ledger"
example=examples/spotter_adapter_blueprint
public=$(keel keygen "$work/reviewer" --json | python -c 'import json,sys; print(json.load(sys.stdin)["data"]["public"])')
keel init "$example/topology.json" --public "$public"
keel submit "$example/paired.json"
keel watch paired
```

审查提交清单与输入后，将 `SHA` 设为核准的 64 位摘要。在真实工作区不要自动批准程序刚刚给出的未知内容。

```bash
keel approve paired --key "$work/reviewer" --sha "$SHA"
keel run paired
keel audit paired --json
keel top
```

`approve` 默认签批该作业的全部阶段，使用 `--stage NAME` 可分批授权。任务命令 `run ID [--stage NAME]` 只消费获批且其同条目依赖已经满足的阶段。启动时自动扫描遗留许可，执行到没有可立即派发的任务为止。确定未受理的请求按配置退避等待。因预算、设备或尚未授权而停下时，解除条件后再次运行即可。两个终端可以并发运行同一队列。需要持续等待容量时可用 `keel run ID --wait --poll 1`。它在前台工作，每次补位都重读控制。drain 后本次运行随在途项闭合而退出，resume 只改标志，之后重新运行即可。

## 操作面

所有子命令均支持 `--json`。可用 `keel --help` 和 `keel control --help --json` 发现可用参数。成功返回 `{protocol,command,ok,data}`，命令错误返回 `{protocol,command,ok,error}` 和非零退出码。协议名为 `keel/v1`。审计发现损坏时保留 data.issues 并非零退出。命令成功表示已执行操作，判断实验完成请检查 `data.jobs[].state` 与各阶段分母。

|命令|含义|
|---|---|
|`control ID --input N --output N --seconds N`|按需提供部分字段，热调整累计上限，不超过签批值|
|`control ID --stage NAME --workers N`|调整阶段并发，零为暂停该阶段|
|`control ID --seconds N --key PRIVATE --sha SHA`|签批人在线扩额。input、output 和带 stage 的 workers 也可同时调整|
|`drain ID`、`resume ID`|持久暂停新领取或恢复许可，不中断在途项，不重置计费或墙钟|
|`watch ID`、`top`|单次一致快照，查看进度、使用量、预留、最近采样及告警|
|`audit ID`|核对签批来源、对象哈希与父链，JSON 附事件和对象索引|
|`recover ID`|对账失去锁的许可，不启动任何阶段|
|`resolve ID evidence.json --key PRIVATE`|以签批人确认的外部查单证据关闭 uncertain 项|

每次领取都要满足两个用量上限。已用量、未结算项目的最大用量和本次最大用量之和不得越线。运行中的新增限制不取消已领许可。墙钟按首次领取后的实际秒数计算，包含暂停、退出和重启的时间。签批人扩大上限时签署新的额度，不重置用量、幂等键或已批的阶段集合。改动配置原文会触发漂移保护，日常热控制请使用 control。

## 如何写插件

配置和切片用 UTF-8 JSON。节点名由拓扑提供，节点声明 `slots`，可选 SSH 别名与 Python 路径，同一物理机只登记一次。每个阶段声明 `plugin`、`contract`、`nodes`、`timeout` 和 `workers`。配置文件路径相对所属 JSON 文件解析。没有 roles 时是纯 CPU。角色的 `mib` 是单设备峰值承诺，`kind`、`devices`、`count` 和 `share` 可选。角色之间总是选不同设备，共租须双方都同意。设备声明 `kind` 和 `floor`，带显卡节点还须提供 `probe` 和 `max_age`，不允许缺样放行。

插件是已审核的单文件 Python，入口为 `def run(request)`。隔离解释器在临时工作目录执行源码。包外依赖由使用者固定在节点解释器环境中。请求含 `protocol,kind,job,stage,key,token,item,params,parents,contract,cost,roles,devices`。父项按名称提供 `sha,contract,data`。插件返回可序列化的 JSON 对象。真实服务插件须把 key 传给支持幂等的服务，禁用隐式重试，限制最大收费，凭证通过受保护的执行环境提供。不要把凭证写入参数、证据或返回值。

```python
def run(request):
    return {
        "status": "ok", "key": request["key"], "contract": request["contract"],
        "data": request["item"], "usage": {"input": 0, "output": 0},
    }
```

探针入口相同，收到 `protocol,kind,devices`，返回逐设备的 `{"free": 空闲MiB, "pids": [{"pid": 整数, "start": "启动身份", "mib": 占用MiB}]}` 映射。应使用稳定物理标识、可区别重启和 PID 复用的启动身份，采样失败抛错，禁止捏造空闲值。未提供探针时只支持 CPU。可选的 [全卡 NVML 探针](examples/nvidia_probe.py) 要求节点另装 nvidia-ml-py，只在合成数据上通过了测试。SSH 节点使用已配置的 OpenSSH 别名、BatchMode 及严格主机密钥校验。各次调用经 stdin 传入源码和 JSON，没有常驻远端组件。

## 崩溃时先看证据

重启后先执行 `keel recover ID` 或直接 `keel run ID`。只被预留的任务可恢复为 ready。已激活的调用若没有可核对的完整响应，进入 `uncertain`，预算和资源继续保留。已持久化的成功收据可直接结算。超出声明用量的有效账单会阻止整个作业新增派发，必须按原回执对账。用 `keel watch ID --json` 查看 `open` 中的 key 和 token。向供应商按 key 查单，并在确认远端已结束后准备包含 `token`、非空 `proof`、`response` 的 JSON。response 必须是原始的合约成功响应，或有可信证明的未受理响应 `{"status":429,"key":"…","admitted":false,"proof":"…"}`。只有后一种能在仍有退避档时重试。查不到记录本身不证明请求未被接受。无充分证据时保留隔离。

以下是核对成功的证据形状。请使用供应商返回的实际数据、版本和用量，勿把示例值用于对账。

```json
{
  "token": "<the open attempt token>",
  "proof": "<verified provider record and remote job termination>",
  "response": {
    "status": "ok", "key": "<the stable operation key>", "contract": "decision/v3",
    "data": {"action": "example"}, "usage": {"input": 23, "output": 7}
  }
}
```

**边界**　Keel 没有跨供应商的原子事务。断电时可能漏派或无法自动找回答案。外部进程可在采样之后抢占资源，Keel 不给它们发信号，也无法保证第三方不会 OOM。私钥需要与 Agent 的权限边界分离。请保护数据库、信任根、解释器与执行环境。已签批插件被视为可信，临时目录和显卡环境变量不能隔离恶意代码。勿并行运行同一账本的不同副本。

[历史反例与基线](docs/postmortem_archaeology.md) · [状态机和失效窗口](docs/invariants_and_architecture.md) · [验收记录](docs/verification.md)
