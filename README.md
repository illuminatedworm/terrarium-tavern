<div align="center">

# Terrarium Tavern

**本地优先的长篇角色扮演应用**

在有限的上下文里，让设定与故事保持连续。

[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20%7C%20Linux-0078D4?style=flat-square)](#快速开始)
[![Python](https://img.shields.io/badge/Python-3.13-3776AB?style=flat-square&logo=python&logoColor=white)](pyproject.toml)
[![Node.js](https://img.shields.io/badge/Node.js-22%2B-5FA04E?style=flat-square&logo=nodedotjs&logoColor=white)](package.json)
[![Vue](https://img.shields.io/badge/Vue-3-4FC08D?style=flat-square&logo=vuedotjs&logoColor=white)](web)
[![FastAPI](https://img.shields.io/badge/FastAPI-SQLite-009688?style=flat-square&logo=fastapi&logoColor=white)](src/tavern)
[![License](https://img.shields.io/badge/license-Non--Commercial%201.1-8A2BE2?style=flat-square)](LICENSE/PROJECT_LICENSE.md)
[![Version](https://img.shields.io/badge/version-0.9.5-4C8C72?style=flat-square)](docs/changelog.md)
[![Status](https://img.shields.io/badge/status-experimental-F59E0B?style=flat-square)](#当前局限)

[快速开始](#快速开始) · [上手指南](#上手指南) · [文档导航](docs/README.md)

</div>

<br>

<details>
<summary><b>查看角色卡编辑界面</b></summary>
<br>
<p align="center">
  <img src="docs/images/card-editor.jpg" alt="Terrarium Tavern 角色卡编辑界面：林间的角色设定" width="100%">
</p>
<p align="center"><sub>角色设定、开场、世界书和脚本在同一编辑页中管理</sub></p>
</details>

<details>
<summary><b>查看制卡 agent 工作区</b></summary>
<br>
<p align="center">
  <img src="docs/images/card-authoring.jpg" alt="Terrarium Tavern 制卡对话界面：引用林间角色卡，准备制卡要求，并在右侧预览当前草稿" width="100%">
</p>
<p align="center"><sub>引用角色资料、整理创作要求并预览草稿</sub></p>
</details>

---

## 简介

Terrarium Tavern 是基于 [Kohaku Terrarium](LICENSE/KohakuTerrarium.txt) 的本地角色扮演应用，兼容 SillyTavern 的部分角色卡与世界书格式。

你可以用一张角色卡开始故事，让剧情模型查阅设定、维护笔记，在上下文换窗时交接剧情。想尝试另一条路线时，可以从已保存的回复创建分支。

**数据默认保存在本机**。生成和咨询会把所需的剧情、角色资料等发给你选择的模型服务。联网查询、配音和生图也会按配置访问外部服务。

> 当前源码版本为 **v0.9.5（实验阶段）**。历史变化见[版本记录](docs/changelog.md)。

## 主要功能

<table>
<tr>
<td width="33%" valign="top">

### 按剧情检索世界书

常驻设定完整带入。动态条目用关键词、BM25 和可选的本地模型检索，先展示开头，剧情模型按需读取全文。

</td>
<td width="33%" valign="top">

### 管理角色卡与故事

支持文本、HTML 界面和 MVU 变量。修改最新输入或重新生成回复时，旧版本的输入、正文和状态一起保留。

</td>
<td width="33%" valign="top">

### 透明的生成过程

预览上下文中的剧情、设定与记忆，在工作记录中查看检索和整理过程。参谋 agent 协助查阅剧情与资料，制卡 agent 协助修改草稿和适配卡片。

</td>
</tr>
</table>

## 游玩

剧情模型在本轮授权范围内修改变量和设定。开启审核后，你可以查看改动，再决定是否保存整轮。生成中断时，可以从已保存的进度继续。详见[游玩指南](docs/guides/story.md)。

## 快速开始

从 [GitHub 发布页](https://github.com/illuminatedworm/terrarium-tavern/releases) 选择带 Windows 便携包或 Android APK 的版本，可用同名 `.sha256` 校验文件。Linux 从源码安装。Windows 10/11 和 Linux 都需完整安装 Edge 或 Chrome 稳定版，仅有 WebView2 Runtime 不够。

**升级或迁移前**，请先[备份实际数据目录](docs/guides/maintenance.md#备份升级与回退)（默认 `data/`）。回退旧版时恢复升级前的备份。

### Windows 便携包

将文件名以 `-windows-x64.zip` 结尾的便携包解压到可写的新目录，双击 `点击开始.cmd`。包内已含 Python、依赖和界面。

### 源码安装

固定版本请下载对应标签的源码。开发分支可能包含尚未发布的修改。两端都需 Git。Windows 还需 `python` 和 pip，Linux 需 uv 或带 venv、pip 的 Python 3。安装脚本会准备 Python 3.13 和固定版本的 Node.js。

在项目根目录运行对应命令。

**Windows（PowerShell）**

```powershell
.\setup.ps1 -Proxy ''
.\点击开始.cmd
```

**Linux（Bash）**

```bash
./setup.sh
./start.sh
```

Windows 示例直连下载，省略 `-Proxy` 时与 Linux 一样沿用环境代理。默认检索可用 CPU。代理、系统 Node.js 和 GPU 检索的安装选项见[安装与启动](docs/guides/maintenance.md#安装与启动)。

### Android APK

在 Android 9+、ARM64、4 KiB 内存页设备上安装发布页提供的 Android ARM64 APK。APK 使用 debug 签名，覆盖升级需签名一致，更新前先在应用内导出个人备份。手机端模型与加速要求见 [Android 开发](docs/development/android.md#应用内本地模型)。

### 启动之后

桌面版默认地址为 [http://127.0.0.1:51273](http://127.0.0.1:51273)。Windows 双击启动后会自动打开首页。停止服务用 `.\stop.ps1`（Windows）或 `./stop.sh`（Linux）。

## 上手指南

1. **选模型。** 在「设置 → 通用 → 提供商」添加连接，再到「游玩 → 模型与生成」选择同一渠道下支持工具调用的模型。
2. **导入角色卡。** 在左侧「角色卡」里导入[雾港来信](samples/雾港来信.json)体验文本故事，或导入[星航状态卡](samples/星航状态卡.json)体验 HTML 和 MVU。后者需要启用脚本权限。
3. **开始故事。** 点击「开始新故事」，选卡后在「用户与开场」选择渠道、身份和开场白。最后按需挂载[世界书](docs/guides/worldbooks.md)。
4. **检查开场。** 保存开场白会重新初始化本对话的变量和脚本状态。后端首次接收生成、参谋 agent 咨询或上下文整理任务后，开场白永久锁定，即使任务失败或取消也不能再编辑。
5. **发送行动。** 在输入框里写下要做的事。想换一种走法时，按[阅读、编辑与分支](docs/guides/story-history.md)重试或另开分支。

支持 Chat Completions、Responses、Anthropic Messages 与 Gemini。普通 API、OpenAI 官方 API 和 Sign In With ChatGPT（SIWC）的配置方法见[设置指南](docs/guides/settings.md)。

## 当前局限

| 方面 | 现状 |
|:--|:--|
| **制卡 agent** | 保存草稿前请核对初始化、脚本和世界书用途。实时用户角色库默认关闭。选好本轮权限并明确要求新增或修改时，任务成功后直接入库。 |
| **角色卡兼容范围** | 当前适配了 SillyTavern 的部分格式与接口。扩展、远程脚本和复杂 MVU 卡片需逐卡确认，详见[兼容范围](docs/guides/compatibility.md)。 |
| **长篇叙事** | 换窗后模型依靠交接笔记与按需检索回查旧事。若细节有误，可要求它查阅原文并更正笔记。 |

## 文档与开发

使用指南、设计说明与开发命令见[文档导航](docs/README.md)。

### 技术栈

| 层级 | 技术 |
|:--|:--|
| 前端 | Vue 3 · TypeScript · Vite |
| 后端 | Python · FastAPI · SQLite |
| Agent 基座 | Kohaku Terrarium |
| 卡片脚本 | 桌面用 Playwright 驱动系统 Edge 或 Chrome，Android 使用独立进程中的 WebView |

## 许可与致谢

本项目原创代码及随附原创资料采用 **[Terrarium Tavern 非商业许可 1.1](LICENSE/PROJECT_LICENSE.md)**，仅限非商业使用、修改和免费再分发，授权范围以许可全文为准。

Kohaku Terrarium 及其他第三方组件保留各自许可，详见[许可范围](LICENSE/README.md)。当前依赖中的 GPL／AGPL 许可兼容性仍有待解决，见[许可审查与发行边界](docs/development/licensing.md)。

特别感谢以下项目：

- **[Kohaku Terrarium](https://github.com/Kohaku-Lab/KohakuTerrarium)** — Agent 运行基座
- **SillyTavern** — 角色扮演工作流的参考
- **MagVarUpdate** — MVU 核心
- **Tavern Helper** — 脚本接口适配的参考

其他组件及贡献者见[第三方声明](LICENSE/THIRD_PARTY_NOTICES.md)。

<br>

<div align="center">
<sub>Powered by <b>KohakuTerrarium</b> · Copyright 2024–2026 Shih-Ying Yeh (KohakuBlueLeaf) and contributors</sub>
</div>
