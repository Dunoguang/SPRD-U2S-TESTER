# SPRD-U2S-TESTER · Linux TUI

在 Linux 终端启动。需要 Python 3.9 或更新版本、curses 和 `libusb-1.0.so.0`。FDL2 使用 [spreadtrum_flash](https://github.com/TomKing062/spreadtrum_flash) 的 `spd_dump`。

```sh
./tester --check
./tester --demo
./tester
```

`--check` 查看依赖和 USB 枚举。`--demo` 用模拟设备打开四个页面，可在 FDL2 输入 `reset` 观察日志切换，再到 Shell 输入 `exit` 观察返回 FDL2。

## 连接 VP19

| 参数 | 启动方式 |
| --- | --- |
| `--mode auto` | 有展锐端口时先检查 U2S 就绪包，下载端口走直连。暂未枚举时等待 USB，出现后尝试接入 U2S 或 Kick。默认采用此模式。 |
| `--mode direct` | 等待 USB，检测不到 U2S 就绪包时直连 FDL2。 |
| `--mode kick` | 等待 USB，检测不到 U2S 就绪包时通过 Kick 进入 FDL2。 |
| `--mode u2s` | 等待 U2S 端口并采集日志。 |

VP19 的 FDL 文件 `1` 和 `2` 默认取自 `~/github/spreadtrum_flash/`。可用 `--tool-dir` 或 `SPRD_U2S_TOOL_DIR` 指定 FDL 目录。在工具目录或 `PATH` 中查找 `spd_dump`，也可以用 `--spd-dump` 指定可执行文件。出现 `FDL2 >` 后可输入命令。带空格的路径用英文双引号括起。设备工具要求确认时，从同一命令栏手动应答。

TESTER 自动建立和恢复 FDL2 连接。顶部状态栏显示连接倒计时和重试次数，FDL2 输出保留失败原因。设备已识别时，连接失败后等原 USB 实例消失再 Kick。同一插口换了设备地址也视为重枚举。已进入 FDL2 后掉线也会自动重连，每条刷写命令由用户提交。

FDL2 页等待连接时，TESTER 会先监听 `bcdDevice=2416` 端口。检测到 `U2SSHELLREADY` 或旧版 init 的就绪响应，就在同一个 USB 连接上认证并打开 Shell。等待旧 U2S 端口重枚举期间也会监听就绪包。由 Shell 的 `exit` 或手动重启触发的回刷机流程会在重枚举后直接 Kick。

日志采集使用 `1782:4d00`、`bcdDevice=2416`、接口 0、DTR 值 1 和 bulk IN `0x85`。认证和控制请求通过同一连接的 bulk OUT `0x06` 发送。[uboot-usblog 日志读取器](https://github.com/Dunoguang/uboot-usblog/blob/main/tools/usb_reader.py)

TESTER 优先使用已有的 `/dev/bus/usb` 节点。以 root 运行时，会在设备重枚举后按需补建缺失的目标节点。也可用 `--create-usb-nodes` 显式开启，需要环境允许 `mknod` 和 USB 设备访问。

## 手机终端操作

界面可在 28 列 × 12 行及以上使用。支持鼠标上报的终端可直接轻点顶部标签和屏幕按钮。「FDL2」「日志」和「Shell」页支持滚轮，每格滚动 3 行，输入命令时也可翻阅输出。

| 操作 | 按键或点击 |
| --- | --- |
| 切换 FDL2、日志、摇篮、Shell | `←` / `→` 或点顶部标签。输入命令时可用 `Alt+←` / `Alt+→` 切页。 |
| 输入和发送命令 | 按 `/` 或点命令栏进入输入，再按 Enter 或点「发送」。`Esc` 回到导航，保留草稿。 |
| 摇篮开关和手动重启 | 点「自动摇晃」或「手动重启」，也可用 `↑` / `↓` 选择后按 Enter。摇篮在线时可重启。 |
| 翻阅输出 | `PgUp` / `PgDn` 或点「上翻」/「下翻」。导航时 `↑` / `↓` 滚一行，`Home` / `End` 到最早或最新。终端上报的 `Ctrl+Alt+PgDn` 也可向下翻。 |
| 退出 | 点底部「退出」，或在导航时按 `Esc` 再按 Enter。 |

命令输入时 `/` 和 `-` 正常输入。`←` / `→` 和 `Home` / `End` 移动光标，`↑` / `↓` 调出命令历史。桌面终端可继续使用 `Tab`、`F1`–`F4` 和 `F10`。

FDL2 的 `reset` 或 `reboot` 成功退出 `spd_dump` 后自动开始采集日志。每次连接首次确认 U2S Shell 就绪时自动打开 Shell 页。单独输入 `exit` 时，新版 init 确认 Shell 结束后自行重启。旧版由 TESTER 请求重启。TESTER 在 USB 断开后 Kick 回 FDL2。

新版 init 在 Arch 的 U2S Shell 服务启动后主动发送 `U2S/1 00000000 READY U2SSHELLREADY,CRADLE_PARALLEL,INIT_EXIT,FILE_V2,FILE_CHUNK_65535`，空闲时每秒补发。TESTER 从就绪包识别固件能力，确认链路并认证后打开 Shell。旧固件仍用 `PONG` 和能力查询来识别。

自动续期默认开启，可用 `--no-auto-pet` 关闭。配置设备现有密钥后可使用摇篮和 Shell，路径由 `--u2s-key` 或 `SPRD_U2S_KEY` 指定，默认查找 `${XDG_CONFIG_HOME:-~/.config}/sprd-u2s-tester/u2s-control.key`。

新版 VP19 Arch 镜像用 `EXEC cradlectl pet` 启动和续期 30 秒摇篮看门狗。TESTER 每 5 秒发送一次续期，可以与同一个 U2S Shell PTY 并行。`cd`、环境变量和其他 Shell 状态可跨命令保留，切换标签页时会话继续运行。旧版固件若需要占用 Shell 的通道来续期，TESTER 会采用短会话。

每次连接的原始 USB 数据保存在 `${XDG_STATE_HOME:-~/.local/state}/sprd-u2s-tester/logs/`，也可用 `--archive-dir` 指定。日志页会过滤控制响应，存档保留原始数据。

## U2S 文件传输

在 Shell 页使用下面的命令，也可以点「发送」。省略第二个路径时沿用文件名。

```text
:put "/root/my file.bin" remote.bin
:get remote.bin "/root/received file.bin"
```

设备端目录为 `/run/u2s-test`。单个文件最大 32 MiB，上传文件权限为 `0600`。传输过程中可以继续执行 Shell 命令，页面会显示已经确认的字节数。上传或下载中断后，在重新连上 U2S 时再次提交同一条命令即可续传。手表重启会清空设备端的临时文件。

当 init 通告 `FILE_CHUNK_65535` 时，TESTER 会协商每包最多 65,535 字节原始数据，每包确认一次。早期的 `FILE_V2` 继续使用 768 字节数据包和 12 KiB 确认窗口。

文件按块和整文件进行 CRC32 校验，校验通过后通过原子操作创建目标文件。目标路径需空缺。重复上传时，大小和校验值相同的同名文件会直接确认完成。
