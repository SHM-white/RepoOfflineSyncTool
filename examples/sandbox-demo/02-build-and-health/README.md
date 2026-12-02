# 02 · 构建、持久数据和健康检查

在工具仓库根目录运行。

```bash
python3 -I examples/sandbox-demo/demo_runner.py --scenario 02 --keep
```

[profile.template.json](profile.template.json) 将 `data/` 配置为持久路径。目标机先挂接 `data` 软链，再按顺序调用 [app.py](app.py)。

| 阶段 | 动作 |
| --- | --- |
| `preflight` | 确认发布工作区和共享数据目录就绪 |
| `build` | 生成 `build/version.json`，记录版本和完整提交 |
| `pre_activate` | 切换软链前核对构建清单 |
| `post_activate` | 给共享的 `data/activations.jsonl` 追加一条激活通知 |
| `health` | 检查 `active` 指向本次发布目录，并通过它读取构建清单 |

打开 `.demo-workspace/02-build-and-health/active/`。`build/version.json` 显示 v2，`data/operator-note.txt` 保留了 v1 写入的内容，`data/activations.jsonl` 同时记录 v1 和 v2。共享数据实际位于该场景的 `target-state/persistent/` 下。
