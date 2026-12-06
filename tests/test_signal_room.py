from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


collect = load_module("signal_room_collect", ROOT / "scripts" / "collect_state.py")
build = load_module("signal_room_build", ROOT / "scripts" / "build_dist.py")
refresh = load_module("signal_room_refresh", ROOT / "scripts" / "refresh_deploy.py")


def command(stdout: str, *, ok: bool = True, returncode: int | None = 0):
    return {"ok": ok, "command": ["hermes"], "returncode": returncode, "stdout": stdout, "stderr": ""}


def write_checked_dist(root: Path, html_extra: str) -> Path:
    app = root / "app"
    app.mkdir()
    (app / "app.js").write_text("console.log('ok');\n", encoding="utf-8")
    (app / "style.css").write_text("body { color: black; }\n", encoding="utf-8")
    js = hashlib.sha256((app / "app.js").read_bytes()).hexdigest()[:12]
    css = hashlib.sha256((app / "style.css").read_bytes()).hexdigest()[:12]
    (app / "index.html").write_text(
        "<!doctype html>\n"
        f'<link rel="stylesheet" href="./style.css?v={css}">\n'
        f'<script src="./app.js?v={js}"></script>\n'
        f"{html_extra}\n",
        encoding="utf-8",
    )
    dist = root / "dist"
    (dist / "app").mkdir(parents=True)
    (dist / "data").mkdir()
    for name in ("index.html", "app.js", "style.css"):
        (dist / "app" / name).write_text((app / name).read_text(encoding="utf-8"), encoding="utf-8")
    (dist / "index.html").write_text('<!doctype html><a href="./app/">open</a>\n', encoding="utf-8")
    (dist / "CNAME").write_text("arcade.adrianlumley.co\n", encoding="utf-8")
    (dist / "data" / "latest.json").write_text("{}\n", encoding="utf-8")
    data = root / "data"
    data.mkdir()
    (data / "latest.json").write_text(
        json.dumps({"hermes": {"cron_list": {"entries": []}}}),
        encoding="utf-8",
    )
    return dist


class ProbeParsingTests(unittest.TestCase):
    def test_current_launchd_wording_is_up(self) -> None:
        probe = collect.parse_gateway_status(
            command("Gateway is supervised by launchd (PID 76095)"),
            "2026-08-10T08:00:00-04:00",
        )
        self.assertEqual(probe["status"], "up")
        self.assertEqual(probe["reason"], "gateway supervision confirmed")
        self.assertEqual(probe["checked_at"], "2026-08-10T08:00:00-04:00")

    def test_unrecognized_gateway_output_is_unverified(self) -> None:
        probe = collect.parse_gateway_status(command("Gateway state: mysterious"))
        self.assertEqual(probe["status"], "unverified")
        self.assertIn("not recognized", probe["reason"])

    def test_nonzero_gateway_output_is_unverified_even_if_negative(self) -> None:
        probe = collect.parse_gateway_status(command("Gateway is not running", ok=False, returncode=1))
        self.assertEqual(probe["status"], "unverified")

    def test_only_explicit_gateway_negative_is_down(self) -> None:
        probe = collect.parse_gateway_status(command("Gateway is not running"))
        self.assertEqual(probe["status"], "down")

    def test_missing_gateway_command_is_unverified(self) -> None:
        probe = collect.parse_gateway_status(command("", ok=False, returncode=None))
        self.assertEqual(probe["status"], "unverified")
        self.assertEqual(probe["reason"], "hermes command not found")

    def test_scheduler_uses_the_same_tri_state_contract(self) -> None:
        up = collect.parse_cron_status(command("Cron jobs will fire automatically\n2 active job(s)"))
        down = collect.parse_cron_status(command("Cron is not running"))
        unknown = collect.parse_cron_status(command("Scheduler response changed"))
        self.assertEqual((up["status"], down["status"], unknown["status"]), ("up", "down", "unverified"))

    def test_run_history_retention_remains_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            original = collect.RUNS_DIR
            try:
                collect.RUNS_DIR = Path(temp_dir)
                for index in range(30):
                    (collect.RUNS_DIR / f"{index:02d}.json").write_text("{}\n", encoding="utf-8")
                collect.prune_run_history(25)
                self.assertEqual(len(list(collect.RUNS_DIR.glob("*.json"))), 25)
            finally:
                collect.RUNS_DIR = original

    def test_public_payload_removes_all_private_entry_fields(self) -> None:
        payload = {
            "generated_at": "2026-08-10T08:00:00-04:00",
            "hermes": {
                "gateway": {"status": "up", "reason": "/Users/private", "checked_at": "2026-08-10T08:00:00-04:00", "pid": 12345},
                "cron": {"status": "up", "reason": "provider auth detail", "checked_at": "2026-08-10T08:00:00-04:00"},
                "cron_list": {"count": 1, "entries": [{"name": "fixture-private-routine", "id": "deadbeef", "workdir": "/Users/private", "next_run": "raw output"}]},
            },
            "repo": {"branch": "codex/signal-room", "head": "abc1234", "clean": True, "changed_files": 0},
        }
        public = build.safe_payload(payload)
        rendered = str(public)
        for secret in ("fixture-private-routine", "codex/signal-room", "/Users/private", "12345", "deadbeef", "abc1234", "provider auth detail", "raw output"):
            self.assertNotIn(secret, rendered)
        self.assertNotIn("branch", public["repo"])
        self.assertEqual(public["hermes"]["gateway"]["status"], "up")
        self.assertEqual(public["hermes"]["cron_list"]["entries"][0]["state"], "unknown")

    def test_public_probe_rejects_invalid_checked_at(self) -> None:
        probe = build.public_probe({"status": "up", "checked_at": "not-a-date"}, "gateway")
        self.assertIsNone(probe["checked_at"])


