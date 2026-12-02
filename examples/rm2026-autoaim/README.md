# RM2026-AutoAim 离线部署配置

[profile.example.json](profile.example.json) 展示了如何配置 CMake 构建、systemd 服务以及跨版本保留的 `logs/`。先按 [中文上手教程](../../docs/QUICKSTART.zh-CN.md) 执行 `profile init` 和 `profile set`，填入目标机配对信息。再根据样例把部署设置合并到 `profile show` 显示的 Profile 文件，保留工具生成的仓库标识和代数。

1. 将 `service_user`、`destination` 和 `service_unit` 换成目标机的实际账号、部署软链和服务名。让 unit 的 `ExecStart` 通过部署软链启动程序，并确认构建账号可写发布目录、服务账号可写持久目录。
2. 在 `actions.post_activate` 中添加激活后动作，例如 `{"name":"publish-config","argv":["/bin/sh","deploy/publish-config.sh"],"timeout":30}`。把脚本提交到应用仓库。可用 `ROS_SYNC_RELEASE_DIR` 定位新版工作区，用 `ROS_SYNC_DESTINATION` 定位部署路径。此时服务尚未启动，适合准备该版本的运行配置。
3. 在 `actions.health` 中添加启动后的检查，例如 `{"name":"check-service","argv":["systemctl","is-active","--quiet","rm2026-autoaim.service"],"timeout":15}`。需要检查相机初始化或应用就绪状态时，可追加带超时的只读探测脚本。返回非零会按此模板的 `rollback` 策略恢复上一版本。

完成后运行 `profile validate` 和 `package --dry-run`，核对动作、用户和目标路径。用目标端 `status --verbose` 查看动作退出码及输出摘要。
