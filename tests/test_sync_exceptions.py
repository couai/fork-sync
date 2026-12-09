import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from test_sync import CONFIG, ForkApi, releases, sync


def http_error(message, code=404):
    return HTTPError("https://api.github.com/", code, message, {},
                     io.BytesIO(json.dumps({"message": message}).encode()))


class ScopedPolicyTests(unittest.TestCase):
    def test_excluded_exact_ref_is_not_written_and_version_still_created(self):
        client = ForkApi()
        client.target_tags = [{"ref": "refs/tags/latest", "object": {"sha": "old"}}]

        def tagged_api(path, method="GET", data=None):
            if path == "repos/upstream/sample/git/matching-refs/tags/":
                return [
                    {"ref": "refs/tags/latest", "object": {"sha": "new"}},
                    {"ref": "refs/tags/v2", "object": {"sha": "version-tip"}},
                ]
            return client(path, method, data)

        results = []
        policy = {**CONFIG, "ignore_tags": {"couai/sample": ["latest"]}}
        report = sync.sync_repository(
            tagged_api, policy, "sample",
            release_sync=lambda *args, **kw: results.append((args, kw)),
        )
        self.assertEqual(report["branch"]["status"], "synced")
        self.assertEqual(report["tags"]["skipped"], ["refs/tags/latest"])
        self.assertEqual(report["tags"]["created"], 1)
        self.assertEqual(client.target_tags[0]["object"]["sha"], "old")
        self.assertEqual(client.target_tags[1]["ref"], "refs/tags/v2")
        self.assertEqual(results[0][1]["ignored_tags"], {"latest"})

    def test_reims_go_dev_exception_is_repository_and_tag_specific(self):
        from pathlib import Path

        config = json.loads((Path(__file__).resolve().parents[1] / "config.json").read_text())
        rules = config["ignore_tags"]
        for repo, tag, succeeds in (
            ("couai/Reims-Go", "dev", True),
            ("couai/other", "dev", False),
            ("couai/Reims-Go", "v1.0", False),
        ):
            with self.subTest(repo=repo, tag=tag):
                rolling = f"refs/tags/{tag}"
                existing = {rolling: "old-dev"}
                new_tag = "refs/tags/v2.0"

                def api(path, method="GET", data=None):
                    if method == "POST":
                        self.assertEqual(data["ref"], new_tag)
                        existing[data["ref"]] = data["sha"]
                        return {"object": {"sha": data["sha"]}}
                    refs = {rolling: "new-dev", new_tag: "version-tip"} if "upstream/" in path else existing
                    return [{"ref": name, "object": {"sha": sha}} for name, sha in refs.items()]

                ignored = rules.get(repo.lower(), ())
                if succeeds:
                    report = sync.sync_tags(api, "upstream/Reims-Go", repo, ignored_tags=ignored)
                    self.assertEqual(report["skipped"], [rolling])
                    self.assertEqual(existing[new_tag], "version-tip")
                else:
                    with self.assertRaises(RuntimeError):
                        sync.sync_tags(api, "upstream/Reims-Go", repo, ignored_tags=ignored)
                    self.assertNotIn(new_tag, existing)
                self.assertEqual(existing[rolling], "old-dev")

    def test_unrelated_opt_in_preserves_branch_and_runs_release_sync(self):
        client = ForkApi()

        def disconnected_api(path, method="GET", data=None):
            if "/compare/" in path:
                raise http_error("No common ancestor between source and target.")
            return client(path, method, data)

        options = {**CONFIG, "allow_unrelated_branches": ["couai/sample"]}
        results = []
        report = sync.sync_repository(
            disconnected_api, options, "sample",
            release_sync=lambda *args: results.append(args),
        )
        self.assertEqual(report["branch"]["status"], "skipped_unrelated_history")
        self.assertIsNone(report["branch"]["behind_by"])
        self.assertFalse(any(path.endswith("/merges") for path, _, _ in client.calls))
        self.assertEqual(report["tags"]["created"], 1)
        self.assertEqual(results, [("upstream/sample", "couai/sample", False)])

    def test_unrelated_opt_in_does_not_hide_other_errors(self):
        client = ForkApi()
        for allow, message, code in (
            (False, "No common ancestor between source and target.", 404),
            (True, "Not Found", 404),
            (True, "No common ancestor between source and target.", 502),
        ):
            with self.subTest(allow=allow, message=message, code=code):
                def failing_api(path, method="GET", data=None):
                    if "/compare/" in path:
                        raise http_error(message, code)
                    return client(path, method, data)
                with self.assertRaises(HTTPError):
                    sync.sync_branch(failing_api, client.repo, allow_unrelated=allow)


