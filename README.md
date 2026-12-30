# Repo Offline Sync

用 U 盘把开发机的 Git 版本离线发布到 Ubuntu。首次安装目标机后，日常操作都可以在终端菜单里完成。

1. **目标机安装一次。** 在工具目录运行 `sudo ./install_target.sh`。日常查看状态、配对或手动扫描只需 **`sudo repo-sync-target`**。首次配对时，在「配对信息与导出」将 `pairing.json` 保存到已挂载的 U 盘或指定路径。
2. **开发机打开菜单。** Windows 双击 `sync.cmd` 或运行 `.\sync.ps1`，Linux/WSL 运行 `./sync`。用方向键选择仓库，在 Profile 导入 `pairing.json` 并保存，按需从预设添加构建或健康检查动作，再预览并打包到 U 盘。首次打包附带全量备用包。
3. **插盘部署，再带回回执。** 将 U 盘插入目标机触发更新。在目标机控制台确认更新结果后，再插入同一 U 盘回写回执。把它接回开发机，下一次打包会自动读取成功回执来确定增量基准。

有方向键的终端用 Enter 选择、Esc 或 `q` 返回。终端无法读取方向键时，控制台自动使用编号菜单。

## 环境与常用操作

- 开发机支持 Windows、Linux 和 WSL，需要 Python 3.10+、Git 和干净的非浅克隆工作区。检查子模块已初始化，应用所需的 Git LFS 对象已下载。
- 目标机支持 Ubuntu 22.04，需要 Python 3.10+、Git、systemd、udev、`lsblk`、`findmnt`、`mount` 和 `umount`。首次使用的 U 盘可在开发机 TUI 初始化。目标扫描支持 ext4、exFAT 和 NTFS。
- 目标机的「状态总览与只读诊断」检查配置权限、安装文件和未完成事务。「更新历史与自定义动作日志」可以查看每个动作的退出码、耗时、输出末尾和回滚原因。
- 开发机菜单的「校验 Profile 配置」检查当前 Profile。目标机菜单的「校验已挂载同步介质（media verify）」检查已挂载的同步介质。
- 目标机导出的 `pairing.json` 与 `status --pairing --json` 使用相同的 `target-v1` 格式。开发机在 U 盘根目录或 `offline-update/` 中列出 `pairing.json`、`target-pairing.json` 等配对文件，也支持输入文件路径。

[中文快速上手](docs/QUICKSTART.zh-CN.md) · [架构与入口](docs/ARCHITECTURE.md) · [详细使用与手动验证](docs/USAGE_AND_TESTING.zh-CN.md) · [本地演示](examples/sandbox-demo/) · [CMake / systemd 示例](examples/rm2026-autoaim/)

开发机和目标机的 TUI 提供介质统计（`stats`）、保留代数估算（`retention`）、更新包对比（`diff`）、Git bundle 审计（`audit_bundles`）、模拟运行（`simulate`）和按容量预算清理旧包（`prune`）。详见[离线介质工具](docs/OFFLINE_MEDIA_TOOLS.md)。

## 脚本/CI 自动化 CLI 参考

<details>
<summary>展开命令</summary>

Linux/WSL 在工具目录运行 `./sync` 子命令。Windows 用 `.\sync.ps1`，子命令和参数相同。

```bash
./sync profile init /path/to/app --template generic --non-interactive
./sync profile set /path/to/app --from-target-json /path/to/pairing.json \
  --service-user ubuntu --destination /home/ubuntu/offline-app
./sync profile validate /path/to/app
./sync doctor /path/to/app --media /path/to/media --json --md-out /path/to/doctor.md
./sync package /path/to/app --media /path/to/media --full --dry-run --md-out /path/to/package-preview.md
./sync package /path/to/app --media /path/to/media --full --no-prompt
./sync media inspect /path/to/media
./sync media prune /path/to/media --dry-run
```

确认介质上已有可用的成功回执后，打包时可用 `--no-full` 仅生成增量。`package_update.sh` 和 `package_update.ps1` 仍支持直接传入仓库路径和打包参数。高风险部署路径需要交互确认。

```bash
sudo /usr/libexec/repo-offline-sync/status --json --history 10
sudo /usr/libexec/repo-offline-sync/doctor --json
sudo /usr/libexec/repo-offline-sync/scan
(umask 077; sudo /usr/libexec/repo-offline-sync/status --pairing --json > pairing.json)
```

用 `--md-out <PATH>` 将报告写入 Markdown 文件。支持 `package --dry-run`、`media stats`、`media verify`、`media audit-bundles`、`media diff`、`media retention`、`profile show`、`profile validate`、`profile list-actions`、`profile simulate`、开发机 `./sync doctor`（`doctor_host`）、目标机 `doctor`（`doctor_target`）和 `status`。

`package --dry-run`、`media inspect`、`media stats`、`media verify`、`media audit-bundles`、`media diff`、`media retention`、`profile show`、`profile validate`、`profile list-actions` 和 `profile simulate` 也支持 `--json-out <path>`，将结构化 JSON 报告写入指定文件。

`media prune` 可用 `--json` 将清理报告输出到标准输出。使用 `--json-out PATH` 将报告写入文件时，必须同时指定 `--dry-run`。

下表汇总开发机 `./sync` 子命令的结构化输出选项。

| 子命令 | `--json`（标准输出） | `--json-out PATH` | `--md-out PATH` |
| --- | --- | --- | --- |
| `package --dry-run` | 不支持 | 支持 | 支持 |
| `doctor` | 支持 | 支持 | 支持 |
| `profile show`、`profile validate`、`profile list-actions`、`profile simulate` | 支持 | 支持 | 支持 |
| `media inspect`、`media stats`、`media retention`、`media verify`、`media audit-bundles`、`media diff` | 支持 | 支持 | 支持 |
| `media prune` | 支持 | 须指定 `--dry-run` | 须指定 `--dry-run` |

开发机 `./sync doctor` 支持 `--json-out <PATH>`，会创建所需的父目录并将 JSON 诊断结果写入文件。标准输出默认保留文本诊断，加上 `--json` 则输出 JSON。
目标机 `doctor` 和 `status` 也支持 `--json-out <PATH>`。

目标机 `doctor --json` 的 `state.receipt_health` 汇总回执总数、成功率和最不稳定的动作。

更多参数可通过 `./sync --help` 和各子命令的 `--help` 查看。

</details>
