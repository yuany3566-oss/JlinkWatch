# 参与 JlinkWatch

请从 main 创建分支，每次提交集中解决一个问题。在 PR 中说明复现步骤、变更原因和验证结果。

输出位于 `dist/JLinkWatch/`。`test_app.py` 需要将 `JW_TEST_ELF` 指向自备的测试 ELF，含超过 100 个变量、`rx_write`、`rx_read`、5 元素数组 `samples` 和至少 5 个字段的结构体 `packet`。默认不传 `--hardware` 或 `--reset`。

报告问题请附 Windows 版本、软件版本、设备型号和最小复现步骤。请先脱敏，不要附带设备地址、项目路径、令牌、生产报文或固件。

## 发布流程

1. 在干净工作区按 README 构建并运行测试，记录未覆盖的硬件条件。
2. 仅提交源码、图标、脚本、文档和测试。不要提交构建目录、用户配置和厂商文件。
3. 从验证过的提交创建版本标签，压缩可执行目录并附上所需脚本。将 ZIP 与 SHA256SUMS.txt 上传到 GitHub Releases。