class PublicBuildTests(unittest.TestCase):
    def test_public_assets_are_versioned_from_their_contents(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            app = root / "app"
            app.mkdir()
            source_html = """<!doctype html>
<link rel="stylesheet" href="./style.css">
<script src="./app.js"></script>
"""
            (app / "index.html").write_text(source_html, encoding="utf-8")
            (app / "app.js").write_text("console.log('first');\n", encoding="utf-8")
            (app / "style.css").write_text("body { color: red; }\n", encoding="utf-8")
            data = root / "data" / "latest.json"
            data.parent.mkdir()
            data.write_text(
                json.dumps({"hermes": {"cron_list": {"entries": []}}}),
                encoding="utf-8",
            )

            original = (build.APP, build.DATA, build.DIST, refresh.DIST)
            try:
                build.APP, build.DATA, build.DIST = app, data, root / "dist"
                refresh.DIST = build.DIST
                build.main()
                first_html = (build.DIST / "app" / "index.html").read_text(encoding="utf-8")

                js_token = hashlib.sha256((app / "app.js").read_bytes()).hexdigest()[:12]
                css_token = hashlib.sha256((app / "style.css").read_bytes()).hexdigest()[:12]
                self.assertIn(f' src="./app.js?v={js_token}"', first_html)
                self.assertIn(f' href="./style.css?v={css_token}"', first_html)
                self.assertEqual((app / "index.html").read_text(encoding="utf-8"), source_html)

                (app / "app.js").write_text("console.log('second');\n", encoding="utf-8")
                (app / "style.css").write_text("body { color: blue; }\n", encoding="utf-8")
                build.main()
                second_html = (build.DIST / "app" / "index.html").read_text(encoding="utf-8")

                second_tokens = re.findall(r"(?:app\.js|style\.css)\?v=([0-9a-f]{12})", second_html)
                self.assertEqual(len(second_tokens), 2)
                self.assertNotIn(js_token, second_tokens)
                self.assertNotIn(css_token, second_tokens)
                refresh.validate_dist()

                public_index = build.DIST / "app" / "index.html"
                public_index.write_text(re.sub(r"app\.js\?v=[0-9a-f]{12}", "app.js", second_html), encoding="utf-8")
                with self.assertRaisesRegex(SystemExit, "unversioned public asset"):
                    refresh.validate_dist()

                public_index.write_text(
                    re.sub(r"app\.js\?v=[0-9a-f]{12}", "missing.js?v=000000000000", second_html),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(SystemExit, "referenced file does not exist"):
                    refresh.validate_dist()
            finally:
                build.APP, build.DATA, build.DIST, refresh.DIST = original

    def test_dist_rejects_routine_names_from_the_source_snapshot(self) -> None:
        missed = "rogue-personal-site-loop"
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            app = root / "app"
            app.mkdir()
            (app / "index.html").write_text(
                '<!doctype html>\n<link rel="stylesheet" href="./style.css">\n<script src="./app.js"></script>\n',
                encoding="utf-8",
            )
            (app / "app.js").write_text("console.log('ok');\n", encoding="utf-8")
            (app / "style.css").write_text("body { color: black; }\n", encoding="utf-8")
            data = root / "data" / "latest.json"
            data.parent.mkdir()
            data.write_text(
                json.dumps(
                    {
                        "generated_at": "2026-08-10T08:00:00-04:00",
                        "hermes": {"cron_list": {"entries": [{"name": missed, "state": "active"}]}},
                        "repo": {"clean": True},
                    }
                ),
                encoding="utf-8",
            )
            original = (build.APP, build.DATA, build.DIST, refresh.DIST)
            try:
                build.APP, build.DATA, build.DIST = app, data, root / "dist"
                refresh.DIST = build.DIST
                build.main()
                public_html = build.DIST / "app" / "index.html"
                self.assertNotIn(missed, public_html.read_text(encoding="utf-8"))
                refresh.validate_dist()
                public_html.write_text(public_html.read_text(encoding="utf-8") + missed + "\n", encoding="utf-8")
                with self.assertRaises(SystemExit) as caught:
                    refresh.validate_dist()
                message = str(caught.exception)
                self.assertIn("routine name from the source snapshot is in app/index.html", message)
                self.assertNotIn(missed, message)
            finally:
                build.APP, build.DATA, build.DIST, refresh.DIST = original

    def test_dist_rejects_the_static_routine_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            dist = write_checked_dist(root, "<!-- rogue-knowledge-retired -->")
            (root / "data" / "latest.json").write_text(
                json.dumps({"hermes": {"cron_list": {"entries": [{"name": "rogue-personal-site-loop"}]}}}),
                encoding="utf-8",
            )
            original = refresh.DIST
            try:
                refresh.DIST = dist
                with self.assertRaises(SystemExit) as caught:
                    refresh.validate_dist()
                message = str(caught.exception)
                self.assertIn("app/index.html", message)
                self.assertIn("rogue-knowledge-", message)
                self.assertNotIn("rogue-knowledge-retired", message)
            finally:
                refresh.DIST = original

    def test_dist_rejects_a_snapshot_without_the_expected_shape(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            dist = write_checked_dist(root, "<!-- knowledge base -->")
            source = root / "data" / "latest.json"
            original = refresh.DIST
            try:
                refresh.DIST = dist
                source.write_text("{}\n", encoding="utf-8")
                with self.assertRaisesRegex(SystemExit, "hermes must be an object"):
                    refresh.validate_dist()
                source.write_text(
                    json.dumps({"hermes": {"cron_list": {"entries": "active"}}}),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(SystemExit, "entries must be a list"):
                    refresh.validate_dist()
                source.write_text(
                    json.dumps({"hermes": {"cron_list": {"entries": ["active"]}}}),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(SystemExit, r"entries\[0\] must be an object"):
                    refresh.validate_dist()
                source.write_text(
                    json.dumps({"hermes": {"cron_list": {"entries": [{"name": 12}]}}}),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(SystemExit, r"entries\[0\].name must be a string"):
                    refresh.validate_dist()
                source.unlink()
                with self.assertRaisesRegex(SystemExit, "source snapshot missing"):
                    refresh.validate_dist()
            finally:
                refresh.DIST = original

    def test_dist_accepts_an_empty_entry_list(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            dist = write_checked_dist(root, "<!-- knowledge base gateway Morning systems review -->")
            source = root / "data" / "latest.json"
            source.write_text(
                json.dumps(
                    {
                        "hermes": {
                            "cron_list": {
                                "entries": [
                                    {},
                                    {"name": "gateway"},
                                    {"name": "Morning systems review"},
                                ]
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            original = refresh.DIST
            try:
                refresh.DIST = dist
                refresh.validate_dist()
            finally:
                refresh.DIST = original


class RetiredSurfaceTests(unittest.TestCase):
    def test_retired_arcade_surfaces_stay_deleted(self) -> None:
        retired = (
            "variants",
            "variant-previews",
            "scripts/arcade_theme.py",
            "scripts/render_preview.py",
            "scripts/render_status_card.py",
            "agent-arcade-preview.png",
            "agent-arcade-status.png",
        )
        present = [path for path in retired if (ROOT / path).exists()]
        self.assertEqual(present, [])
        contract = (ROOT / ".agent" / "contribution-contract.json").read_text(encoding="utf-8")
        self.assertNotIn("variants/", contract)
        self.assertNotIn("variant-previews/", contract)


if __name__ == "__main__":
    unittest.main()
