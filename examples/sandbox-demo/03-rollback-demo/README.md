# 03 · 健康故障与自动回滚

在工具仓库根目录运行。

```bash
python3 -I examples/sandbox-demo/demo_runner.py --scenario 03 --keep
```

[profile.template.json](profile.template.json) 使用 `rollback` 策略。v1 和 v2 正常发布。v3 提交 `health.fail`，`post_activate` 写入 `activation.pending` 后，`health` 发现故障标记，向 stderr 输出原因并退出 23。激活软链恢复到 v2 后，[app.py](app.py) 的 `post_rollback` 会在失败的 v3 发布目录清理临时标记并写入 `rollback-alert.json`。

在 `.demo-workspace/03-rollback-demo/` 查看以下结果。

- `active/version.txt` 显示 v2。
- `target-state/releases/` 下的 v3 目录保留 `rollback-alert.json`，记录失败提交和恢复后的目录。
- `media/offline-update/results/` 下的第 3 代回执为 `failed-rolled-back`。`actions_report` 包含健康失败的退出码和 stderr 摘要，以及成功的 `post_rollback` 动作。启动器也会打印 `status --verbose` 和 `media inspect` 的结果。
