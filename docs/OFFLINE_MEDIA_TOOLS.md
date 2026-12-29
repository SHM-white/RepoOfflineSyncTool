# 离线介质工具参考

## 常用选项速查

通过 `python -m repo_offline_sync.cli` 运行 `media` 和 `profile` 子命令。其余三项分别通过 `python -m repo_offline_sync.doctor_host`、`python -m repo_offline_sync.doctor_target` 和 `python -m repo_offline_sync.status` 运行。

| 命令 | `--json` | `--md-out <PATH>` | `--budget-mb <FLOAT>` |
| --- | --- | --- | --- |
| `media inspect` | — | 支持 | — |
| `media stats` | 支持 | 支持 | — |
| `media verify` | 支持 | 支持 | — |
| `media audit-bundles` | 支持 | 支持 | — |
| `media diff` | 支持 | 支持 | — |
| `media retention` | 支持 | 支持 | 必填 |
| `media prune` | — | 支持（需 `--dry-run`） | 可选 |
| `profile simulate` | 支持 | 支持 | — |
| `doctor_host` | 支持 | 支持 | — |
| `doctor_target` | 支持 | 支持 | — |
| `status` | 支持 | 支持 | — |

`--json` 将终端报告切换为结构化 JSON，`--md-out` 另存 UTF-8 Markdown 报告，`--budget-mb` 指定以 MiB 为单位的介质总预算。`—` 表示命令不支持该选项。

主机和目标机 TUI 均提供「导出 Markdown 报告」。查看报告时按 `E`，或在编号菜单中选择 `1`。

## 命令用法

以下子命令通过 `python -m repo_offline_sync.cli` 运行。`doctor` 和 `profile simulate` 省略 `repo` 时使用当前目录。

| 命令 | 用途与选项 |
| --- | --- |
| `media inspect <path> [--md-out <PATH>]` | 查看介质标记、待更新包和历史回执，可另存 Markdown 检查报告。 |
| `media verify <path> [--json] [--skip-git-bundle-check] [--md-out <PATH>]` | 只读校验介质标记、READY 清单、SHA-256 和 Git bundle。`--skip-git-bundle-check` 跳过 `git bundle list-heads` 检查。`--md-out` 将 Markdown 校验报告写入指定路径。 |
| `media diff <pkg_a> <pkg_b> [--json] [--md-out <PATH>]` | 比较两个离线更新包目录。`--md-out` 额外将 Markdown 报告写入指定路径，可以与 `--json` 同用。 |
| `media stats <path> [--json] [--md-out <PATH>]` | 汇总介质回执、更新成功率和动作耗时。`--md-out` 将 Markdown 统计报告写入指定路径，可以与 `--json` 同用。 |
| `media retention <path> --budget-mb <FLOAT> [--reserve-pct 15] [--json] [--md-out <PATH>]` | 只读统计更新包、回执和暂存目录占用，估算剩余容量并建议每个仓库保留的更新包代数。`--budget-mb` 必填，单位为 MiB（1 MiB = 1,048,576 字节）。`--reserve-pct` 接受 0 到 100 之间的数值，默认 15。`--md-out` 额外将 Markdown 保留计划写入指定路径，可以与 `--json` 同用。 |
| `media prune <path> [--budget-mb <FLOAT>] [--reserve-pct 15] [--dry-run [--md-out <PATH>]]` | 指定 `--budget-mb` 时，按介质预算（MiB）自动计算保留代数并清理，计算结果优先于 `--keep-packages`。预算不足以保留 1 代时发出警告并保留 1 代。`--dry-run` 仅预览清理，可通过 `--md-out` 导出清理计划。 |
| `doctor [repo] [--media <PATH>] [--deep-media] [--json]` | 只读检查主机环境、仓库、Profile 和介质。`--media` 优先于环境变量 `REPO_OFFLINE_SYNC_MEDIA`。`--deep-media` 启用介质深度校验。 |
| `profile simulate [repo] [--fail-phase <PHASE>] [--fail-action <NAME>] [--json] [--md-out <PATH>]` | 离线模拟部署和回滚。`--fail-phase` 在指定阶段模拟失败，`--fail-action` 在指定动作模拟失败。`--md-out` 额外将 Markdown 模拟报告写入指定路径，可以与 `--json` 同用。 |

## 退出码

- `0` 表示命令成功。`media verify` 的校验通过，`profile simulate` 的模拟报告通过。`media diff` 正常生成报告时，即使有差异也返回 `0`。
- `2` 表示命令行参数有误、保留规划参数无效，或操作被取消。
- `8` 表示 `media verify` 的校验结果未通过，或 CLI 捕获到文件系统等操作系统错误。
- `1` 表示 `profile simulate` 的模拟报告未通过。

`doctor` 返回诊断命令自身的退出码。

## 示例

```sh
python -m repo_offline_sync.cli media verify /mnt/updates --skip-git-bundle-check
python -m repo_offline_sync.cli media diff ./pkg-a ./pkg-b --md-out ./diff.md
python -m repo_offline_sync.cli media stats /mnt/updates --json
python -m repo_offline_sync.cli media retention /mnt/updates --budget-mb 2048 --reserve-pct 20
python -m repo_offline_sync.cli media prune /mnt/updates --dry-run --md-out ./prune.md
python -m repo_offline_sync.cli doctor ./repo --media /mnt/updates --deep-media
python -m repo_offline_sync.cli profile simulate ./repo --fail-phase post_deploy --json
```

## `media audit-bundles`

使用 `--md-out <PATH>` 将审计报告写入指定的 UTF-8 Markdown 文件，必要时会创建父目录。终端继续输出文本，指定 `--json` 时输出 JSON。
