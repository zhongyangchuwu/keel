# 单机接管清单

只读对照 Spotter 提交 `d7ac95c69aa7b01d9c32dcc4c48fd2f32e95f697` 的 Git 内容。没有导入或执行该项目。下面的片段供部署复核。实际验收使用[离线蓝图](../examples/research_workloads/README.md)。本次没有训练、仿真、真实账单或框架显存实验。

## 先划定工作边界

1. 用 `keel probe examples/machine.json --json` 读取物理 UUID。在新的机器 JSON 中保留内置探针，替换 `devices`、`pool`、`kind` 和安全水位。与原调度器划清互斥卡池，按实测峰值保守配置。排队等空卡，绝不驱逐外部进程。
2. 为训练、策略服务、仿真和 CPU 批处理分别声明 `profiles`。固定虚拟环境 PATH、数据和缓存目录。把预分配开关、线程和渲染变量放在相应模板中。只给收费阶段声明凭据变量名。`slots` 至少覆盖期望同时运行的作业或批处理条目数。两个角色共占一个作业槽。
3. 使用同一份新账本和固定代码部署。通过 `cwd`、`sources`、输入清单和环境摘要锁定入口。业务产物、Hydra 日志、缓存和 Python 字节码写到独立工作区，保持参考仓库只读。对更大的依赖树应固定只读版本或镜像。保留旧队列未结账单和既有实验身份。

## 1　4 × A100 训练

从 [ddp.json](../examples/research_workloads/ddp.json) 开始。保留 `launch=per_device`，在训练模板设 `gpus=4`、`exclusive=true`。`shared/configs/runtime/pi05_a100_ddp4.yaml` 中每卡最低空闲 56 GiB、分配器限制 52 GiB，换算后可按 `mib=53248` 配合至少 `floor=4096` 做初始校验。实际总峰值还包括通信和分配器之外的开销，须用受控试跑重新定值。

```json
{
  "id":"fit", "mode":"continuous", "profile":"collective",
  "launch":"per_device", "seconds":86400, "stop_signal":"SIGTERM", "grace_seconds":180,
  "command":["python","-m","pi05_distill.workflows.sft.train_pi05_sft",
             "mode=train","runtime=pi05_a100_ddp4","runtime.gpus=[{gpu_indices}]",
             "output={checkpoint_dir}"],
  "sources":["pi05_distill/workflows/sft/train_pi05_sft.py","pi05_distill/distillation/train.py"]
}
```

这里假设 `cwd` 已定位到受保护的应用根目录，数据、模型、实验配方和实际训练时限另行冻结。示例时限和宽限仅用于展示字段。`pi05_distill/configs/pi05_sft.yaml` 默认 mode 为 profile，正式训练需要显式选择 train。

- `pi05_distill/distillation/train.py` 第 94–107、288–323 行处理 SIGTERM/SIGINT，读取 rank 变量，用物理索引读显存，按本地 rank 选掩码内设备。实际适配用 SIGTERM。离线示例用 SIGUSR1 验证可配存盘。不要再启动第二个 rank 启动器。
- 第 197–235、379–380 行要求显式传入完整存档。续训入口需要从 `KEEL_RESUME_DIR` 下的 `latest_checkpoint.json` 获取 `path`，确认没有同名 `.partial`，存在 `resume`、进度与各 rank 状态，校验版本和摘要，再追加 `resume=实际路径`。不能把状态根目录直接当作单个存档。建议用经审查的轻量入口在 exec 前完成这一步。若启用原项目的隔离运行模式，还要生成其指定的冻结配置并遵守原入口的参数限制。

## 2　异构双卡评测

从 [pair.json](../examples/research_workloads/pair.json) 开始。服务和客户端各设一个单卡 profile，分别绑定策略模型和仿真环境。两侧从各自的 `KEEL_GPU_INDICES` 读取物理索引，工作进程保持在受管组内。

```json
{
  "server": {
    "profile":"service",
    "command":["python","-m","adapter.policy","--gpu","{gpu_indices}","--out","{role.server.dir}/service"],
    "ready":{"type":"file","path":"service/ready.json","timeout":300}
  },
  "client": {
    "profile":"viewer","depends_on":["server"],
    "command":["python","-m","adapter.rollout","--ready","{role.server.ready_file}"]
  }
}
```

这是 `roles` 片段，`adapter.policy` 与 `adapter.rollout` 是待提供的入口名。`shared/bounded_policy_server_pi05.py` 第 39–57 行核对数字掩码与配置的 `physical_gpu`，要求输出子目录尚不存在，自主选择端口并原子发布含 endpoint 的就绪文件。适配层应核对 UUID 和物理索引映射，生成服务配置，并处理该数字掩码约定。保留单卡隔离。客户端读取就绪文件后核验回环地址、进程身份和模型信息，再连接实际端点。若服务直接监听 Keel 分配的端口，可沿用 TCP 或 HTTP 探活。

`astra_repair/workflows/eval/launch_astra_demo_pair.py` 第 271–300 行包含选卡与等待逻辑。接入时将实际的服务和评测步骤作为两个受管角色，避免叠加旧调度器或让进程另起会话。内核不会从文件反序列化任意命令。

## 3　四并发 API 决策

保留 [api.json](../examples/research_workloads/api.json) 的 `policy=strict`、`decide.workers=4` 和无卡配置，替换输入与 `invoice.py`，设置真实单条上界、总额、墙钟和已允许的未受理退避档。`astra_repair/workflows/eval/eval_astra_repair.py` 第 83–96 行区分单条决定与整批入口。`astra_repair/offline_repair/decisions.py` 第 12、115 行已有并发层。适配单个条目，保留原条目锁、输入身份与完成证据，并发统一交给 Keel。

插件负责按 `request["key"]` 只发一次，返回经核实的 `contract,data,usage`，把可独立核对的账单 ID 与调用键对应起来。只有明确未受理才返回带证明的 429。失联进入 uncertain，不允许 SDK 内部盲重试。真实供应方的幂等性、计费单位和查单能力须单独验证。原工作流若要求首个错误即停止整批补位，应由控制端显式 `drain`，默认隔离粒度是条目。

## 4　Checkpoint Sweep

保留 [sweep.json](../examples/research_workloads/sweep.json) 的 `afterok=fit`、`workers` 和每条输入 ID。将条目改为预期 step 或存档标识。单条评分入口从 `{dep.fit}/main/main` 读取完成的发布索引并校验存档，将 `{item.step}`、配置与本条独立输出目录传给评测器。`afterok` 校验父收据，磁盘上模型文件的内容和完整性由适配器复核。训练前不知道完整扫描范围时，训练结束后从发布索引生成不可变输入，再提交扫描。

`pi05_distill/workflows/eval/run_pi05_checkpoint_sweep.py` 第 107–115 行给出了 `--config`、`--checkpoint`、`--out` 的单条参数。`run_pi05_eval.py` 第 34、90–110 行还会组装旧调度参数并清除设备掩码。应选择保留 Keel 掩码的单条执行入口。需要策略服务和仿真的扫描可按存档提交 coupled 作业，由同一队列限流。单进程评分才直接复用原生 batch 示例。
