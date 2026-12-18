# SPRD-U2S-TESTER

用于展锐手表开发的 U2S 工具，集成启动日志、FDL2、摇篮续期和设备 Shell。

| 目录 | 用途 |
| --- | --- |
| [tui](tui/) | Linux curses 终端版，支持触屏点击、日志滚动、会话复用和文件传输 |
| [gui](gui/) | Windows Tk 桌面版，使用 SPRDClientCore 和 SPRD COM 口 |
| [init](init/) | VP19 Arch Recovery 的 ARM64 Init，提供就绪包、认证 Shell 和文件传输 |
| [cradle](cradle/) | Linux 摇篮看门狗驱动和 VP19 配置片段 |

## 启动 TESTER

Linux 需要 Python、curses 和 libusb。使用 FDL2 时，指定已准备好的 FDL 目录及 spd_dump 路径。

~~~sh
./tui/tester --demo
./tui/tester --tool-dir /path/to/fdl --spd-dump /path/to/spd_dump
~~~

Windows x64 请下载便携包，安装设备所需的展锐串口驱动，把匹配设备的 FDL 文件 `1`、`2` 放在 `Start.cmd` 同目录后启动。 [Windows 下载](https://github.com/Dunoguang/SPRD-U2S-TESTER/releases) · [GUI 使用说明](gui/README.md)

主机通过 `SPRD_U2S_KEY` 或 `--u2s-key` 读取设备对应的控制密钥。当前 Init 提供认证后的持久 Shell，Linux TUI 支持 `:put` 和 `:get`。Windows GUI 沿用短会话。

## 构建设备端 Init

~~~sh
mkdir -p out
aarch64-linux-gnu-gcc -O2 -static -DARCH_ROOTFS_PROBE -DARCH_BOOT_SYSTEMD init/u2s-init.c init/arch-rootfs.c -o out/init
~~~

将 `out/init` 安装为 VP19 Recovery ramdisk 的 `/init`，并在 ramdisk 的 `/etc/u2s-control.key` 配置同一把密钥。密钥是 16 至 128 字节随机数据的 Base64 文本，文件属于 root，权限为 `0600`。

内核需启用 `cradle/vp19-u2s.config`，设备树启动参数需保留 `keep_bootcon`，U-Boot 需在跳转时保持 USB 连接。具体的设备树和 Recovery 镜像打包方式见 [VP19 内核文档](https://github.com/Dunoguang/dw99_mainline_test/blob/f81f58b581c50bd660904684562913d1decff333/tools/vp19/README.md)。

摇篮驱动在 `/dev/cradle` 接受 `arm` 和 `pet`。Init 处理认证后的续期请求，每次续期将超时延至 30 秒后。Shell 退出由新版 Init 提交重启，手动重启由 TESTER 发起。

## 许可证

本项目采用 MIT。SPRDClientCore 适用 GPL-3.0，spd_dump 上游适用 Unlicense，摇篮内核驱动适用 GPL-2.0-only。 [MIT 许可证](LICENSE) · [第三方组件声明](THIRD_PARTY_NOTICES.md)
