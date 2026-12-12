# Keel v0.1.0 红队审计报告

2026-12-12 UTC，目标为 `f98d0513341a4a9990a8412bcb41b9945b6e2227`。下文行号全部属于这个提交。用 `git show f98d051:src/keel/文件名 | nl -ba` 复查。先通读全部受控文件，再运行原套件和新增测试。两次运行之间未修改 `src`、原测试、`tools` 或打包配置。复现时使用红灯提交 `87dccf3782fc68134c9a8b7f7db7dc2555f4312e`，该提交保留了未经修复的内核和全部冷启动测试。后续版本按单机需求删除了 SSH 与多机实现和测试，历史结果仍可复查。

**结果**　[原套件日志](evidence/v01_baseline.log) 为 235 通过，1,047 条语句及 312 个分支出口无遗漏，五个状态机执行 6,800 步，CrashMachine 自杀 143 次，另外 22 次固定切点。[红灯日志（仅去行尾空格）](evidence/v01_red.log) 为 30 失败、6 通过，耗时 28.11 秒。30 是参数展开后的用例数，含新能力缺失、可读性、诊断质量和多个相同根因。不能当作 30 个独立漏洞。

原测试和红队测试分别由 PID 575831 和 596337 执行，运行前后各自均未出现在只读计算进程表，均为 0 MiB。测试未加载 GPU 计算框架。所有临时数据在本仓库，外部项目仅由原计量工具以禁止可选锁和按需抓取的 Git 读取。没有对外部进程发信号、启动业务系统或请求外部推理。临时 sshd 使用随机非特权 UID、单次连接调试模式、临时客户端和主机 Ed25519 密钥、独立配置和已钉住的主机公钥。只有回环监听。宿主无现成的可登录非 root 账户，使用本地解包的 libnss-wrapper 给该子进程提供临时身份。旧客户端只支持别名，测试的临时 ssh 入口只追加独立的 `-F` 文件并 exec 真正的 OpenSSH 客户端。

## 1　计量与可维护性

`tools/sloc.py:32–54,70–80` 按 token 覆盖的非空物理行去重，跳过空白、注释和文档字符串。多行 SQL、括号、装饰器和 worker 都计入。工具文件 SHA-256 为 `647bf7122b46f127b3f976e10478495525e5a6c7a2e97be5521ef5cd18e8ff5e`。用 `python -B tools/sloc.py --baseline /data/code/Spotter` 逐一核对 13 份固定 Git 对象，结果为 1,354 / 3,436，即占 39.4063%，减少 60.5937%。没有发现漏算安装包、分号拼行或脚本代替内核。对照组是包含领域逻辑的整文件，新侧只计通用安装包。示例中的 NVML 探针另有 39 SLOC，离线演示入口 51，合成业务和采样分别为 17、2。两侧功能不等价，比例不能证明同等实机能力。

|模块|物理行|SLOC|最大字符数及位置|
|---|---:|---:|---|
|__init__.py|4|2|63 @ 1|
|__main__.py|3|2|24 @ 3|
|cli.py|184|165|105 @ 42|
|codec.py|89|65|104 @ 20|
|engine.py|285|263|106 @ 47|
|ledger.py|293|265|107 @ 150、199|
|resources.py|155|137|101 @ 37、88|
|runner.py|26|20|93 @ 13|
|spec.py|197|164|107 @ 82|
|storage.py|162|138|117 @ 22|
|views.py|142|133|104 @ 133|
|合计|1,540|1,354|117|

**低**　`test_core_respects_declared_width` 击中 `storage.py:22,27` 两行 117 和 114 字符，超过 pyproject 声明的 108。`test_no_statement_packing_or_nested_comprehensions` 在 `engine.py:65–73`、`spec.py:193`、`storage.py:57–60` 检出嵌套推导，分别承载候选依赖选择、清单摘要、用量聚合。另建议拆开 `resources.py:114–133` 的共享判定、`views.py:133` 的双重循环和 `storage.py:159` 的展开。无证据支持主观造假指控。

## 2　覆盖率与存储边界

