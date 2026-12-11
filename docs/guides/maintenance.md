# 安装、备份与维护

Terrarium Tavern 在本机运行，提供 Windows PowerShell 和 Linux Bash 脚本。运行数据默认位于 `data/`；自定义目录时，备份、恢复和启动应使用同一路径。

## 安装与启动

两端均需 Git 和系统 Edge/Chrome 稳定版。Windows 还需可运行的 `python` 和 pip；Linux 可用 uv，或带 venv 和 pip 的 Python 3。即使从源码 ZIP 安装也需要 Git。在源码根目录运行以下命令。

**Windows（PowerShell）**

```powershell
.\setup.ps1 -Proxy ''
.\点击开始.cmd
```

`-Proxy ''` 表示直连下载；使用代理时改为 `-Proxy '<完整的 HTTP(S) 代理地址>'`；省略 `-Proxy` 则沿用调用环境中的代理（与 Linux 脚本一致）。安装代理和应用内的代理设置分别生效。

**Linux（Bash）**

```bash
./setup.sh
./start.sh
```

Linux 安装沿用环境代理，也可通过 `--proxy '<完整的 HTTP(S) 代理地址>'` 指定，或用 `--proxy ''` 选择直连。已有 uv 时直接使用，否则通过 Python 在 `.cache/uv/` 中准备 uv。浏览器及其系统依赖需通过浏览器官方安装包准备。

安装脚本准备 Python 3.13、锁定依赖和固定版本的 Node.js（含 npm），构建前端并检查系统浏览器。

- 长期使用的工具链位于 `desktop-dev/`，不要当作临时缓存清理。
- 已有系统 Node.js 22+ 时可加 `-SkipNodeDownload` 或 `--skip-node-download`；启动、构建和开发脚本优先使用已准备的内置 Node。
- 已有 `.venv` 对 `.cache/python` 的引用不会自动搬迁；重建环境的方法见[桌面开发](../development/desktop.md)。

