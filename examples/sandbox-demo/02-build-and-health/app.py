"""Build a version manifest, log activation and check the deployed files."""

import json
import os
import sys
from pathlib import Path


def main() -> None:
    phase = os.environ["ROS_SYNC_PHASE"]
    release = Path(os.environ["ROS_SYNC_RELEASE_DIR"])
    destination = Path(os.environ["ROS_SYNC_DESTINATION"])
    data = release / "data"
    artifact = release / "build" / "version.json"
    version = (release / "version.txt").read_text(encoding="utf-8").strip()
    record = {"version": version, "commit": os.environ["ROS_SYNC_COMMIT"]}

    if phase == "preflight":
        if Path.cwd() != release or not data.is_symlink() or not data.is_dir():
            raise SystemExit("发布工作区或持久目录未就绪")
        print(f"持久目录已挂接：{data} -> {data.resolve()}")
    elif phase == "build":
        artifact.parent.mkdir(exist_ok=True)
        artifact.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        print(f"已生成构建清单：{artifact}")
    elif phase == "pre_activate":
        if json.loads(artifact.read_text(encoding="utf-8")) != record:
            raise SystemExit("构建清单与本次提交不匹配")
        print(f"切换前已核对 {version} 构建清单")
    elif phase == "post_activate":
        log = data / "activations.jsonl"
        with log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({**record, "event": "activated"}) + "\n")
        print(f"已追加 {version} 激活通知：{log}")
    elif phase == "health":
        if not destination.is_symlink() or destination.resolve(strict=True) != release:
            raise SystemExit("部署软链没有指向本次发布目录")
        deployed = destination / "build" / "version.json"
        if json.loads(deployed.read_text(encoding="utf-8")) != record:
            raise SystemExit("激活路径下的构建清单与本次提交不匹配")
        print(f"{version} 激活软链和构建清单均已就绪")
    else:
        sys.exit(f"未知阶段：{phase}")


if __name__ == "__main__":
    main()
