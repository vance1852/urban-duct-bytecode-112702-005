# 异构巡检终端的规程编译与便携执行

便携终端在合成管段上的观察、登记与换机记录。终端指令为纸面接口及样本回执，
系统只接入模拟器：操作员输入观察与凭据，不向设备发送控制指令。

数据约定见 [资料协议](protocol.md)。项目使用 Python 3.11 标准库，无需安装依赖，
全部能力可离线运行。

## 工具链总览

`duct/` 是一套本地“编译器 + 解释器”，把 `.duct` 规程与 `devices.json` 能力表
编译成各机型的**已发布部署物**，再由离线解释器消费 `turns.json` 式的纸面流水：

| 模块 | 职责 |
| --- | --- |
| `duct/parser.py` | 行导向词法/语法分析，节点保留源码行 |
| `duct/static.py` | 声明、类型、效果合同、递归与等待完整性检查 |
| `duct/ir.py` | check 步骤内联展开，标注每条语句的支路路径条件 |
| `duct/contracts.py` | devices/effects 资料加载与结构校验 |
| `duct/compiler.py` | 按机型降级、路径敏感可行性裁决、原子交割边界校验 |
| `duct/runtime.py` | 流水回放、换机对账、续作诊断、回执溯源、状态持久化 |
| `duct/pipeline.py` | 端到端编译/发布/部署物重载 |
| `duct/cli.py` | 命令行入口（`ductc.py` 启动） |

## 常用命令

所有命令在仓库根目录、以隔离模式运行（不读取环境中的第三方包）：

```bash
# 资料自检（原有脚本）
python3 -I inspect_inputs.py

# 编译规程，为每个机型发布部署物到 dist/
python3 -I ductc.py compile procedure/segment-1.duct procedure/segment-2.duct -o dist

# 查看机型可行性裁决与带源位置的阻断诊断
python3 -I ductc.py feasibility -a dist
python3 -I ductc.py feasibility -a dist -m LT          # 只看某机型
python3 -I ductc.py --format json feasibility -a dist  # 机器可读

# 回放终端往来流水（默认遇错收集后继续；--strict 首个拒收即停）
python3 -I ductc.py play -t turns.json -s runs.json

# 换机后的续作诊断、巡检进度、回执溯源到规程语句
python3 -I ductc.py continue -s runs.json -r D8
python3 -I ductc.py progress -s runs.json -r D7
python3 -I ductc.py trace    -s runs.json -r D7 --row condition

# 测试
python3 -I run_tests.py
```

## 可行性裁决语义

发布员在下发前即可知道某机型能否兑现规程，裁决为 `full / partial / none`：

* **路径敏感，不见指令就否决整机**：每条语句带支路条件（如 `tagged=true`）。
  低配机只在当前路径确实到得了该语句、且无等价替代时才算受阻；高配专属支路
  不影响其它路径的可执行性。
* **替代只走能力表声明的 substitute 链**。`batch` 在 LT/LX 上降级为
  `pending`（逐行候选留存）+ `seal`（封存点统一可见），登记含义、最少凭据与
  成组范围与规程一致。
* **原子边界不可拆**：`atomic` 分组在无缓冲（buffer=0）、只有逐条 `write` 的
  机型上直接否决；`independent` 分组才允许 write 逐条独立交割。
* 缓冲不足、缺少凭据合同等都会产出带**源规程位置、机型、前提路径、继续条件**
  的阻断诊断，而不是到现场才发现替代方案破坏交割。

## 换机与对账规则

* 已确认观察与已交割登记按原值保留，换机不要求重新实际检查；已采观察不得覆盖。
* 观察没录完可在新终端继续，后续路径按已采布尔观察的原值判断。
* 原终端可能已完成但回执未到的登记**必须先对账**：在途调用未交割前，新终端
  不得重复登记，同组未确认行不可见。`continue` 会列出悬空行与继续方式。
* 回执严格绑定领用的规程版本、调用号与产生它的规程语句；即使新旧版本步骤同名，
  回执也不得归入另一版本或另一组检查（`turns.json` 中 seq 7 即此拒收样本）。
* 依赖旧机特殊能力的未完成路径，诊断会指明需要换用的机型与能力。

## 资料更换与旧任务

部署物内嵌规程源码与能力表快照，是自包含的。项目使用者更换新规程或
`devices.json` 后重新发布，不会影响已下发的旧部署物；旧任务凭原部署物
重载（`load_artifact_dir`）即可继续或查验，回执仍能回溯到当时版本的语句。