`pyproject.toml:1–28` 无覆盖排除。全包 `pragma: no cover` 和 `no branch` 均为 0。`cli.py:173–182` 的总异常处理统一封装 CLI 错误。`engine.py:146–149,203–205,274–276` 三处 BaseException 清锁后重新抛出。`engine.py:240–252` 和 `resources.py:49–68` 把异常压成类型名，隔离有效，具体状态丢失。原测试包含真实 WAL、fsync、锁和进程崩溃。覆盖数字不衡量相同分支中的错误分类，SSH 用例拦截了 subprocess.run，NVML 由假模块代替，`tests/test_chaos.py` 的 SQLite 提交错误依赖注入。

|严重度|源码|红灯测试及实测|
|---|---|---|
|高|engine.py:29–39,119–129,197| `test_clock_rollback_cannot_reopen_expired_budget` 在 t=1000 首领，2001 已触发墙钟限制，回拨至 1011 重启竟再次 done。旧逻辑只拒绝早于首领的时间|
|中|storage.py:73–93,106–118，cli.py:173–182| `test_sqlite_busy_is_actionable_and_atomic` 用独立解释器占有 BEGIN IMMEDIATE。第二连接确认 SQLITE_BUSY，旧 CLI 只有 OperationalError 和字符串。未越权领取，释放锁后可以继续|
|中|ledger.py:169–195,228，views.py:103–119| `test_uncertain_receipt_truncated_after_quarantine_is_detected` 先封存传输故障再截短，因事件 sha 为空，深审计漏报|

正面对照 `test_other_process_damages_receipt_recovery_stays_per_item[truncated/deep]` 用第二个解释器写残损文件并 fsync，两个已激活项各自隔离。 `test_cross_process_truncated_cas_remains_terminal` 证明已完成项不会复发，下游被拦截。不能把进程崩溃等同整机掉电。

## 3　GPU 和传输

|严重度|源码|验证与结论|
|---|---|---|
|高，缺能力|examples/nvidia_probe.py:12–54，spec.py:87–94，resources.py:45–68| `test_signed_smi_probe_is_accepted_without_importing_vendor_modules`、`test_accept_real_inventory_not_only_free_counter`。旧版有真正的可选 NVML 代码，会以 boot ID 和 starttime 二次确认身份，对同卡计算和图形重复 PID 取大值。但安装包无 nvidia-smi 解析器，接口拒绝 index、uuid、total、used、name。多进程、空表、未知名和单位边界在此路径均无实现|
|高|resources.py:17–42，engine.py:240–252，ledger.py:53–56| `test_loopback_returns_verified_artifact_or_business_failure[7]` 和 `test_ssh_return_status_survives_the_transport_boundary[7-failed/255-uncertain]`。真实业务退出 7 被判 uncertain，模拟 255 正确隔离却丢失原退出码，二者原因都只剩 ValueError|
|中|resources.py:31–42，runner.py:15–22| `test_large_native_stdout_cannot_corrupt_reply` 直接向两个 FD 各写 8 MiB。旧实现 Python 层 redirect 无法隔离原生输出，导致 JSONDecodeError，capture_output 还会无界缓存。此次未复现普通双管道死锁|
|中|spec.py:78–86，resources.py:21–30| `test_signed_ssh_configuration_and_deadlines`。不接受独立客户端配置、连接期限、保活间隔和清理宽限，无法在审批中绑定该文件|

`resources.py:17–42` 有真实 OpenSSH 调用，`BatchMode=yes`、严格主机密钥、`--`、shlex.join 和 stdin 都已存在。旧版用随机端口 37671 和 UID 20705517 成功回传带引号、换行和中文的内容并核对 SHA。原别名恶意选项测试成立，未证实命令注入。`test_ssh_exit_255_does_not_get_reclassified_by_stderr` 确认失败输出不会被解释为可重试 429。

## 4　进程树与资源泄漏