Windows 双击 `点击开始.cmd` 后，服务就绪时会在系统默认浏览器中打开首页。使用 `.\点击开始.cmd -Port 8001` 时，页面也会使用指定端口。直接运行 `.\start.ps1` 或 `./start.sh` 时，可手动访问 [http://127.0.0.1:51273](http://127.0.0.1:51273)。

**便携包**已附带 Python、锁定依赖（含 Playwright 自带的 Node 驱动）和界面，使用系统的 Edge/Chrome 稳定版。准备好浏览器后，解压并运行 `点击开始.cmd` / `start.ps1` 或 `./start.sh` 即可，无需运行源码安装脚本。基础包不含 CUDA 检索依赖或模型权重。Windows 包使用 embeddable Python，Linux 包要求 glibc x64。构建、系统要求和验证见[便携包说明](../development/desktop.md#便携包)。

从 [GitHub 发布页](https://github.com/illuminatedworm/terrarium-tavern/releases) 选择带安装包的版本。文件名以 `-windows-x64.zip` 结尾的是 Windows 基础包，带 `-android-arm64-build` 的 `.apk` 是 Android 安装包。同名 `.sha256` 用于校验下载完整性。GitHub 自动生成的 Source code 归档需要按源码安装步骤准备环境。Linux 可按源码安装。

Android APK 使用 debug 签名，要求 Android 9+、ARM64 和 4 KiB 内存页，不支持 16 KiB 内存页设备。同签名可保留数据覆盖安装；更新前先导出备份，不要为处理签名冲突直接卸载旧应用。模型权重需单独导入，详见[Android 开发与设备范围](../development/android.md)。

**浏览器选择**：Windows 默认优先 Edge、其次 Chrome，Linux 优先 Chrome、其次 Edge，启动时输出实际路径。可用 `TAVERN_BROWSER=msedge` 或 `TAVERN_BROWSER=chrome` 明确指定，`auto` 恢复默认。缺少所选浏览器时安装和启动都会报错，WebView2 Runtime 不能代替。设置方法见[系统浏览器](../development/desktop.md#系统浏览器)。

**受控桌面窗口**（`-Desktop` / `--desktop`，可选）：

- 在每个文档执行脚本前额外禁用 WebRTC；外部链接在系统浏览器中打开。
- 关闭窗口会取消尚未完成的任务、等待回滚并停止后端。
- 使用所选数据目录下的 `desktop-profile/` 保存独立的浏览器资料和阅读布局，不读取系统浏览器的资料目录。阅读布局可通过设置数据包导出导入；CLI 完整备份不包含该目录。
- 切换浏览器或回退其版本前，先导出阅读布局并备份该目录。浏览器启动失败不会导致资料被清除。

| 操作 | Windows | Linux |
|---|---|---|
| 停止服务 | `.\stop.ps1` | `./stop.sh` |
| 打开受控桌面窗口 | `.\start.ps1 -Desktop` | `./start.sh --desktop` |
| 使用其他端口 | `.\start.ps1 -Port 8001` | `./start.sh --port 8001` |
| 停止指定端口 | `.\stop.ps1 -Port 8001` | `./stop.sh --port 8001` |
| 指定数据目录 | `.\start.ps1 -Data 'D:\MyStories'` | `./start.sh --data '/path/to/My Stories'` |

默认关键词与 BM25 检索可在 CPU 上运行。使用本地向量检索或重排时，安装命令加 `-LocalRetrieval`（Windows）或 `--local-retrieval`（Linux），再在设置中下载、预热模型。这项功能需要支持 CUDA 的 NVIDIA GPU，见[检索指南](retrieval.md#本地模型与索引)。

桌面版首次检索含假名的文本时会下载[日文词典](retrieval.md#日文词典)，离线使用可提前导入。模型 API、本地资源和角色资源下载的代理在「设置 → 通用 → 联网与代理」分别配置，见[设置指南](settings.md#联网与本地资源)。

## 版本选择

当前源码版本为 **v0.9.5（实验阶段）**，Windows、Linux 与 Android 共用版本标签。需要固定源码版本时可检出 `v0.9.5`，或从仓库标签页下载对应源码，再运行当前系统的安装脚本。`main` 和 `linux` 是开发分支，后续提交可能超出已标记版本。

[版本记录](../changelog.md)列出历史标签及兼容说明。`v0.1.0`、`v0.2.0` 尚无 Linux Bash 安装脚本；Linux 支持从 `v0.3.0` 开始。标签用于固定源码，不代表已提供二进制安装包。

## 备份、升级与回退

完成或停止故事生成、参谋 agent 和制卡 agent 任务后，创建完整备份：

```powershell
.venv/Scripts/python.exe -m tavern --data data --backup backups/story.zip
```

上述命令适用于 Windows 源码安装。Linux 源码安装使用 `.venv/bin/python`，Windows 便携包使用 `.\runtime\python\python.exe`，Linux 便携包使用 `./runtime/python/bin/python3`。请在程序目录运行，将 `--data` 指向实际数据目录，每次备份使用新文件名。下文恢复命令使用同一解释器。

备份包含数据库、角色资源、已缓存依赖和运行文件，包括剧情、API 密钥、编辑草稿、撤销记录和参谋咨询，应作为私有数据保存。模型权重单独管理；SIWC 登录凭据绑定当前安装，恢复或换机后重新连接账号。

CLI 在恢复时才检查 ZIP 的容量。包括备份清单在内，所有条目的展开大小合计最多 4 GiB，条目数最多 100,000。超过任一上限时，请在升级前停止酒馆服务，完整复制实际数据目录并保留这份副本供回退。

恢复 ZIP 时指定新的空目录，程序核验清单与哈希后写入。

```powershell
.venv/Scripts/python.exe -m tavern --data restored-data --restore backups/story.zip
.\start.ps1 -Data restored-data
```

Linux 使用 `./start.sh --data restored-data` 启动恢复的数据。

升级步骤：

1. 保留升级前的完整备份。
2. 将新版放入新的程序目录。源码安装需重新运行安装脚本，便携包解压后即可启动。
3. 用 `-Data` 或 `--data` 指向原数据目录并启动。

从 **v0.8.0 之前的源码版**升级时，先停止旧服务。安装脚本会按 `.python-version` 准备 Python 3.13 并重建不兼容的环境，可能需要下载较大依赖。使用本地向量检索或重排时仍需加 `-LocalRetrieval` 或 `--local-retrieval`，数据目录中已有的模型权重可继续使用。

程序在写入前核对数据格式，需要迁移时会先生成 `before-upgrade-schema<旧版本>-settings<旧版本>-*.sqlite3` 数据库备份。**回退时用旧版程序将升级前的 ZIP 恢复到空目录，或用旧版启动升级前保留的数据目录副本。** 各格式版本和逐版变化见[数据库与设置迁移](../reference/settings-api.md#数据库与设置迁移)。

参谋 agent 上下文升级会保留已明确选择的独立模型、咨询记录和待续进度，移除近期剧情轮数。旧设置为 0 的故事也从下一次新咨询开始带入当前已提交窗口。

升级到 schema 43 时，尚未完成的旧咨询沿用原来的剧情轮数和世界书编号，直到这次咨询结束。此前设为 0 的任务续接时仍不自动带入近期剧情。若曾用 schema 41 或 42 打开这些旧任务，请保留更早的升级前数据库备份。程序只从匹配同一任务的备份补回原范围和消息映射。原范围无法核实时，面板会提示并关闭本次近期剧情自动带入。原配置校验失败时，任务不会发送。

- **旧剧情无法转换**时，可用对应旧版和升级前备份回看。导入个人数据包时，预览会列出跳过的故事，同包中可读取的资料仍可导入。早于整轮重试的旧库若提示手工处理，可用旧版导出资料，或按下文清空剧情。
- **恢复旧任务**后，已完成工具及其脚本效果保留。升级前中断的上下文整理需按界面提示重新发起；导入的资料调查保持暂停，恢复前可核对文件和联网权限。
- **迁移参考文件和媒体**时，CLI 完整备份包含导入的参考文件全文。导出个人数据包时可选择携带参考文件，所选故事的配音和插图随包保存。WAV 音频可能使数据包超过容量限制，导出会报错。导入的未完成媒体任务标为中断，重试前请确认原请求的计费情况。

需要清空剧情对话并保留现有资料时，先停止酒馆服务。Windows 默认数据目录可双击根目录的 `clear-conversations.cmd`，按提示输入 `y`；自定义目录必须传入与启动时一致的路径：

```powershell
.\clear-conversations.cmd --data 'D:\MyStories'
```

Linux 使用 `.venv/bin/python clear-conversations.py --data '/path/to/My Stories'`。加 `--dry-run` 只预览，加 `--yes` 跳过交互确认。脚本不绑定某个版本，会删除所选目录的**全部剧情对话**，包括当前版本的对话、分支、未完成和待审核回合；角色卡、用户角色、世界书库（含角色卡的新建对话默认项）、设置、制卡资料与仍被引用的资源保留。

脚本在完整副本中复用程序的升级与删除入口，并清理关联检索缓存和请求调试日志；校验成功后才替换原目录。复制需要足够容纳原数据目录的空闲磁盘空间。完整原目录保存在脚本显示的备份路径下的 `original/` 中，包含剧情、密钥和资源。完成后可按原方式启动；需要回退时，先停止服务，将当前数据目录另行改名，再把 `original/` 移回原数据路径，并使用兼容旧版打开旧剧情。无法识别、升级或完整清理的格式会报错，原数据保留。

## 清理与资源保留

在“设置 → 通用 → 数据与存储”查看占用和清理预览。修改限额后，等待保存成功再刷新预览。

| 数据 | 默认保留方式 |
|---|---|
| 详细工作日志 | 最近 14 天、上限 512 MiB；运行中、待审核及可重试失败回合受保护 |
| 剧情、分支、快照 | 随会话持续保存 |
| 上下文与工具轨迹 | 随所属会话或编辑工作区保存 |
| 模型逐次用量与上下文实测快照 | 随所属会话或工作区保存；详细日志清理保留累计缓存命中率所需记录及上下文实测快照 |
| 检索索引 | 上限 256 MiB；先清无引用旧集合，再淘汰可重建缓存 |
| 模型权重 | 在本地模型设置中手动管理 |
| 编辑草稿与撤销历史 | 随制卡对话保存 |

日志清理将详细请求和过程压缩为紧凑活动记录。受保护内容可能使实际占用暂时高于限额；手动清理可在空闲时收缩数据库文件。参谋 agent 和制卡 agent 运行期间需要先完成或停止任务。

角色资源由角色卡、故事副本和编辑草稿共同引用。删除对象时，仅回收失去全部引用的资源；删除会话会一并清除其正文、回合、工具轨迹及独占索引。

## 常见问题

| 现象 | 检查与操作 |
|---|---|
| 找不到 Python、npm 或 Git | 安装前置工具后重新打开终端 |
| 下载失败 | 检查安装代理和目标站点连接 |
| 启动提示未构建 | 执行 `.\build.ps1` 或 `./build.sh` |
| 端口占用 | 停止旧服务，或指定其他端口 |
| 剧情模型无法继续 | 检查工具开关、调用额度和交接笔记，见[失败恢复](story.md#失败恢复与排查) |
| 请求超出上下文窗口 | 查看[接口实测与完整预览](token-counting.md#查看实测与完整预览) |
| 世界书未注入或本地模型不可用 | 按[检索排查顺序](retrieval.md#排查未命中与误注入)检查 |
| 详细事件已过期 | 查看紧凑活动记录和已保存剧情 |

开发启动与测试命令见[开发验证与发行](../development/validation.md)。
