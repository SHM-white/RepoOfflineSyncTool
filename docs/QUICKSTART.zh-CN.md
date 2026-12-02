# Repo Offline Sync · 10 分钟中文上手

用移动介质把开发机上的 Git 提交交给 Ubuntu 目标机。首次发布用全量包，后续根据目标机写回的成功回执生成增量包。想先体验整个流程，可直接跳到[本地沙盒](#本地沙盒)。

```text
[Dev: Git HEAD + Profile] -- package --> [Media: inbox + READY]
          ^                                        |
          |                                        | insert
          |                                        v
[Media: results] <-- reinsert to write -- [Target: apply + health]
          |
          +-- success receipt becomes the next incremental base
```

## 首次部署三步走

### 1. 在目标机安装

在 Ubuntu 22.04 的工具仓库根目录执行。准备 Python 3.10+、Git 和目标机服务环境。

```bash
sudo ./install_target.sh
```

安装器配置 systemd 和 udev，之后插入更新介质就会触发扫描。它会打印目标 ID、配对令牌，以及可在开发机应用仓库中粘贴的 `profile set .` 命令。可随时重新获取命令。

```bash
sudo /usr/libexec/repo-offline-sync/status --pairing
```

### 2. 在开发机配置 Profile

下例假设目标账号是 `ubuntu`。在工具仓库根目录执行，替换应用仓库地址、目标账号、部署路径和安装时得到的配对值。部署路径用于激活软链，首次发布可选一个尚未使用的路径。

```bash
export PYTHONPATH="$PWD/src"
APP="$HOME/src/my-app"
TARGET_ID='替换为目标机 ID'
PAIRING_TOKEN='替换为配对令牌'

python3 -m repo_offline_sync.cli profile init "$APP" --template generic --non-interactive
python3 -m repo_offline_sync.cli profile set "$APP" \
  --target-id "$TARGET_ID" --pairing-token "$PAIRING_TOKEN" \
  --service-user ubuntu --destination /home/ubuntu/offline-app
python3 -m repo_offline_sync.cli profile validate "$APP"
```

如果应用已由 systemd 管理，可用 `profile set "$APP" --service-unit my-app.service` 指定现有单元。让该单元通过部署软链启动应用。

也可以把目标机的 `/etc/repo-offline-sync/target.json` 复制到开发机，或在目标机导出配对 JSON 后复制该文件。

```bash
# 在目标机导出
(umask 077; sudo /usr/libexec/repo-offline-sync/status --pairing --json > "$HOME/target-pairing.json")
# 将文件复制到开发机的主目录后，在开发机导入
python3 -m repo_offline_sync.cli profile set "$APP" --from-target-json "$HOME/target-pairing.json"
```

导入需要已有 Profile，文件只需包含顶层 `target_id` 与 `pairing_token`。导入时可同时设置服务用户或部署路径。手动输入与 JSON 导入任选一种配对方式。

### 3. 首次全量，之后增量

开发机的源仓库需要干净且包含完整 Git 历史。换成开发机上已挂载的介质路径，首次可用 `--dry-run` 核对提交、动作和目标路径。

```bash
MEDIA="/media/$USER/UPDATE"
./package_update.sh "$APP" --media "$MEDIA" --full --dry-run
./package_update.sh "$APP" --media "$MEDIA" --full --no-prompt
```

1. 将介质插入目标机。用 `sudo /usr/libexec/repo-offline-sync/status --verbose --history 5` 确认结果为 `success`，并核对实际激活目录。
2. 目标机完成更新后，再次插入同一介质回写回执。将介质接回开发机，用 `python3 -m repo_offline_sync.cli media inspect "$MEDIA"` 确认 `results/` 中有成功记录。
3. 提交下一版代码，再次打包。先预览并确认计划显示成功回执和增量基准，然后发布增量包。

```bash
./package_update.sh "$APP" --media "$MEDIA" --no-full --dry-run
./package_update.sh "$APP" --media "$MEDIA" --no-full --no-prompt
```

## Windows 开发机打包给 Ubuntu

在 PowerShell 的工具仓库根目录执行。准备 Python 3.10+ 和 Git for Windows。示例选用 `E:\` 作为 U 盘盘符，部署路径仍使用目标机上的 Ubuntu 路径。目标扫描器支持 ext4、exFAT 和 NTFS。若当前 Python 只能通过 `python` 调用，把直接调用 CLI 的 `py -3` 改为 `python`。

```powershell
$App = 'D:\src\my app'
$Media = 'E:\'
$TargetId = '替换为目标机 ID'
$PairingToken = '替换为配对令牌'
$env:PYTHONPATH = "$PWD\src"
py -3 -m repo_offline_sync.cli profile init $App --template generic --non-interactive
py -3 -m repo_offline_sync.cli profile set $App --target-id $TargetId --pairing-token $PairingToken --service-user ubuntu --destination /home/ubuntu/offline-app
py -3 -m repo_offline_sync.cli profile validate $App
.\package_update.ps1 $App --media $Media --full --dry-run
.\package_update.ps1 $App --media $Media --full --no-prompt
```

安全弹出 U 盘后在 Ubuntu 上更新。回执写回同一 U 盘后，在 Windows 用 `py -3 -m repo_offline_sync.cli media inspect $Media` 核对结果。提交新版后，把打包命令中的 `--full` 换成 `--no-full`。`--media` 优先于 `REPO_OFFLINE_SYNC_MEDIA`，会跳过自动介质发现。

如果已将配对文件复制到 Windows，可用 `py -3 -m repo_offline_sync.cli profile set $App --from-target-json 'D:\pairing files\target.json'` 导入。

## 日常自检和介质清理

在开发机上用 `doctor` 核对 Python、Git、仓库与子模块、本地 LFS 对象、Profile 和介质。省略 `--media` 时使用已设置的 `REPO_OFFLINE_SYNC_MEDIA`。目标机上的 `doctor` 检查配置权限、系统工具、安装文件、未完成事务与失败回执。两端均可加 `--json`，有 `FAIL` 时退出码为 2，仅有 `OK` 或 `WARN` 时为 0。

```bash
python3 -B -m repo_offline_sync.cli doctor "$APP" --media "$MEDIA"
sudo /usr/libexec/repo-offline-sync/doctor --json
```

已安装的目标机可通过安装器的修复选项补装 `doctor`。Windows 开发机用 `py -3 -B -m repo_offline_sync.cli doctor $App --media $Media`，其中 `-B` 禁止 Python 生成导入缓存。

介质接回开发机后先预览，确认列表和预计释放字节数再清理。

```bash
python3 -m repo_offline_sync.cli media prune "$MEDIA" --dry-run --clean-staging
python3 -m repo_offline_sync.cli media prune "$MEDIA" --keep-packages 2 --keep-receipts 10 --clean-staging
```

默认按根仓库保留最新 2 个已就绪代数，并保留最新 10 份回执。清单损坏或未就绪的包会保留。只需清理旧包和回执时，省略 `--clean-staging`。

## 自定义更新完成动作

目标机先物化新版工作区并挂接 `persistent_paths`，再执行动作。每个阶段内按 Profile 的数组顺序执行。动作以 `argv` 数组传参，默认工作目录 `.` 指本次发布目录，默认用户为 `service_user`，默认超时为 300 秒。把脚本随应用一起提交，可用 `["/bin/sh", "deploy/task.sh"]` 调用。确认执行用户有相应文件和服务权限，再打包。

| 顺序 | 阶段 | 何时执行 | 失败时 |
| --- | --- | --- | --- |
| 1 | `preflight` | 新工作区和持久路径就绪后，开始构建前 | 中止发布，保留当前部署路径 |
| 2 | `build` | 在新工作区编译或生成产物 | 中止发布，保留当前部署路径 |
| 3 | `pre_activate` | 构建结束后，停止服务和切换软链前 | 中止发布，保留当前部署路径 |
| 4 | `post_activate` | 已切换部署软链，配置的服务尚未启动 | 进入激活后的失败处理 |
| 5 | `health` | 新版本激活、配置的服务启动后 | 进入激活后的失败处理 |
| 回滚后 | `post_rollback` | 自动回滚恢复旧部署路径和服务后，从失败版本的工作区执行 | 记录失败，继续尝试该阶段其余动作，保留原始失败原因 |

前 3 个阶段失败时回执为 `failed-preserved`。若配置了服务，失败处理也会尝试停止服务。切换后出错时，`rollback` 策略尝试恢复旧路径和服务，成功后记录 `failed-rolled-back`。`keep-failed-stopped` 保留失败现场并尝试停止服务。启动时恢复中断的事务不会执行 `post_rollback`。用 `status --verbose` 查看动作退出码、耗时和输出末尾，JSON 回执同样包含 `actions_report`。

### 动作环境变量

这些变量均为字符串。动作的 `env` 显式配置可以覆盖同名变量，建议保留部署器提供的上下文值。在 `post_rollback` 中，本次包、提交和发布工作区仍对应失败版本。

| 变量 | 值 |
| --- | --- |
| `ROS_SYNC_PHASE` | 当前动作阶段 |
| `ROS_SYNC_ACTION_NAME` | 当前动作名称 |
| `ROS_SYNC_PACKAGE_ID` | 本次更新包 ID |
| `ROS_SYNC_REPO_ID` | 根仓库 ID |
| `ROS_SYNC_ROOT_REPO_ID` | 根仓库 ID，与 `ROS_SYNC_REPO_ID` 相同 |
| `ROS_SYNC_TARGET_ID` | 目标机 ID |
| `ROS_SYNC_RELEASE_DIR` | 本次尝试的发布工作区绝对路径 |
| `ROS_SYNC_DESTINATION` | 配置的部署软链路径 |
| `ROS_SYNC_PREVIOUS_RELEASE` | 原软链指向的发布目录。接管普通目录时为原部署路径，首次部署时为空 |
| `ROS_SYNC_COMMIT` | 本次尝试的根仓库完整提交 ID |
| `ROS_SYNC_GENERATION` | 包代数，例如 `2` |

### 1. 激活后写版本标记

在开发机创建脚本并添加动作。正式目标端由 root 运行更新器，示例用 `--user root` 写入发布目录。使用自己审阅过的脚本，或在目录已为服务账号配置写权限时以服务账号运行。

```bash
mkdir -p "$APP/deploy"
cat > "$APP/deploy/mark-activated.sh" <<'SH'
#!/bin/sh
set -eu
printf 'commit=%s\ngeneration=%s\n' "$ROS_SYNC_COMMIT" "$ROS_SYNC_GENERATION" \
  > "$ROS_SYNC_RELEASE_DIR/.deployment-version"
SH
python3 -m repo_offline_sync.cli profile add-action "$APP" \
  --phase post_activate --name mark-activated --user root --timeout 15 \
  -- /bin/sh deploy/mark-activated.sh
```

### 2. 重载运行中的服务

如果 `my-app.service` 已配置为 Profile 的 `service_unit`，且该 unit 支持 reload，可在启动后的 `health` 阶段执行重载。和下一条检查同时配置时，先添加重载动作。

```bash
python3 -m repo_offline_sync.cli profile add-action "$APP" \
  --phase health --name reload-app --user root --timeout 30 \
  -- systemctl reload my-app.service
```

### 3. 检查服务是否健康

将 `my-app.service` 换成实际单元名。检查失败会按 Profile 的策略处理本次发布。需要应用级就绪检查时，可以把 `argv` 换成应用自己的探测脚本。

```bash
python3 -m repo_offline_sync.cli profile add-action "$APP" \
  --phase health --name check-app --timeout 15 \
  -- systemctl is-active --quiet my-app.service
```

### 4. 回滚后写告警

适用于 `rollback` 策略。把告警写在失败版本的发布目录，便于和回执中的 `attempted_release` 对照。

```bash
mkdir -p "$APP/deploy"
cat > "$APP/deploy/alert-rollback.sh" <<'SH'
#!/bin/sh
set -eu
printf 'failed_commit=%s\nprevious_release=%s\n' \
  "$ROS_SYNC_COMMIT" "$ROS_SYNC_PREVIOUS_RELEASE" \
  > "$ROS_SYNC_RELEASE_DIR/.rollback-alert"
SH
python3 -m repo_offline_sync.cli profile add-action "$APP" \
  --phase post_rollback --name alert-rollback --user root --timeout 15 \
  -- /bin/sh deploy/alert-rollback.sh
```

提交用到的脚本，再执行 `profile validate "$APP"` 和打包干跑核对动作列表。动作配置随下一次包发布。共享日志或数据可通过 `profile set "$APP" --persistent-path data` 指定，目标机在 `preflight` 前挂接该路径。

用 `list-actions` 查看各阶段内从 1 开始的序号。`remove-action` 可按该阶段的名称或序号删除一项。名称重复时用序号。删除后 Profile 通过校验才会保存。

```bash
python3 -m repo_offline_sync.cli profile list-actions "$APP"
python3 -m repo_offline_sync.cli profile remove-action "$APP" --phase post_activate --name mark-activated
python3 -m repo_offline_sync.cli profile remove-action "$APP" --phase health --index 1
```

## 本地沙盒

在 Linux 或 WSL 的工具仓库根目录下，用普通用户运行。需要 Python 3.10+ 和系统 Git，无需插 U 盘或安装目标机服务。

```bash
python3 -I examples/sandbox-demo/demo_runner.py --scenario all --keep
```

`01` 在 v1 和 v2 写部署记录，`02` 演示构建清单和跨版本数据，`03` 从 v1 全量和 v2 增量继续推进到 v3 健康失败，最后恢复 v2。每个场景都会打印 `status --verbose`、`media inspect` 和生成的文件路径。也可用 `--scenario 03` 只看回滚。

默认目录是 `./.demo-workspace`。在 WSL 中如果仓库位于 Windows 盘，可传 `--workdir /tmp/ros-demo`。加 `--keep` 后用 `python3 -I examples/sandbox-demo/demo_runner.py --clean` 清理，指定过 `--workdir` 时传入相同路径。详见[演示目录说明](../examples/sandbox-demo/)。

## 报错速查

| 现象 | 检查或恢复 |
| --- | --- |
| `source repository is dirty` | 用 `git -C "$APP" status` 查看修改，提交应用变更或暂存本地工作后重新打包。 |
| `shallow repositories are not supported` | 在联网开发机用 `git -C "$APP" fetch --unshallow` 补齐历史。 |
| 子模块未初始化，或 LFS 对象缺失 | 在具备源仓库访问权限的开发机执行 `git -C "$APP" submodule update --init --recursive` 或 `git -C "$APP" lfs pull`，再打包。 |
| `target_id` 或配对令牌不匹配 | 在目标机用 `sudo /usr/libexec/repo-offline-sync/status --pairing` 重新获取配对命令，或导出 JSON 后在开发机重新导入，再重新打包。 |
| 报高风险目标路径或目录权限错误 | 用 `profile validate "$APP"` 检查配置，将示例路径和服务用户配成对应的 `/home/<用户名>/应用目录`。用 `sudo /usr/libexec/repo-offline-sync/status --verbose` 看目标机报错，再确认该动作的执行用户具有相应权限。 |
| `needs-full-bundle` | 目标缺少增量基准。用 `./package_update.sh "$APP" --media "$MEDIA" --full` 重新打包。 |
| 介质上缺少成功回执 | 先在目标机用 `sudo /usr/libexec/repo-offline-sync/status --history 5` 看结果，再插入同一可写介质回写。开发机用 `media inspect "$MEDIA"` 复核。 |
| `failed-rolled-back` 或动作超时 | 用 `sudo /usr/libexec/repo-offline-sync/status --verbose --history 5` 查看失败阶段、退出码和 stderr。有扫描异常时用 `sudo journalctl -u repo-offline-sync-scan.service -n 50` 查日志。 |

表中的 `profile` 和 `media` 子命令都接在 `python3 -m repo_offline_sync.cli` 后。更多真机操作见[详细中文使用指南](USAGE_AND_TESTING.zh-CN.md)。