**严重**　`resources.py:32–40` 的 timeout 只约束直接子进程，`runner.py:10–22` 没有独立会话、父死通知、宽限升级或后代收割。`engine.py:236–252` 的锁不能结束进程。 `test_real_tree_reclaimed_without_external_signals[timeout/cancel/parent_killed/early]` 使用独立 controller → Python worker → 中间进程 → 持 flock 的末端进程。末端记录 TERM 且继续存活。旧版四种事件后均至少 3 秒未能释放锁。日志中对应组号依次为 596559、597312、597374、597505。组号只是历史观测，绝不能据此执行清理。 `[drain]` 正确等待在途结束，第二项未发，必须保留这种语义。

**严重**　`test_loopback_loss_holds_then_signed_resolve` 在远端已 fsync 一笔模拟账单且持锁后，验证 sshd 为测试新建会话组长、远端命令处于不同会话，再强杀这个临时 sshd 组以断开已接受的连接。旧版能进入 uncertain、保留额度且未重发，但 4 秒后远端锁仍未释放。测试通过临时停止文件、有限自退出时间和 subreaper 回收测试后代。只杀监听进程未必断开已建立会话，故不能凭监听进程已退就宣布断网验证成功。

## 5　对账与审计

**高**　`storage.py:29,136–140` 只有普通 INSERT。`views.py:98–121` 只检查还存在且带 sha 的事件。`test_audit_detects_missing_or_edited_resolution[delete/edit/retime]` 分别删除签名结算、改事件类型、改时间，三次审计均返回空 issues。签名只涉及对象和证明，不能证明事件集合完整。防同权限管理员整盘重写仍需账外可信锚点。

**中**　`cli.py:45–57,91–92,122–151` 和 `ledger.py:268–285` 已有签名对账。原套件的激活后自杀、先记账后自杀与 429 未受理证据路径可信。 `test_signed_resolution_has_explicit_dispositions[succeeded-done/requeue-ready/aborted-aborted]` 和 `test_human_ledger_surfaces_reconciliation_identity` 显示缺显式意图、终止封存和人类可用的查单身份。旧版支持补成功或按退避处理 429，不能称为完全无出口。未获证实的“查不到”依然不能重排。

## 6　签批体验与时间窗口

**高**　`resources.py:37` 复制整个控制端环境，`spec.py:185–196` 和 `engine.py:189,216–221` 未绑定它。`test_unreviewed_environment_is_not_inherited` 证明领取后添加的值出现在真实已批准产物中。 `test_inherited_path_is_not_a_launch_selector` 证明 PATH 漂移未拦截。 `test_declared_environment_bound_at_activation_not_logged` 显示也没有声明后按摘要检查的方式。它们不证明签名算法被破解。

**中**　`codec.py:66–73,85–89` 新建时 O_EXCL 和 0600 正确，但签字时跟随链接且不查权限。`test_private_key_must_stay_private[symlink/accessible]` 两次均能批准。 `test_private_key_discovery_and_public_file` 击中 `cli.py:36–46,69–72`，用户必须显式给出私钥路径、复制 hex、公钥初始化。原 `test_all_commands_have_a_machine_contract` 已实操从生成、提交 pending、审核、热调到对账的主路径，旧跨机可手工传 hex。

**守住的边界**　`tests/test_approval_dag.py::test_last_pre_launch_binding_detects_drift` 六种改动保持 mtime 仍被拦截。清单重算、Ed25519 的阶段和队列绑定、签名扩额、输入和源码按字节执行、重复激活拒绝、非受理 429 以外不自动重派、资源按 token 整组占位、只读快照与已闭合父链校验都有执行证据。单机可信控制端、供应商证明真实性、系统解释器和已批准插件仍是信任前提。

## 复查入口

```bash
python -B tools/sloc.py --baseline /data/code/Spotter
python -B -m pytest -q -s --tb=short tests/test_redteam.py tests/test_process_tree.py tests/test_loopback.py
```

完整的宿主复测需在允许读取驱动且允许降到无特权 UID 的测试环境中运行。把 TMPDIR 和 pytest 独占 basetemp 放在仓库私有临时区域内。只在本地生成 OpenSSH 密钥。日志中的外部设备总进程数会变，以测试 PID 的读数判定隔离。
