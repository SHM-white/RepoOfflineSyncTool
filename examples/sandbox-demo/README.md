# 本地演示沙盒

在仓库根目录，用普通 Linux 用户运行。Ubuntu 或 WSL 内需要 Python 3.10+ 和系统 Git。

```bash
python3 -I examples/sandbox-demo/demo_runner.py --scenario all --keep
```

| 场景 | 会看到什么 |
| --- | --- |
| [01 · 更新后记录版本](01-basic-post-action/) | v1 全量、v2 增量，以及每个版本的 `deployment.json` |
| [02 · 构建与健康检查](02-build-and-health/) | v1、v2 的构建清单和激活日志，v1 写入的用户数据跨版本保留 |
| [03 · 自动回滚](03-rollback-demo/) | v3 健康故障退出 23，部署恢复到 v2，失败回执和回滚告警留档 |

用 `--scenario 01`、`02` 或 `03` 单独运行。默认工作目录为当前目录下的 `.demo-workspace`。`--workdir PATH` 可指定一个尚不存在的目录，父目录须已存在。WSL 的工作目录请选 Linux 文件系统，例如 `--workdir /tmp/ros-demo`。

每个场景有自己的 `source/`、`target.json`、`target-state/`、`media/`、`xdg/` 和部署软链 `active`。启动器把 `profile.template.json` 合并到完整 Profile，注入当前用户和沙盒路径，并在保存前校验。三个场景都用 `python3 -B app.py` 执行动作，`app.py` 只需可读。启动器通过普通目录模拟介质，复用 Git bundle 构建、目标应用和回执回写，服务单元配置留空。

加 `--keep` 可在结束后打开生成文件。省略它时，成功演示会自动清理，遇到意外错误会保留现场。下列命令清理默认工作目录，自定义目录需传入同一个 `--workdir`。清理前会检查目录归属和演示标记。

```bash
python3 -I examples/sandbox-demo/demo_runner.py --clean
```

原生 Windows 可按 [中文上手教程](../../docs/QUICKSTART.zh-CN.md#windows-开发机打包给-ubuntu) 体验 PowerShell 打包。完整部署和回滚演示请在 WSL 中运行。
