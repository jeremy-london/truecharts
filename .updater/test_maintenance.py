import datetime as dt
import json
import unittest
from unittest.mock import patch, Mock

import requests
import yaml

import truenas as nas
import update


class MaintenanceTests(unittest.TestCase):
    def test_catalog(self):
        for app in update.apps:
            name, train = app["name"], app["train"]
            with self.subTest(name=name):
                entry = update.catalog[train][name]
                root = update.CHARTS_DIR / train / name
                version = entry["latest_version"]
                record = json.loads((root / "app_versions.json").read_text())[version]
                meta = yaml.safe_load((root / version / "Chart.yaml").read_text())
                self.assertEqual(record["version"], version)
                self.assertEqual(record["human_version"], entry["latest_human_version"])
                for item in [meta, record["chart_metadata"]]:
                    self.assertEqual(item["version"], version)
                    self.assertEqual(
                        str(item["appVersion"]), entry["latest_app_version"]
                    )
                image = yaml.safe_load((root / version / "ix_values.yaml").read_text())[
                    "image"
                ]
                self.assertIsInstance(image["tag"], str)
                if app["check_ver"].get("use_digest"):
                    self.assertRegex(image["tag"], r"@sha256:[a-f0-9]{64}$")

    def test_rebuild_and_repeat(self):
        app = next(a for a in update.apps if a["name"] == "ombi")
        with (
            patch.object(update, "validate_tag_exists", return_value=True),
            patch.object(
                update, "find_latest_semverish_tag", return_value=(None, None)
            ),
            patch.object(update.checkers["dockerhub"], "get_latest_version") as lookup,
        ):
            v = update.catalog["stable"]["ombi"]["latest_app_version"]
            lookup.return_value = Mock(tags=[v, "latest"], digest="sha256:" + "0" * 64)
            changed, before, _ = update.check_version(app)
            self.assertTrue(changed)
            lookup.return_value.digest = before.digest
            self.assertFalse(update.check_version(app)[0])

    def test_registry_failure_is_not_a_missing_tag(self):
        with patch.object(
            update.checkers["dockerhub"].session, "get", side_effect=requests.Timeout
        ):
            with self.assertRaises(requests.Timeout):
                update.validate_tag_exists("example/image", "1.0.0")

    def test_rollout_boundaries(self):
        self.assertTrue(nas.eligible("1.2.3", "1.2.4", "3.0.0", "3.0.1"))
        self.assertTrue(nas.eligible("1.2.3", "1.2.3", "3.0.0", "3.0.1"))
        for target in ["2.0.0", "1.1.0"]:
            self.assertFalse(nas.eligible("1.2.3", target, "3.0.0", "3.0.1"))
        self.assertFalse(nas.eligible("1.2.3", "1.2.4", "3.0.0", "3.1.0"))

    def test_backup_scope(self):
        names = [
            "chartguard-20261201020000",
            "chartguard-20261229200000",
            "manual-20261201020000",
            "auto-2026-12-01_00-00",
        ]
        self.assertEqual(list(nas.expired(names, dt.datetime(2026, 12, 31))), names[:1])

    def test_proxy_restart_only_on_change(self):
        with (
            patch.object(nas, "proxy_ip", return_value="10.0.0.2"),
            patch.object(nas, "ready_pod"),
            patch.object(nas, "wait"),
            patch.object(nas, "check_route"),
            patch.object(nas.time, "sleep"),
            patch.object(nas, "kube") as k,
            patch.object(
                nas, "sab_config", side_effect=["changed", "current", "current"]
            ),
        ):
            nas.reconcile(True)
            nas.reconcile(True)
            k.assert_called_once_with(
                "sabnzbd", "rollout", "restart", "deployment/sabnzbd"
            )

    def test_configuration_changes_require_review(self):
        release = dict(
            name="sample",
            path="/app",
            human_latest_version="1.1.0_3.0.2",
            chart_metadata=dict(version="3.0.1", appVersion="1.0.0"),
            config={"image": {"repository": "example/sample", "tag": "1.0.0"}},
        )
        original = ({}, {}, {"image": {"repository": "example/sample"}})
        old = ("3.0.1", "1.0.0", "1.0.0", original)
        new = ("3.0.2", "1.1.0", "1.1.0", original)
        with patch.object(nas, "chart", side_effect=[old, new]):
            self.assertEqual(
                nas.candidate(nas.Path("/catalog"), release),
                ("3.0.2", "example/sample:1.1.0"),
            )
        modified = (*new[:3], ({"templates/main.yaml": b"changed"}, {}, original[2]))
        with patch.object(nas, "chart", side_effect=[old, modified]):
            with self.assertRaises(ValueError):
                nas.candidate(nas.Path("/catalog"), release)

    def test_upgrade_stops_on_backup_failure(self):
        release = dict(
            name="sample",
            catalog="test",
            catalog_train="stable",
            status="ACTIVE",
            update_available=True,
        )
        config = dict(apps={"sample": "stable"}, catalog="test", dataset="pool/apps")
        with (
            patch.object(
                nas,
                "api",
                side_effect=[
                    None,
                    [{"label": "test", "location": "/catalog"}],
                    [release],
                ],
            ) as api,
            patch.object(
                nas, "candidate", return_value=("1.0.1", "example/image:1.2.3")
            ),
            patch.object(nas, "run", return_value="ONLINE 55"),
            patch.object(nas, "backup", side_effect=RuntimeError("backup failed")),
        ):
            with self.assertRaisesRegex(RuntimeError, "backup failed"):
                nas.deploy(config, True)
            self.assertNotIn(
                "chart.release.upgrade", [call.args[0] for call in api.call_args_list]
            )
