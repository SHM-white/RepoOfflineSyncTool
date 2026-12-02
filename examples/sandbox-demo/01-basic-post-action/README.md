# 01 · 更新后记录部署版本

在工具仓库根目录运行。

```bash
python3 -I examples/sandbox-demo/demo_runner.py --scenario 01 --keep
```

[profile.template.json](profile.template.json) 在 `post_activate` 阶段调用 [app.py](app.py)。脚本读取 `ROS_SYNC_COMMIT`、`ROS_SYNC_GENERATION`、`ROS_SYNC_RELEASE_DIR` 和 `ROS_SYNC_DESTINATION`，把版本和部署信息写入本次发布目录的 `deployment.json`。源仓库的 `version.txt` 由启动器随每次提交生成。

运行后打开 `.demo-workspace/01-basic-post-action/active/deployment.json` 查看 v2，v1 的独立记录还在 `target-state/releases/` 下。`media/offline-update/results/` 保存两代回执，可对照动作完成状态。
