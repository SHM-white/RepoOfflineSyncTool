import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from repo_offline_sync.retention_planner import format_retention_plan, plan_retention


class RetentionPlannerTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.mount = Path(temp.name)
        self.media = self.mount / "offline-update"
        self.media.mkdir()

    def _write(self, relative_path: str, contents: bytes) -> int:
        path = self.media / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        return path.write_bytes(contents)

    def _write_json(self, relative_path: str, **fields: object) -> int:
        return self._write(relative_path, json.dumps(fields).encode("utf-8"))

    def _package(self, name: str, repo: str, generation: int, payload_bytes: int = 100) -> int:
        directory = f"inbox/pkg-{name}"
        return self._write_json(f"{directory}/manifest.json", root_repo_id=repo, generation=generation) + (
            self._write(f"{directory}/objects/payload", b"x" * payload_bytes)
        )

    def test_exact_bytes_by_category_and_repo(self) -> None:
        alpha = self._package("renamed-01", "alpha-repo", 1, 11)
        alpha += self._write("inbox/pkg-renamed-01/READY.json", b"{}")
        beta = self._write("inbox/pkg-beta-02/manifest.json", b"{broken")
        beta += self._write("inbox/pkg-beta-02/payload", b"12345")
        linked = self._write_json("results/linked.json", package_id="renamed-01")
        explicit = self._write_json("results/explicit.json", root_repo_id="beta")
        unreadable = self._write("results/other.json", b"{broken")
        staged = self._write_json("staging/pkg-draft.partial/manifest.json", root_repo_id="alpha-repo")
        staged += self._write("staging/pkg-draft.partial/nested/partial", b"abc")
        fallback = self._write("staging/pkg-beta-draft.partial/payload", b"defg")
        loose = self._write("staging/scratch", b"123456")
        self._write("inbox/notes", b"ignore")
        self._write("results/debug.log", b"ignore")
        self._write("media.json", b"ignore")

        plan = plan_retention(self.mount, total_budget_bytes=1000)

        self.assertEqual(plan.inbox_bytes, alpha + beta)
        self.assertEqual(plan.results_bytes, linked + explicit + unreadable)
        self.assertEqual(plan.staging_bytes, staged + fallback + loose)
        self.assertEqual(plan.bytes_by_repo, {"alpha-repo": alpha + linked + staged, "beta": beta + explicit + fallback})
        self.assertEqual(plan.unattributed_bytes, unreadable + loose)
        self.assertEqual(plan.used_bytes, sum(plan.bytes_by_repo.values()) + plan.unattributed_bytes)
        self.assertEqual(plan.usable_budget_bytes, 850)
        self.assertEqual(plan.free_bytes, 850 - plan.used_bytes)

    def test_recommendation_leaves_room_for_another_package(self) -> None:
        for generation in range(1, 6):
            package_bytes = self._package(f"alpha-{generation}", "alpha", generation)
        overhead = self._write("results/result.json", b"{}") + self._write("staging/temp", b"abc")

        for capacity, expected in ((2, 1), (3, 2), (4, 3), (6, 5)):
            with self.subTest(capacity=capacity):
                plan = plan_retention(self.media, total_budget_bytes=overhead + capacity * package_bytes, reserve_pct=0)
                self.assertEqual(plan.recommended_keep_packages, expected)
                self.assertEqual(plan.projected_used_bytes_by_keep, {
                    keep: overhead + keep * package_bytes for keep in (1, 2, 3, 5)
                })

        plan = plan_retention(self.media, total_budget_bytes=overhead + 2 * package_bytes - 1, reserve_pct=0)
        self.assertIsNone(plan.recommended_keep_packages)
        self.assertEqual(plan.free_bytes, 0)

    def test_simulation_retains_latest_generation_per_repo(self) -> None:
        old = self._package("alpha-old", "alpha", 1, 1000)
        latest = self._package("alpha-new", "alpha", 2, 10)
        latest += self._package("alpha-copy", "alpha", 2, 20)
        latest += self._package("beta-first", "beta", 1, 30)

        plan = plan_retention(self.media, total_budget_bytes=5000)

        self.assertEqual(plan.projected_used_bytes_by_keep[1], latest)
        self.assertEqual(plan.projected_used_bytes_by_keep[2], latest + old)

    def test_estimated_updates_serialization_and_chinese_summary(self) -> None:
        self._write("inbox/pkg-alpha-01/payload", b"a" * 100)
        self._write("inbox/pkg-alpha-02/payload", b"b" * 101)
        self._write("results/result.json", b"malformed")

        plan = plan_retention(self.media, total_budget_bytes=600)
        data = plan.to_dict()

        self.assertEqual(plan.package_count, 2)
        self.assertEqual(plan.average_package_bytes, 100.5)
        self.assertEqual(plan.free_bytes, 300)
        self.assertEqual(plan.estimated_updates_remaining, 2)
        self.assertEqual(data["estimated_updates_remaining"], 2)
        self.assertEqual(data["recommended_keep_packages"], 5)
        self.assertEqual(data["bytes_by_repo"], {"alpha": 201})
        data["bytes_by_repo"].clear()
        self.assertEqual(plan.bytes_by_repo, {"alpha": 201})
        summary = format_retention_plan(plan)
        self.assertIn("剩余 300 字节", summary)
        self.assertIn("2 次更新", summary)
        self.assertIn("建议使用 --keep-packages 5", summary)

    def test_empty_media_has_no_package_size_estimate(self) -> None:
        plan = plan_retention(self.media, total_budget_bytes=1000)

        self.assertEqual(plan.used_bytes, 0)
        self.assertEqual(plan.package_count, 0)
        self.assertEqual(plan.average_package_bytes, 0.0)
        self.assertEqual(plan.estimated_updates_remaining, 0)
        self.assertIsNone(plan.recommended_keep_packages)
        self.assertIn("暂无可用于估算的更新包大小", format_retention_plan(plan))
