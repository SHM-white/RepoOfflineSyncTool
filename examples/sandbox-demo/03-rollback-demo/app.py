"""Fail health on demand and record what the real updater restored."""

import json
import os
import sys
from pathlib import Path


def main() -> int:
    phase = os.environ["ROS_SYNC_PHASE"]
    release = Path(os.environ["ROS_SYNC_RELEASE_DIR"])
    destination = Path(os.environ["ROS_SYNC_DESTINATION"])
    version = (release / "version.txt").read_text(encoding="utf-8").strip()
    pending = release / "activation.pending"

    if phase == "post_activate":
        pending.write_text(f"{version}\n", encoding="utf-8")
        print(f"等待健康检查：{pending}")
    elif phase == "health":
        if not destination.is_symlink() or destination.resolve(strict=True) != release:
            raise SystemExit("部署软链没有指向本次发布目录")
        if (release / "health.fail").is_file():
            print(f"{version} 模拟健康故障：检测到 health.fail", file=sys.stderr)
            return 23
        pending.unlink()
        print(f"{version} 健康检查通过")
    elif phase == "post_rollback":
        previous = os.environ["ROS_SYNC_PREVIOUS_RELEASE"]
        active = destination.resolve(strict=True)
        if not previous or not destination.is_symlink() or active != Path(previous).resolve():
            raise SystemExit("回滚后未恢复上一版本")
        pending.unlink(missing_ok=True)
        alert = release / "rollback-alert.json"
        details = {
            "failed_version": version,
            "failed_commit": os.environ["ROS_SYNC_COMMIT"],
            "generation": int(os.environ["ROS_SYNC_GENERATION"]),
            "active_release": str(active),
        }
        alert.write_text(json.dumps(details, indent=2) + "\n", encoding="utf-8")
        print(f"已恢复 {active}，清理临时标记并写入告警：{alert}")
    else:
        raise SystemExit(f"未知阶段：{phase}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
