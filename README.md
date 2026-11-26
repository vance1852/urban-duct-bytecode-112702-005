# 异构巡检终端的规程编译与便携执行

便携终端在合成管段上的观察、登记与换机记录。终端指令为纸面接口及样本回执。

数据约定见 [资料协议](protocol.md)。项目资料使用 Python 3.11 标准库读取，无需安装依赖。仓库保留的是资料和接口约定。

在项目根目录运行 `python3 inspect_inputs.py` 查看资料并检查文件关联，运行 `python3 -m unittest discover -s tests -v` 核验资料的格式和完整性。
