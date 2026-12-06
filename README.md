# EventDesk v0.5 源码归档

本仓库收录 Windows 版 `EventDesk_v0.5.exe` 发布源码中可独立使用的模块。所收录的原版文件逐字节保留，[SOURCE_SHA256.json](SOURCE_SHA256.json) 记录了文件校验值及对应 EXE 的 SHA-256。

| 文件 | 用途 |
| --- | --- |
| `factor7_source.py`、`factor7_runtime/` | 读取 HiBT 公开 K 线并计算 v0.5 冻结版七因子信号 |
| `bridge_core.py` | 处理模拟信号快照，维护本地 SQLite 状态和订单账本 |
| `single_test_runner.py`、`test_runner.py` | 单笔与双笔测试计划的检查、状态流转和结果记录 |
| `test_*.py` | 使用构造行情、临时账本和模拟客户端的回归测试 |

原版桌面入口依赖第三方浏览器会话提取与复用模块，这些文件及 EXE 未收录。本归档可运行回归测试，无法独立重打包原桌面程序。

## 运行回归测试

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -v
```

独立检出时会跳过一项与原服务器策略目录进行逐字节对照的测试。

上游代码的版权声明见 [UPSTREAM_HIBT_LICENSE.txt](UPSTREAM_HIBT_LICENSE.txt)。
