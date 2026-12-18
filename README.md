# JlinkWatch

通过 J-Link 观察嵌入式变量、波形、内存与外设寄存器，支持 Keil 联动。

[![Windows](https://img.shields.io/badge/Windows-x64-0078D4)](https://github.com/yuany3566-oss/JlinkWatch/releases/latest) ![Python](https://img.shields.io/badge/Python-3.14-3949ab) [![Release](https://img.shields.io/github/v/release/yuany3566-oss/JlinkWatch)](https://github.com/yuany3566-oss/JlinkWatch/releases/latest)

**[下载 Windows 版](https://github.com/yuany3566-oss/JlinkWatch/releases/latest/download/JlinkWatch-win-x64.zip)** · [版本记录](https://github.com/yuany3566-oss/JlinkWatch/releases) · [反馈问题](https://github.com/yuany3566-oss/JlinkWatch/issues) · [参与开发](CONTRIBUTING.md)

## Agent API 快速上手

**通过本机 HTTP API，Codex、Claude Code 等可执行本地命令的 Agent 可以直接控制 JlinkWatch**，支持变量采样、历史曲线数据、内存读取和 Keil 编译下载。桌面端负责设备通信，Agent 用 HTTP 请求执行操作并读取 JSON 结果。普通脚本也可使用同一接口。

1. 下载并完整解压 Windows 发布包，运行 `JLinkWatch.exe`，保持桌面端开启。首次配置见[安装](#安装)。
2. 让 Agent 在解压目录中打开 PowerShell 7。仅查询服务状态无需先操作硬件。
3. 复制下面的提示词给本机 Agent，或直接运行后面的命令。

> 按本仓库 README 的 Agent API 鉴权示例操作，只访问本机回环地址，不输出令牌。请检查 JLinkWatch 的采样状态，列出已监控变量。选择一个有数据的数值变量，取最近的历史样本并报告最小值、最大值和样本数。不要复位、编译或下载。

### 连接与鉴权

启动后读取与 `JLinkWatch.exe` 同目录的 `endpoint.json`。使用文件中的 `baseUrl`，把 `token` 放入 `X-JLinkWatch-Token` 请求头。重启后重新读取，避免沿用旧端口或令牌。

```powershell
$file = Join-Path $PWD 'endpoint.json'
$ep = Get-Content -LiteralPath $file -Raw | ConvertFrom-Json
$base = $ep.baseUrl
if ($base -notmatch '^http://127\.0\.0\.1:[0-9]+$') { throw '请检查本机服务地址' }
$api = @{
    Headers = @{ 'X-JLinkWatch-Token' = $ep.token }
    NoProxy = $true
    TimeoutSec = 50
    ErrorAction = 'Stop'
}
$status = Invoke-RestMethod @api -Uri "$base/api/status"
$status | ConvertTo-Json -Depth 8
```

先核对文件里的 `pid` 与正在运行的进程，再看 `state`、`history_rows` 和 `keil`。能读到状态说明本地 API 可用，硬件连接还需单独确认。

找不到文件时先检查桌面端是否已启动、当前 Windows 用户和目录是否正确。遇到 401 或连接失败时重新运行上面的鉴权代码。请勿将 `endpoint.json`、令牌或完整请求头贴进聊天、日志或 Issue。

## 安装

下载 `JlinkWatch-win-x64.zip`，GitHub 自动生成的 Source code 压缩包仅供源码开发。解压到可写目录，运行 `JLinkWatch.exe`。安装 SEGGER J-Link 软件，选择本机的 `JLink_x64.dll`。Keil 仅在使用工程编译与下载时需要。

可用 PowerShell 执行 `Get-FileHash .\JlinkWatch-win-x64.zip -Algorithm SHA256`，与同一版本的 `SHA256SUMS.txt` 核对。

## 第一次使用

1. 选择与板上固件一致且保留 DWARF 调试信息的 ELF 或 AXF 文件。核对实际芯片型号，界面默认值 `GD32F303VG` 仅作示例。
2. 添加变量，展开数组或结构体，勾选要绘图的条目。连接探针后启动采样，按需要调整采样间隔。
3. 查看寄存器时使用 **SVD…** 导入对应芯片的 CMSIS-SVD 文件。固件、厂商 DLL 和 SVD 需自行提供。

## Agent API 实战：读取变量并跟踪 Keil 任务

先在桌面端加载对应的 ELF 或 AXF，添加变量并启动采样。以下示例沿用前面的 `$api`，仅读取当前变量和历史数据。

```powershell
Invoke-RestMethod @api -Uri "$base/api/variables"
$name = Read-Host '输入上一步列出的变量名'
$key = [Uri]::EscapeDataString($name)
Invoke-RestMethod @api -Uri "$base/api/history?variable=$key&limit=100&after_id=0"
```

`samples` 按 ID 升序返回。示例读取当前保留的前 100 个样本，下一页将 `after_id` 设为响应中的 `next_after_id`，直到返回空数组。

| 操作 | HTTP 请求 | 参数与结果 |
| --- | --- | --- |
| 修改观察列表 | `POST /api/watch/add`、`POST /api/watch/remove` | `{"name":"counter"}`，替换为工程中的变量名 |
| 控制采样 | `POST /api/start`、`POST /api/stop` | 回查 `GET /api/status` 确认状态 |
| 读取内存 | `GET /api/memory?symbol=counter&length=4&offset=0` | 也可用 `address=0x20000000` 替代 `symbol`，二选一，仅访问已确认可读的地址 |
| 查看 Keil | `GET /api/keil` | 核对工程、目标、固件与当前任务 |
| 提交作业 | `POST /api/compile`、`POST /api/download` | 返回 `202` 和 `job_id` 后按 ID 查询 |
| 查询作业 | `GET /api/keil?job_id=ID` | 查看 `job.state`、`job.success` 和日志，详见 [服务实现](data_service.py) |

**以下示例会执行一次编译，不会下载。** 先核对 `GET /api/status` 中的 `keil.available`、`project`、`target` 和 `firmware`。确认选择正确且无其他作业运行后，再执行。

```powershell
$ticket = Invoke-RestMethod @api -Method Post -Uri "$base/api/compile"
$id = $ticket.job_id
if (!$id) { throw '未取得作业 ID，请先查看 Keil 状态' }
Write-Host "作业 ID $id"
$deadline = (Get-Date).AddMinutes(5)
do {
    Start-Sleep -Seconds 2
    $job = (Invoke-RestMethod @api -Uri "$base/api/keil?job_id=$id").job
    if ($job.state -in 'completed','failed','unconfirmed') { break }
} while ((Get-Date) -lt $deadline)
$job | Select-Object state,success,errors,warnings,log_tail
```

只有 `success=true` 且 `errors=0` 才能继续考虑下载。下载和 `POST /api/reset` 都会改变目标设备状态，需单独授权。下载用新返回的 `job_id` 查询，核对 `success`、`verified` 和日志中的 `Verify OK`。遇到 `unconfirmed` 或超时，用原 ID 继续核查，切勿直接重发。

## 随包命令行示例

启动桌面端后，在解压目录打开 PowerShell 7。

```powershell
./Get-JLinkWatchData.ps1 -Query status
./Get-JLinkWatchData.ps1 -Query variables
```

先检查采样状态，再读取变量。若地址或值异常，首先确认符号文件与目标固件来自同一次构建。复位和下载会改变设备状态，请先确认目标工程与硬件。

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
