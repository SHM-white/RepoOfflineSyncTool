# Repo Offline Sync 架构

项目通过更新介质在打包主机与 Ubuntu 目标机之间传递精确的 Git 版本。主机可以是 Linux 或 Windows。两端以 `media-v1`、`manifest-v1`、`ready-v1` 和 `result-v1` JSON 文档交换数据。

## 现行入口和模块职责

| 场景 | 生产入口 | 主要调用路径 |
| --- | --- | --- |
| 开发机交互控制台 | `./sync`、`sync.cmd`、`sync.ps1`（无参数） | `cli.py` → `tui_host.py` → Profile、打包、介质管理和主机诊断 |
| 目标机交互控制台 | `sudo repo-sync-target`（`/usr/local/bin/repo-sync-target`） | `/usr/libexec/repo-offline-sync/tui` → `tui_target.py` → 状态、诊断、扫描与配对维护 |
| 打包 | `package_update.sh`、`package_update.ps1` 或 `python3 -m repo_offline_sync.cli package` | `cli.py` → `packager.py` → `_package_plan.py`、`gitrepo.py`、`media.py` |
| 管理主机 Profile | `python3 -m repo_offline_sync.cli profile` | `profile_tool.py` → `configuration.py`、`profile_validation.py` |
| 模拟部署 | `python3 -m repo_offline_sync.cli profile simulate [REPO]` | `cli.py` 离线模拟部署与回滚 |
| 主机自检 | `python3 -B -m repo_offline_sync.cli doctor REPO --media PATH --json` | `doctor_host.py` 读取 Git、Profile 与介质元数据 |
| 检查介质 | `python3 -m repo_offline_sync.cli media inspect PATH` | `cli.py` → `media.py`、`result_reporting.py` |
| 校验介质 | `python3 -m repo_offline_sync.cli media verify PATH` | `cli.py` 只读校验介质标记、READY 清单、文件校验和与 Git bundle |
| 审计 Git bundle | `python3 -m repo_offline_sync.cli media audit-bundles` | `cli.py` 审计介质更新包中的 Git bundle |
| 规划介质保留 | `python3 -m repo_offline_sync.cli media retention PATH --budget-mb MIB` | `cli.py` 统计介质占用并建议各仓库保留的更新包代数 |
| 清理介质 | `python3 -m repo_offline_sync.cli media prune PATH --dry-run` | `media_maintenance.py` 校验介质标记并按代数和回执时间选取清理对象 |
| 安装 Ubuntu 目标端 | `sudo ./install_target.sh` | `install_target.py` → `installer.py`，安装运行时、配置、短命令、systemd 单元和 udev 规则 |
| 扫描和应用 | `/usr/libexec/repo-offline-sync/scan` | `scan_target.py` → `media.py`、`target_engine.py` |
| 查看目标端状态 | `/usr/libexec/repo-offline-sync/status` | `status.py` → `configuration.py`、`result_reporting.py`，读取本地回执、事务与部署路径 |
| 目标机自检 | `sudo /usr/libexec/repo-offline-sync/doctor --json` | `doctor_target.py` 读取配置、安装文件、事务和回执 |

`package_update.py` 将原有 Python 打包入口转接到统一 CLI。直接调用 `python3 -m repo_offline_sync.profile_tool` 仍可使用维护命令，`set` 和 `remove-action` 与统一 CLI 共用参数解析。生产流程通过 `core.py` 使用标准库子进程、路径处理、原子 JSON 写入和文件校验。

## 两端 TUI

- `tui_core.py` 提供标题、状态栏、菜单、确认框、表单和可滚动文本查看器。原生终端可用方向键操作，非 TTY、`TERM=dumb` 或终端尺寸不足时使用编号菜单。诊断查看器以 `OK`、`WARN`、`FAIL` 标记检查项。
- `tui_state.py` 将主机最近使用的仓库和介质保存在 XDG 状态目录的 `tui-state.json`。`tui_host.py` 的六个面板复用 CLI 的 Profile 校验、打包计划、动作、介质操作和诊断。
- `tui_target.py` 从目标配置和状态目录读取总览，复用 `status.py` 的实时部署快照和历史排序。两端通过 `result_reporting.py` 展示同一回执中的动作输出。目标机 TUI 复用 `doctor_target.py` 读取诊断结果，手动扫描通过 `scan_target.main()` 获取与 systemd 扫描相同的全局锁。