class ReleaseExceptionTests(unittest.TestCase):
    def run_releases(self, ignored=("latest",), installer_error=None, dry_run=False, *, rolling="latest", target="couai/sample"):
        def info(i, tag, date):
            return {"id": i, "tag_name": tag, "name": tag, "body": "", "draft": False,
                    "prerelease": False, "published_at": f"2026-01-{date}T00:00:00Z"}

        snapshot = {**info(99, rolling, "03"), "prerelease": rolling == "dev"}
        published = [{**info(1, rolling, "06"), "prerelease": rolling == "dev"},
                     info(2, "v1", "01"), info(3, "v2", "02")]
        asset = {"id": 7, "name": "installer.dmg", "state": "uploaded", "size": 123}
        starter = {"id": 6, "name": "incomplete.snap", "state": "starter", "size": 222}
        calls = []

        def fake_pages(path):
            calls.append(("LIST", path, None))
            return iter({
                "repos/upstream/sample/releases": published,
                f"repos/{target}/releases": [snapshot],
                "repos/upstream/sample/releases/2/assets": [starter],
                "repos/upstream/sample/releases/3/assets": [asset],
                f"repos/{target}/releases/103/assets": [],
            }[path])

        def fake_api(path, method="GET", data=None):
            calls.append((method, path, data))
            if method == "POST":
                self.assertEqual(data["tag_name"], "v2")
                return {**data, "id": 103}
            if method == "PATCH":
                return data
            return {"object": {"sha": "matching-tag"}}

        def fake_optional(path):
            if path.endswith(f"/git/ref/tags/{rolling}"):
                raise AssertionError("ignored tag should not be looked up")
            if "/git/ref/tags/" in path:
                return {"object": {"sha": "matching-tag"}}
            return {"tag_name": "v2" if rolling == "dev" else rolling} if path.startswith("repos/upstream/") else None

        with patch.object(releases, "pages", fake_pages), \
             patch.object(releases, "api", fake_api), \
             patch.object(releases, "optional", fake_optional), \
             patch.object(releases, "download") as download, \
             patch.object(releases, "upload") as upload:
            download.side_effect = installer_error
            download.return_value = "sha256:test"
            upload.return_value = {"size": 123, "digest": "sha256:test"}
            stats = releases.sync_releases("upstream/sample", target, dry_run,
                                           ignored_tags=ignored)
            attempted = [c.args[0]["name"] for c in download.call_args_list]
            self.assertEqual(upload.call_count, 0 if dry_run else 1)
        return stats, calls, attempted

    def test_ignored_release_and_starter_do_not_block_newer_installer(self):
        report, calls, attempted = self.run_releases()
        self.assertEqual(report["releases_skipped"], 2)
        self.assertEqual(report["incomplete_assets_skipped"], 1)
        self.assertEqual(report["assets_uploaded"], 1)
        self.assertEqual(attempted, ["installer.dmg"])
        self.assertEqual([d["make_latest"] for m, _, d in calls if m == "PATCH"], ["true"])

    def test_reims_go_dev_release_is_untouched_and_numbered_release_publishes(self):
        report, calls, attempted = self.run_releases(
            ignored=("dev",), rolling="dev", target="couai/Reims-Go",
        )
        self.assertEqual(report["releases_skipped"], 2)
        self.assertEqual(report["releases_created"], 1)
        self.assertEqual(attempted, ["installer.dmg"])
        self.assertEqual([(p, d["make_latest"]) for m, p, d in calls if m == "PATCH"],
                         [("repos/couai/Reims-Go/releases/103", "true")])
        self.assertTrue(all("/releases/99" not in p for _, p, _ in calls))

    def test_genuine_uploaded_asset_error_still_fails(self):
        with self.assertRaises(HTTPError):
            self.run_releases(installer_error=http_error("Not Found"))

    def test_dry_run_has_no_writes_or_downloads(self):
        report, calls, attempted = self.run_releases(dry_run=True)
        self.assertEqual(report["incomplete_assets_skipped"], 1)
        self.assertEqual(attempted, [])
        self.assertTrue(all(method in ("LIST", "GET") for method, _, _ in calls))
