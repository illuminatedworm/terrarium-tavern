# 长期使用与发行

## 清理与数据保留

- 为任务和临时资源明确释放时机。详细日志和可重建索引沿用各自的保留期与容量设置。手动清理前展示占用和预计可回收空间。操作文件前确认真实路径位于清理范围内。
- 保护排队、运行、待审核、可续接或可重试的任务及所需输入。受保护数据可以暂时超出限额。
- 清理诊断日志时保留剧情、分支、恢复快照、工具轨迹、编辑草稿、撤销历史及计量所需记录。回收资源前核对所有引用。不要把模型权重、已安装的词典或本地开发环境当作索引缓存。详见[清理与资源保留](../docs/guides/maintenance.md#清理与资源保留)。

## 持久格式与升级

**持久格式变化时递增对应的格式版本。** 各格式独立维护，日常迁移不改应用版本。

| 格式 | 定义位置 |
| --- | --- |
| 数据库 `meta.schema_version` | [storage/schema.py](../src/tavern/storage/schema.py) 的 `SCHEMA_VERSION` |
| 设置文档 | [core/settings.py](../src/tavern/core/settings.py) 的 `SettingsDocument.version`，同时核对数据库接受的 `SETTINGS_VERSIONS` |
| 个人数据包 | [storage/transfer.py](../src/tavern/storage/transfer.py) 的 `PACKAGE_VERSION` |
| 剧情快照 `story.version` | [story/state.py](../src/tavern/story/state.py) 的 `VERSION` |
| 剧情续接进度 | [story/recovery.py](../src/tavern/story/recovery.py) 的 `PROGRESS_VERSION` |
| 上下文账本 | [story/context_ledger.py](../src/tavern/story/context_ledger.py) 的 `VERSION` |

1. 数据库结构或列语义变化须递增 schema。可以检查列是否存在以便重复执行迁移，不能借此在同一版本下扩展结构。
2. 打开已有数据库时，在任何写入前只读核对格式和设置。不支持的版本直接报错，保持原库不变。需要升级时先备份，再迁移。迁移可从中断处安全重试，成功后才写入新版本。
3. 核对桌面和 Android 对旧数据、待续进度及导入导出的兼容性。同步更新[格式说明](../docs/reference/settings-api.md#数据库与设置迁移)及受影响的[升级和回退说明](../docs/guides/maintenance.md#备份升级与回退)。自动数据库备份不含全部外部资源，回退使用旧版与升级前的完整备份。

## 打包与发行前验收

按[测试执行纪律](../AGENTS.md#测试执行纪律)选择验证，分别报告各平台的实测范围。

- 发行使用文件白名单和锁文件。核对产物清单、校验值、[第三方许可与未决事项](../docs/development/licensing.md#发行检查)。排除用户数据、密钥、个人浏览器资料、用户模型权重和开发环境。
- 按[打包与产物](../docs/development/validation.md#打包与产物)区分源码包和便携包。在[目标平台](../docs/development/desktop.md#验证)验证构建、干净环境安装或解压、启停、无 GPU 基础运行及备份恢复。
- APK 交付前按 [Android 打包规则](../docs/development/android.md#版本号与内部序号)核对显示版本、内部序号和签名。

## 布局验收

日常改动只检查受影响的布局。发行前或用户要求完整布局验收时，用[完整验证](../docs/development/validation.md#完整验证)列出的视口检查根页面、内部滚动、长内容与弹窗高度。等效视口只验证布局，原生缩放和真机交互须分别实测才能报告通过。