- 主机和目标机 TUI 均可在报告查看界面按 `E` 或在编号菜单中选择 `1`，执行「导出 Markdown 报告」。
- Ubuntu 安装器部署 `/usr/libexec/repo-offline-sync/{scan,status,doctor,tui}`，再以 `/usr/local/bin/repo-sync-target` 转发至 `tui`。卸载只识别本工具生成的短命令包装器或指向已安装 `tui` 的链接。通过 `REPO_OFFLINE_SYNC_TARGET_CONFIG` 或 `REPO_OFFLINE_SYNC_STATE` 启动的非 root 控制台提供只读查看。

## 主机到目标机的更新流

1. **读取 Profile。** `configuration.py` 根据 Git common directory 与远端标识定位 XDG 目录下的 `host-profile-v1`。`profile_validation.py` 在主机检查 Ubuntu 路径、目标配对字段与六个动作阶段，补齐动作的执行默认值。
2. **规划与打包。** `_package_plan.py` 从有效成功回执推导增量基准。`gitrepo.py` 检查精确 HEAD、递归子模块与本地 LFS 对象。`packager.py` 将 Git bundles、LFS 对象、部署设置和动作写入同一个包。
3. **发布与传递。** `media.py` 在介质的 `offline-update/staging/` 写入包，搬到 `inbox/` 后复核清单，最后发布 `READY.json`。
4. **扫描与选择。** systemd 启动单元和 udev 触发的扫描单元调用同一个扫描器。`scan_target.py` 持锁协调恢复、待回写回执重放、READY 包复制与卸载。对每个根仓库，它从候选中选择高于已成功代数的最新包，并在正常卸载后应用本地副本。
5. **应用与恢复。** `target_engine.py` 检查目标配对和路径，导入 Git bundles、缓存 LFS，快照旧部署并物化工作区。它按 `preflight` → `build` → `pre_activate` 的顺序准备新版，然后切换部署软链，执行 `post_activate`，启动服务并运行 `health`。
6. **记录和回写。** 引擎在目标状态目录的 `transactions/` 写入 `transaction-v1` 检查点，在 `results/` 写入 `result-v1`。扫描器把完成的回执排入 `pending-results/<media-id>/`，下次发现对应介质时回写至 `offline-update/results/`。

## 动作、回滚与状态记录

- `profile add-action` 在指定阶段末尾追加动作，`profile list-actions` 显示该阶段内的 1 基序号，`profile remove-action --phase PHASE` 按 `--name` 或 `--index` 删除单项。配置通过 `profile_validation.py` 校验后原子保存。
- 同一阶段按 Profile 顺序执行 argv 动作。部署阶段遇到失败立即进入现有失败处理。成功恢复旧部署路径与服务后，自动回滚会尽力执行所有 `post_rollback` 动作，工作目录仍在本次尝试的发布工作区中。
- 回滚先持久化 `failed-rolled-back` 回执和 `rolled-back` 事务检查点，再尝试回滚动作并更新回执。回滚动作失败保留在 `actions_report`，原始失败继续保存在 `message`。启动时的中断恢复只重建旧部署路径与服务状态。
- 新回执补充 `destination`、根仓库 `target_commit` 和 `attempted_release`。其中 `active_release` 记录生成回执时部署路径解析出的实际位置。成功回执中的 `installed_repositories` 仍用于增量规划。
- `status` 的增强输出优先读取实时部署路径，从匹配的事务记录补全旧回执缺失的 `destination`，并标注激活路径的数据来源。`result_reporting.py` 为目标状态与介质检查共用回执展示逻辑。

## 运维诊断与介质保留

