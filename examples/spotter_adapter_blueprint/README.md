# 单机离线适配示例

在已安装 Keel 的仓库根目录运行 `python -B examples/spotter_adapter_blueprint/dry_run.py`。脚本用临时目录、一次性测试密钥、合成输入和模拟设备完成派发。测试进程只运行 CPU 代码。示例不导入外部项目，不读取硬件，也不访问推理服务。

|文件|物理行|用途|
|---|---:|---|
|`topology.json`|9|一台机器，四个槽，两张虚构设备，各自有安全余量|
|`paired.json`|14|一个阶段同时需要两张不同型号的设备，整组领取|
|`split.json`|26|prepare → decide → replay，audit 核对 decide 和 replay 的内容|
|`items.json`|6|四条输入，ID 固定|

两套作业共用 55 行配置和输入。调度、签名、子进程、收据发布和 SQLite 结算走真实路径。演示入口仅传递虚构角色标识，实际工作进程隐藏显卡。以下断言由脚本自动检查。

1. paired 完成 4/4，split 完成 16/16。两个作业各自模拟消耗 input 92、output 28，剩余预留为零。
2. split 先只签批 prepare 和 decide，四个决策线程同时过屏障。完成 8/16 后重开账本，再单独签批剩余阶段。
3. 回放从同一条目的 `decision/v3` 产物读取决定。审计核对实际回放内容、前后账单与父链。

## 替换为本机任务

真实库存使用 [machine.json](../machine.json) 和 `keel probe`。必须换成实际物理 UUID、峰值与安全余量。这里的 `probe.py` 只服务离线测试。

|需求|阶段配置|
|---|---|
|CPU 四并发|省略 roles，设置 `"workers":4`，机器至少有四个空槽|
|单卡|`"roles":{"sim":{"mib":3072}}`|
|异构双卡|`"roles":{"policy":{"kind":"large","mib":11264},"sim":{"kind":"small","mib":3072}}`|
|单机两卡|`"roles":{"ranks":{"count":2,"mib":3072}}`，插件按分配列表启动本组子进程|
|共用一张卡|各共租角色都声明 `"share":true`，保留各自完整峰值和设备余量|

插件读取 `request["devices"]` 获取可见顺序，按 `request["roles"]` 找到每个角色的设备。真实付费接口须禁用盲重试，每次独立付费操作对应一个条目与逻辑键。多次独立收费应拆分成多个阶段，或使用可查单的服务端事务。
