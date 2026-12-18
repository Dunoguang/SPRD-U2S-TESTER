# SPRD-U2S-TESTER

从 Release 下载 Windows x64 便携包，解压至可写目录。便携包自带 Python、Tcl/Tk、.NET 8 和 SPRDClientCore。请先安装设备供应商提供的 SPRD U2S Diag 串口驱动，将匹配设备的 FDL 文件 `1`、`2` 放到 `Start.cmd` 同目录。双击 `Start.cmd` 即可启动，迁移时复制整个解压目录。启动时会立即接管 USB 会话，先退出其他正在使用这台设备的程序。 [Windows 下载](https://github.com/Dunoguang/SPRD-U2S-TESTER/releases)

使用源码目录时，可以运行 `py .\main.py --tool-dir "C:\path\to\tools"`。需要带 Tk 的 Python 和能够运行 SPRDClientCore 的 .NET 8。

可用 `--tool-dir` 或 `SPRD_U2S_TOOL_DIR` 指定其他工具目录。该目录有完整的 `usb_log_reader.py`、`u2s_serial.py`、`u2s_host.py` 时优先使用它们，否则使用随 GUI 提供的一套。U2S 密钥优先取 `--u2s-key`，其次取 `SPRD_U2S_KEY`、工具目录中的 `private\u2s-control.key` 和 `%LOCALAPPDATA%\SPRD4\u2s-control.key`。`private` 可用于保存本机设备密钥，对外分享目录前请移除该子目录。

- 启动时，有 SPRD U2S 端口就尝试直连，使用 `SPRDClientCore.exe --timeout 90 fdl 1 0x5000 fdl 2 0x9efffe00`；没有端口就使用 `SPRDClientCore.exe --timeout 10 --kick fdl 1 0x5000 fdl 2 0x9efffe00`。U2S 日志读取收到 `995` 时，关闭旧句柄并直接使用 kick，即使同名 COM 口已经出现。
- FDL2 命令支持中文路径。路径含空格时，用英文双引号括住完整路径。测试器会核对完整回显，匹配后才按回车。
- 在 FDL2 页输入 `reset`，核对回显并提交后，测试器在客户端的退出提示中自动回车，然后打开日志页。原始数据保存在工具目录的 `kick-logs\tester` 下。
- 摇篮收到 `cradlectl pet` 成功响应后显示在线；自动续期默认开启，间隔 5 秒。“立即重启”发送经认证的 U2S `REBOOT` 并等待确认。普通的 U2S `PONG` 不算续期。
- 设备提供已认证的 U2S Shell 时，测试器确认空提示符后自动按一次回车，再显示设备返回的提示符并进入 Shell 页。命令完整回显匹配后才提交。当前 U2S 固件一次只能执行一项操作，因此每条 Shell 命令使用一个短会话，结束后把通道交还给摇篮。跨命令的 `cd`、临时变量和交互式程序不会保留；需要在同一条命令中组合操作。
- 在 U2S Shell 输入单独一条 `exit`，设备确认 Shell 已退出后，测试器发送经认证的普通 U2S `REBOOT`，待 USB 断开后走 kick 并返回 FDL2 页。这个流程无需摇篮在线；摇篮驱动的续期与 panic 仍各自独立。

自动化可直接从 Python 导入 `session.TesterSession`；无需运行 Tk。`emit(kind, **data)` 会从后台线程发出事件，建议放入队列。`start()`、`send_fdl()`、`send_shell()`、`set_auto_pet()`、`reboot()` 和 `stop()` 使用与界面相同的设备流程。`flash_command` 表示命令已核对并提交；摇篮是否真正续期以 `cradle_pet` 为准。不要启动第二个读取同一 COM 口的工具。

终端也可用 `.\Start.cmd --stdio` 启动同一套流程。每行输入一个 JSON 对象，例如 `{"id":1,"action":"phase"}` 查询状态、`{"id":2,"action":"fdl","command":"reset"}` 提交 FDL2 命令。其他操作为 `shell`（带 `command`）、`auto_pet`（带布尔值 `enabled`）、`reboot` 和 `stop`。输出每行一个 JSON 事件；`request.accepted` 只表示已受理，提交与设备响应看后续事件。