- `media inspect`、`media verify`、`media diff`、`media stats`、`media audit-bundles` 和 `media retention` 均支持 `--md-out PATH`，将 UTF-8 Markdown 报告导出到指定路径。`media prune --dry-run` 可用同一选项导出清理计划。

- `doctor_host.py`、`doctor_target.py`、`status.py` 和 `profile simulate` 也支持 `--md-out PATH`。
- 两端 `doctor` 以 `OK`、`WARN`、`FAIL` 逐项报告，从 `--json` 输出检查 ID、详情及修复建议。主机检查禁用 Git 的可选索引写入、外部工作区过滤器与对象按需下载。目标端读取 `REPO_OFFLINE_SYNC_STATE` 指定的状态目录，沿用与部署引擎相同的目录定义和事务终态集合。
- `media prune` 校验 `media.json` 后，只选取 `inbox/`、`results/` 和可选 `staging/` 的直属项。链接、junction 和跨文件系统项会被拒绝。包按根仓库保留最近的已就绪代数，并保留无法核实清单或就绪标记的包。回执按 `finished_at` 排序，缺少有效时间时使用 mtime。实际清理和主机发布通过同一介质标记加锁，`--dry-run` 仅列出本次计划的删除项与字节估算。

## 目标配对

目标机的配对面板和 `/usr/libexec/repo-offline-sync/status --pairing` 从 `target-v1` 配置生成开发机可粘贴的 `profile set` 命令。TUI 默认导出 `pairing.json`，和 `status --pairing --json` 共用生成逻辑，仅包含 `schema`、`target_id` 和 `pairing_token`。TUI 使用 `0600` 独占新建，导出至已挂载介质时核对挂载目录身份。

主机 TUI 从介质根目录或 `offline-update/` 查找 `pairing*.json` 和 `target*.json`，也接受手动指定路径。它和 `profile set --from-target-json PATH` 共用字段校验，导入之后合并到 Profile。常规状态输出只包含目标标识和运行状态。配对令牌用来发现目标机与更新包不匹配，包清单的 SHA-256/CRC32 用来检查传输完整性。发布流程依赖可信的开发机和移动介质。

完整操作示例和动作环境变量见 [中文使用与手动验证指南](USAGE_AND_TESTING.zh-CN.md)，离线介质命令与报告选项见 [离线介质与运维工具](OFFLINE_MEDIA_TOOLS.md)。

## 早期抽象层

这些目录保留了早期更细粒度的模块设计，主要由各自的 `tests/unit/` 套件直接引用。

| 模块 | 保存的设计 | 现行主流程对应位置 |
| --- | --- | --- |
| `domain/` | 强类型标识符、不可变模型、枚举和纯事务转换规则 | `packager.py` 与 `target_engine.py` 读写字典形式的 v1 数据。动作阶段以 `profile_validation.ACTION_PHASES` 为准 |
| `packaging/` | `ProfileStore`、私有目录与独立身份索引，以及 Linux 目标路径评估和确认 | 主机 Profile 由 `configuration.py` 读写，`profile_validation.py` 静态判断路径，`packager.py` 负责交互确认 |
| `platform/` | Linux 命令运行器、互斥锁、文件身份、持久化边界与可注入时钟 | 运行入口使用 `core.run`、`core.atomic_json`、介质 I/O 和 `scan_target.py` 的扫描锁 |
| `target/identity.py` | 复用早期 `PairingToken` 与路径身份评估 | `target_engine._validate_manifest` 实施目标配对和本地部署路径检查 |

早期类型层与现行 JSON 数据各有字段和命名。例如 `domain.policies.ActionPhase` 使用 `pre-activate`、`post-activate`，Profile 和包清单使用 `pre_activate`、`post_activate`，并支持 `post_rollback`。`packaging.profiles.ProfileStore` 以仓库 ID 保存 Profile 并维护独立索引，现行主机入口按仓库身份哈希定位 `host-profile-v1`。接入这些抽象时，应先核对已有 Profile 和介质文档的兼容性，以及 Windows 打包入口的依赖范围。
