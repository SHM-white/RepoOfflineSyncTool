# Repo Offline Sync · 中文快速上手

1. **目标机安装。** 在 Ubuntu 的工具目录运行 `sudo ./install_target.sh`。此后日常查看、配对和扫描都用 **`sudo repo-sync-target`**。
2. **开发机打包。** Windows 双击 `sync.cmd` 或运行 `.\sync.ps1`，Linux/WSL 运行 `./sync`。用方向键选仓库 → 导入配对 → 按需添加动作预设 → 预览并打包到 U 盘。
3. **插盘更新。** U 盘插入目标机触发更新。确认更新完成后，再插入同一 U 盘回写回执。接回开发机后，下一次打包即可使用成功回执做增量。

方向键移动，Enter 选择，Esc 或 `q` 返回。SSH 或串口连接的终端如果无法读取方向键，会自动显示编号菜单。

## 1. 导出目标机配对信息

打开目标机控制台，选择「配对信息与导出 → 导出 pairing.json」。选择已挂载的 U 盘会将 `pairing.json` 写到盘根目录，也可以输入一个已有目录或新文件路径。导出需要 `0600` 权限。遇到不支持该权限的挂载，可改用目标机本地路径，再用有读取权限的账户传给开发机。再次导出时可以选新路径，如 `target-pairing.json`。

文件只含 `schema`（`target-v1`）、`target_id` 和 `pairing_token`，与 `status --pairing --json` 同格式。开发机可从介质根目录或 `offline-update/` 识别 `pairing.json` 和 `target-pairing.json`，也可直接输入文件路径。

## 2. 在开发机预览并打包

开发机需要 Python 3.10+、Git 和干净的非浅克隆工作区。先初始化所需子模块并备齐 Git LFS 对象。插入 U 盘，打开主机 TUI。

1. 在「切换 / 管理仓库」选中应用仓库。
2. 在「Profile 配置与目标机配对」选模板或编辑已有 Profile。「导入目标机配对文件」选中 `pairing.json`，填写 Ubuntu 服务用户和部署路径。由 systemd 管理的应用还可填写服务单元。选择「校验并保存 Profile」。
3. 在「自定义更新完成动作」选择阶段，再选「从内置预设添加」。例如在 `build` 添加 CMake 构建，在 `health` 添加 systemd 服务存活检查。核对命令参数和执行用户后保存。
4. 在「一键预览与打包更新」选择 U 盘并确认计划。首次发布选推荐策略或强制附带全量备用包。TUI 会提示初始化首次使用的介质。打包完成后安全弹出 U 盘。

开发机菜单的「校验 Profile 配置」可检查当前 Profile。「移动介质管理」还可查看回执统计（`stats`）、检查保留策略（`retention`）、比较更新包（`diff`）、审计 Git bundle（`audit_bundles`）和模拟更新（`simulate`）。用法见[离线介质工具](OFFLINE_MEDIA_TOOLS.md)。

## 3. 查看更新并回收回执

- 把 U 盘插入目标机。自动扫描后，在「更新历史与自定义动作日志」确认最新回执为 `success` 或 `no-op`，并在总览核对 `active_release`。进入回执详情可以查看动作输出和回滚信息。
- 目标机在应用更新前卸载介质。更新结束后，用同一可写 U 盘再触发一次扫描以回写回执。把 U 盘接回开发机，在「移动介质管理 → 浏览历史回执」确认成功回执，再预览下一次打包。
- 在目标机控制台选择「查看回执统计摘要」，可只读查看已挂载更新介质中的回执统计。
- 在目标机控制台选择「校验已挂载同步介质（media verify）」，可检查已挂载的同步介质。
- 扫描未触发时用「手动扫描介质更新」。配置或服务有问题可以先打开「状态总览与只读诊断」。若看到 `needs-full-bundle`，回到开发机打包时附带全量备用包。
- 轮换令牌后，重新导出配对文件，更新开发机 Profile 并重新打包。已有目标机可再次运行安装器，选择修复以补装 `repo-sync-target`。

[详细使用与排障](USAGE_AND_TESTING.zh-CN.md) · [本地演示](../examples/sandbox-demo/) · [架构与入口](ARCHITECTURE.md)

## 脚本/CI 自动化 CLI 参考

<details>
<summary>展开常用命令</summary>

Linux/WSL 在工具目录用 `./sync`，Windows 用 `.\sync.ps1` 调用同样的子命令。

```bash
./sync profile set /path/to/app --from-target-json /path/to/pairing.json
./sync package /path/to/app --media /path/to/usb --full --dry-run
./sync package /path/to/app --media /path/to/usb --full --no-prompt
./sync media inspect /path/to/usb
sudo /usr/libexec/repo-offline-sync/status --verbose --history 5
sudo /usr/libexec/repo-offline-sync/doctor --json
sudo journalctl -u repo-offline-sync-scan.service -n 50 --no-pager
```

用 `--md-out <PATH>` 导出 Markdown 报告。支持 `media stats`、`media verify`、`media audit-bundles`、`media diff`、`media retention`、`profile simulate`、开发机 `./sync doctor`（`doctor_host`）、目标机 `doctor`（`doctor_target`）和 `status`。

目标机 `doctor --json` 的 `state.receipt_health` 可查看回执总数、成功率和最不稳定的动作。

有成功回执后可将 `--full` 改为 `--no-full`。Profile 初始化、JSON 导出及介质清理命令见 [README 的 CLI 参考](../README.md#脚本ci-自动化-cli-参考)。

</details>
