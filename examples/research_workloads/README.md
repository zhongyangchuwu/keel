# 四套可直接运行的科研蓝图

从仓库根目录用已安装 Keel 的解释器运行 `python -I -B -u examples/research_workloads/demo.py`。演练在临时目录建账、生成一次性 Ed25519 密钥并清理。所有子进程只执行标准库 CPU 代码，端口只监听本机回环。`inventory.py` 返回四个虚构标识，不能用于生产。真实主机使用[只读探针](../machine.json)。

|配置|演练会核对的结果|
|---|---|
|[ddp.json](ddp.json)|借用 `collective` 的四卡独占规格。四个 rank 各有独立进程组，使用同一会合地址。rank 0 等到三名伙伴连入后才开始。排空时四组收到 SIGUSR1，延迟写盘并确认同一步。重排后从已发布步数继续|
|[pair.json](pair.json)|`server` 和 `client` 申请不同 kind。TCP 探活成功后启动客户端，客户端从参数和环境读到同一端口。收到应答，客户端正常退出，监督器关闭服务端|
|[fit.json](fit.json) → [sweep.json](sweep.json)|先提交上游，再提交带 `afterok` 的扫描。`fit` 完成前三个条目均等待。随后 `workers=3` 允许三个分条进程叠跑，各读一个完成的存档，分别写 `score.json`|
|[api.json](api.json)|签批后从单并发恢复到四并发，签名扩展墙钟。模拟六张本地账单，其中一条响应丢失。再次调度不能重开票。核对凭据并签名转为 done，实耗 input 42、output 18|

## 从命令行观察

`ddp.json` 为高优先级作业启用 `strict_priority`。等待四卡期间，低优先级作业不能在候选卡集内补位。删除该字段可恢复常规回填。`collective` 模板明确设定 `PYTHONHASHSEED`。`drain` 保留暂停状态，`cancel` 则请求存盘并封存为 `aborted`，再次运行需要 `requeue`。

以下命令在仓库根目录运行。保持同一个环境和工作目录，可在另一个终端指定相同 `--home`。

```bash
demo=examples/research_workloads
work=$(mktemp -d)
export KEEL_HOME="$work/ledger"
keel init "$demo/machine.json"
keel submit "$demo/ddp.json"
keel submit "$demo/pair.json"
keel submit "$demo/fit.json"
keel submit "$demo/sweep.json"
keel ps
keel scheduler --until-idle --poll 0.2
keel logs ddp --role rank0 --tail 8
keel logs pair --role client
keel audit sweep --json
```

`demo.py` 自动发出排空和重排请求。上面的手动命令默认让 ddp 正常结束。要手动中断，在 rank0 输出 `bound` 后运行 `keel drain ddp`，等 `watch` 显示 paused 后执行 `keel requeue ddp`。若调度循环已退出，重新执行 `keel scheduler --until-idle`。要在同一队列混合签批任务，请先运行 `keel keygen`，再在初始化时指定公钥，详见[签批与解封](../../README.md#付费批处理和签名解封)。

## 执行接口

- `continuous` 默认一次启动一个命令，适合现成启动器。`launch: per_device` 则每卡启动一份相同 argv，提供 `RANK`、`LOCAL_RANK`、`WORLD_SIZE`、`LOCAL_WORLD_SIZE` 和公共 `MASTER_ADDR`、`MASTER_PORT`。两种启动方式择一。`CUDA_VISIBLE_DEVICES` 的 UUID 顺序与 `KEEL_GPU_INDICES` 的物理索引顺序一致，只有提供物理索引的探针才有完整索引值。
- `coupled` 每个角色只看到自己的卡。`ready` 可以写成 `{"type":"http","path":"/health","timeout":10}`，仅接受 2xx，也可写成 `{"type":"file","path":"ready.json","timeout":10}`，由服务端创建 `KEEL_READY_FILE`。在参数里，`{role.server.dir}` 指向该角色的尝试目录，`{role.server.ready_file}` 和客户端环境 `KEEL_SERVER_READY_FILE` 给出实际就绪文件路径。服务端自行选端口时由客户端核对本机地址并读取文件中的端点。就绪前不启动下游。端口握手示例见 [pair.py](pair.py)。若协议不能接收空 TCP 探测连接，选择 HTTP 或文件。
- `KEEL_JOB`、`KEEL_ROLE`、`KEEL_ITEM_ID`、`KEEL_ATTEMPT` 标识当前工作。`KEEL_REQUEST_FILE` 提供当前请求 JSON。`KEEL_DEPENDENCIES` 是父作业 ID 到状态根目录的 JSON 映射。`{dep.fit}` 展开为父状态根目录。`{item.step}` 取自 [checkpoints.json](checkpoints.json)。`{checkpoint_dir}` 和 `{resume_dir}` 分别对应 `KEEL_CHECKPOINT_DIR` 和 `KEEL_RESUME_DIR`。
- 每次运行的 `KEEL_ATTEMPT_DIR` 保留日志、临时诊断和业务自选文件。`TMPDIR` 为可清理的临时空间。跨尝试使用的存档必须写到状态目录。生产训练应原子发布完整版本与摘要，扫描程序复核数据后再用。示例 [train.py](train.py) 只模拟进程通信和断点协议。
- 收费插件以 `request["key"]` 标识一次逻辑调用，`request["token"]` 对应本次尝试。插件只能做有证据支持的受理判定。`request["parents"]` 包含同条目上游产物。独立回复描述符承载 `status,key,contract,data,usage`。日志输出供诊断。参见 [invoice.py](invoice.py) 和[多阶段示例](../spotter_adapter_blueprint/README.md)。

[单机接管时的适配清单](../../docs/spotter_handoff.md)列出需要替换的入口、变量和证据。
