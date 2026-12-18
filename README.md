# JlinkWatch

通过 J-Link 观察嵌入式变量、波形、内存与外设寄存器，支持 Keil 联动。

[![Windows](https://img.shields.io/badge/Windows-x64-0078D4)](https://github.com/yuany3566-oss/JlinkWatch/releases/latest) ![Python](https://img.shields.io/badge/Python-3.14-3949ab) [![Release](https://img.shields.io/github/v/release/yuany3566-oss/JlinkWatch)](https://github.com/yuany3566-oss/JlinkWatch/releases/latest)

**[下载 Windows 版](https://github.com/yuany3566-oss/JlinkWatch/releases/latest/download/JlinkWatch-win-x64.zip)** · [版本记录](https://github.com/yuany3566-oss/JlinkWatch/releases) · [反馈问题](https://github.com/yuany3566-oss/JlinkWatch/issues) · [参与开发](CONTRIBUTING.md)

## 安装

下载 `JlinkWatch-win-x64.zip`，GitHub 自动生成的 Source code 压缩包仅供源码开发。解压到可写目录，运行 `JLinkWatch.exe`。安装 SEGGER J-Link 软件，选择本机的 `JLink_x64.dll`。Keil 仅在使用工程编译与下载时需要。

可用 PowerShell 执行 `Get-FileHash .\JlinkWatch-win-x64.zip -Algorithm SHA256`，与同一版本的 `SHA256SUMS.txt` 核对。

## 第一次使用

1. 选择与板上固件一致且保留 DWARF 调试信息的 ELF 或 AXF 文件。核对实际芯片型号，界面默认值 `GD32F303VG` 仅作示例。
2. 添加变量，展开数组或结构体，勾选要绘图的条目。连接探针后启动采样，按需要调整采样间隔。
3. 查看寄存器时使用 **SVD…** 导入对应芯片的 CMSIS-SVD 文件。固件、厂商 DLL 和 SVD 需自行提供。

## 自动化示例

启动桌面端后，在解压目录打开 PowerShell 7。

```powershell
./Get-JLinkWatchData.ps1 -Query status
./Get-JLinkWatchData.ps1 -Query variables
```

先检查采样状态，再读取变量。若地址或值异常，首先确认符号文件与目标固件来自同一次构建。复位和下载会改变设备状态，请先确认目标工程与硬件。

本地接口使用运行时令牌。请勿共享 `endpoint.json`，也不要将接口转发到公网。

## 从源码构建

`symbols.py` 解析符号，`reader.py` 访问探针，`svd.py` 解析寄存器，`data_service.py` 提供历史数据与本地 API。

以下命令使用 Windows x64、Python 3.14 和 PowerShell 7。在项目根目录执行，关闭程序后继续打包。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py
python -m pip install pyinstaller==6.22.3
python build_app.py
```

输出位于 `dist/JLinkWatch/`。`test_app.py` 需要将 `JW_TEST_ELF` 指向自备的测试 ELF，含超过 100 个变量、`rx_write`、`rx_read`、5 元素数组 `samples` 和至少 5 个字段的结构体 `packet`。默认不传 `--hardware` 或 `--reset`。

## 相关工具

- [CANStudio](https://github.com/yuany3566-oss/CANStudio) — Windows CAN 总线调试工具，支持 Ginkgo、虚拟总线、报文记录与命令行自动化
- [BLEStudio](https://github.com/yuany3566-oss/BLEStudio) — Windows 低功耗蓝牙调试工具，支持 GATT 浏览、通知订阅、数据收发与周期任务

## 依赖与许可

桌面端使用 [PySide6 / Qt](https://www.qt.io/licensing/open-source-lgpl-obligations) 动态库，相关源码可在 [Qt 源码归档](https://download.qt.io/archive/qt/) 按版本获取。第三方组件沿用各自的许可。项目当前未另行指定开源许可证。
