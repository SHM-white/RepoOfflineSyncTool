"""Write the deployment record for the version that was just activated."""

import json
import os
from pathlib import Path


def main() -> None:
    release = Path(os.environ["ROS_SYNC_RELEASE_DIR"])
    record = {
        "version": (release / "version.txt").read_text(encoding="utf-8").strip(),
        "commit": os.environ["ROS_SYNC_COMMIT"],
        "generation": int(os.environ["ROS_SYNC_GENERATION"]),
        "release_dir": str(release),
        "destination": os.environ["ROS_SYNC_DESTINATION"],
    }
    output = release / "deployment.json"
    output.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print(f"已记录 {record['version']} 部署：{output}")


if __name__ == "__main__":
    main()
