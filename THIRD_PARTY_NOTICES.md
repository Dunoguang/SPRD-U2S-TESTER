# 第三方组件与许可证

- **SPRD-U2S-TESTER** 的原创代码采用 [MIT](LICENSE)。内核摇篮驱动依据文件内的 `GPL-2.0-only` 声明发布，许可证见 [cradle/COPYING](https://github.com/Dunoguang/SPRD-U2S-TESTER/blob/main/cradle/COPYING)。
- **SPRDClientCore** 由 Windows GUI 作为独立进程调用，采用 [GPL-3.0](licenses/SPRDClientCore-GPL-3.0.txt)。Windows 包使用 YC-nw 的 `363693bf984c46d6fd186a86c4c3d426a2c95a72`，同一 Release 提供对应的源码压缩包。 [上游对应提交](https://github.com/YC-nw/SPRDClientCore/tree/363693bf984c46d6fd186a86c4c3d426a2c95a72)
- **spd_dump** 是 Linux TUI 调用的独立程序。ilyakurdyukov 的上游采用 [Unlicense](licenses/spd_dump-Unlicense.txt)。使用其他发行版本时请查阅其许可证。 [上游源码](https://github.com/ilyakurdyukov/spreadtrum_flash)
- **Python、Tcl/Tk 和 Microsoft .NET** 随 Windows 包提供。各组件的许可证及第三方声明随运行库保存在 `runtime` 目录。使用和再分发 Microsoft .NET 运行库适用随附的 Microsoft .NET Library 条款。
- **System.IO.Ports、System.Management 和 System.CodeDom** 是 SPRDClientCore 使用的 .NET 库包，采用 MIT。 [上游许可证](https://github.com/dotnet/runtime/blob/main/LICENSE.TXT)
