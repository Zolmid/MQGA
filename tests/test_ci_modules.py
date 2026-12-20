import copy
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
import zipfile


SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/ci_modules.py"
spec = importlib.util.spec_from_file_location("ci_modules", SCRIPT)
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


def apk(payload=b"dex-code"):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("AndroidManifest.xml", b"manifest")
        archive.writestr("classes.dex", payload)
    return data.getvalue()


def run(run_id, **changes):
    value = {
        "id": run_id, "status": "completed", "conclusion": "success", "head_branch": "main",
        "head_sha": "a" * 40, "event": "push", "head_repository": {"full_name": "cinit/QAuxiliary"},
        "path": ".github/workflows/push_ci.yml", "created_at": f"2026-11-{run_id:02d}T00:00:00Z",
        "html_url": f"https://github.com/cinit/QAuxiliary/actions/runs/{run_id}",
    }
    value.update(changes)
    return value


def artifact(artifact_id, run_id, name=None, **changes):
    value = {
        "id": artifact_id, "name": name or "QAuxiliary-release-" + "a" * 40 + "-arm64",
        "expired": False, "size_in_bytes": 42,
        "workflow_run": {"id": run_id, "head_sha": "a" * 40},
    }
    value.update(changes)
    return value


class DownloadTests(unittest.TestCase):
    def test_github_redirect_failure_hides_signed_query(self):
        signed = 'Get "https://example.test/archive.zip?sig=private&expiry=123": Forbidden'
        self.assertEqual(ci.redact(signed), 'Get "https://example.test/archive.zip?[REDACTED]": Forbidden')

    def test_official_host_resolution_locks_size_and_digest(self):
        metadata = {"version_name": "9.5.0", "url": "http://example.test/qq.apk",
                    "size_byte": "123", "sha256": "A" * 64}
        with mock.patch.dict(ci.os.environ, {"QQ_LATEST_ENABLE": "true"}, clear=True):
            for digest in ("A" * 64, ""):
                metadata["sha256"] = digest
                response = {"app_detail_records": {"com.tencent.mobileqq": {"apk_all_data": metadata}}}
                with mock.patch.object(ci, "urlopen", return_value=io.StringIO(json.dumps(response))):
                    if not digest:
                        with self.assertRaisesRegex(ci.BuildError, "official version lookup failed"):
                            ci.resolve_qq()
                    else:
                        host, = ci.resolve_qq()
                        self.assertEqual((host["size"], host["digest"]), (123, "sha256:" + "a" * 64))

    def test_transient_failure_retries_locked_url_in_fresh_temporary_files(self):
        url = "https://example.test/qq.apk?token=private"
        payload = apk()
        attempts = []

        def transfer(command, **kwargs):
            output = Path(command[command.index("--output") + 1])
            self.assertEqual(command[-1], url)
            self.assertEqual(destination.read_bytes(), b"previous package")
            if not attempts:
                attempts.append(output)
                output.write_bytes(payload[:5])
                return subprocess.CompletedProcess(command, 28, "200\n")
            self.assertFalse(attempts[-1].exists())
            attempts.append(output)
            if len(attempts) == 2:
                return subprocess.CompletedProcess(command, 22, "429\n12")
            output.write_bytes(payload)
            return subprocess.CompletedProcess(command, 0, "200\n")

        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "qq.apk"
            destination.write_bytes(b"previous package")
            with mock.patch.object(ci.subprocess, "run", side_effect=transfer), \
                    mock.patch.object(ci.time, "sleep") as sleep, \
                    mock.patch("builtins.print") as logs:
                ci.download(url, destination, "QQ", "sha256:" + hashlib.sha256(payload).hexdigest(),
                            len(payload), validate=ci.validate_apk)
            self.assertEqual(sleep.call_count, 2)
            self.assertEqual(sleep.call_args.args, (12,))
            self.assertNotIn("token=private", str(logs.call_args_list))
            self.assertEqual(len(set(attempts)), 3)
            self.assertEqual(destination.read_bytes(), payload)
            self.assertEqual(list(Path(directory).iterdir()), [destination])

    def test_nontransient_errors_leave_previous_file_and_are_not_retried(self):
        url = "https://example.test/qq.apk?token=private"
        for exit_code, status, digest, size, message in (
            (22, 403, None, None, "HTTP 403"),
            (60, 0, None, None, "curl exit 60"),
            (0, 200, None, 100, "size differs"),
            (0, 200, "sha256:" + "0" * 64, None, "digest mismatch"),
            (0, 200, None, None, "corrupt or unreadable APK"),
        ):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as directory:
                destination = Path(directory) / "qq.apk"
                destination.write_bytes(b"previous package")

                def transfer(command, **kwargs):
                    Path(command[command.index("--output") + 1]).write_bytes(b"invalid bytes")
                    return subprocess.CompletedProcess(command, exit_code, f"{status:03}\n")

                with mock.patch.object(ci.subprocess, "run", side_effect=transfer) as curl, \
                        mock.patch.object(ci.time, "sleep") as sleep, \
                        self.assertRaisesRegex(ci.BuildError, message) as error:
                    ci.download(url, destination, "QQ", digest, size, validate=ci.validate_apk)
                curl.assert_called_once()
                sleep.assert_not_called()
                self.assertNotIn("token=private", str(error.exception))
                self.assertEqual(destination.read_bytes(), b"previous package")
                self.assertEqual(list(Path(directory).iterdir()), [destination])


class ModuleInputsTests(unittest.TestCase):
    def test_latest_ci_skips_pr_wrong_branch_and_expired(self):
        runs = [run(8, event="pull_request"), run(7, head_branch="other"), run(6), run(5)]
        calls = []

        def api(endpoint):
            calls.append(endpoint)
            if endpoint == "repos/cinit/QAuxiliary":
                return {"default_branch": "main"}
            if "/workflows/" in endpoint:
                return {"workflow_runs": runs}
            if "/runs/6/" in endpoint:
                return {"artifacts": [artifact(60, 6, expired=True)]}
            if "/runs/5/" in endpoint:
                return {"artifacts": [artifact(50, 5)]}
            self.fail("Unexpected API call " + endpoint)

        source = ci.resolve_ci("QAuxiliary", ci.MODULES["QAuxiliary"], api)
        self.assertEqual(source["run_id"], 5)
        self.assertEqual(source["artifact_id"], 50)
        self.assertFalse(any("/runs/8/" in call or "/runs/7/" in call for call in calls))

    def fake_api(self, *, artifact_available=False, ambiguous=False, api_error=None):
        def api(endpoint):
            if endpoint == "repos/cinit/QAuxiliary":
                return {"default_branch": "main"}
            if "/workflows/" in endpoint:
                if api_error:
                    raise api_error
                return {"workflow_runs": [run(5)]}
            if "/runs/5/" in endpoint:
                values = [artifact(50, 5, expired=not artifact_available)]
                if ambiguous:
                    values.append(artifact(51, 5))
                return {"artifacts": values}
            if endpoint.endswith("/releases/latest"):
                return {"tag_name": "v1.6.1", "id": 5, "html_url": "https://example.test/release",
                        "assets": [{"id": 42, "name": "QAuxv-v1.6.1-arm64.apk", "size": 123,
                                    "browser_download_url": "https://example.test/qa.apk"}]}
            self.fail("Unexpected API call " + endpoint)
        return api

    def test_ci_preferred_and_official_fallback_when_expired(self):
        spec = ci.MODULES["QAuxiliary"]
        source = ci.resolve_module("QAuxiliary", spec, self.fake_api(artifact_available=True))
        self.assertEqual(source["kind"], "upstream-ci")
        source = ci.resolve_module("QAuxiliary", spec, self.fake_api())
        self.assertEqual(source["kind"], "official-release")
        self.assertEqual(source["package"], spec["package"])
        self.assertIn("no unexpired", source["fallback"]["reason"])

    def test_ci_access_denial_can_fallback_but_integrity_ambiguity_cannot(self):
        spec = ci.MODULES["QAuxiliary"]
        api = self.fake_api(api_error=ci.GitHubAPIError("unavailable", 403))
        self.assertEqual(ci.resolve_module("QAuxiliary", spec, api)["kind"], "official-release")
        with self.assertRaisesRegex(ci.BuildError, "multiple matching"):
            ci.resolve_module("QAuxiliary", spec, self.fake_api(artifact_available=True, ambiguous=True))
        with self.assertRaises(ci.GitHubAPIError):
            ci.resolve_module("QAuxiliary", spec, self.fake_api(api_error=ci.GitHubAPIError("server error", 500)))

    def test_download_expiry_fallback_retains_attempted_ci_and_correct_source(self):
        source = {"kind": "upstream-ci", "repo": "cinit/QAuxiliary", "artifact_id": 50}
        fallback = {"kind": "official-release", "url": "https://example.test/qa.apk", "asset_size": 1}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "QAuxiliary.apk"
            with mock.patch.object(ci, "fetch_ci_artifact", side_effect=ci.GitHubAPIError("expired", 410)), \
                    mock.patch.object(ci, "resolve_fallback", return_value=fallback) as choose, \
                    mock.patch.object(ci, "download"), mock.patch.object(ci, "validate_apk"):
                self.assertIs(ci.fetch_module("QAuxiliary", source, path), fallback)
                self.assertEqual(choose.call_args.kwargs["attempted"], source)
            with mock.patch.object(ci, "fetch_ci_artifact", side_effect=ci.BuildError("digest mismatch")), \
                    mock.patch.object(ci, "resolve_fallback") as choose:
                with self.assertRaisesRegex(ci.BuildError, "digest mismatch"):
                    ci.fetch_module("QAuxiliary", source, path)
                choose.assert_not_called()

    def test_ambiguous_artifacts_fail(self):
        with self.assertRaisesRegex(ci.BuildError, "multiple matching"):
            ci.choose_artifact(run(5), [artifact(1, 5), artifact(2, 5)],
                               ci.MODULES["QAuxiliary"]["artifact"])

    def test_exact_qa_legacy_ts_and_impad_release_flavors(self):
        sha = "a" * 40
        qa = [artifact(1, 5, f"QAuxiliary-release-{sha}-universal"),
              artifact(2, 5, f"QAuxiliary-release-{sha}-arm64-symbol"), artifact(3, 5)]
        self.assertEqual(ci.choose_artifact(run(5), qa, ci.MODULES["QAuxiliary"]["artifact"])["id"], 3)
        ts = [artifact(1, 5, f"TSBattery-modern-release-{sha}"),
              artifact(2, 5, f"TSBattery-legacy-debug-{sha}"),
              artifact(3, 5, f"TSBattery-legacy-release-{sha}")]
        self.assertEqual(ci.choose_artifact(run(5), ts, ci.MODULES["TSBattery"]["artifact"])["id"], 3)
        with tempfile.TemporaryDirectory() as directory:
            archive_path, destination = Path(directory) / "artifact.zip", Path(directory) / "module.apk"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("QAuxv-v1.6.1-arm64.apk", apk())
                archive.writestr("QAuxv-v1.6.1-universal.apk", apk(b"other"))
            ci.extract_apk(archive_path, ci.MODULES["QAuxiliary"]["apk_pattern"], destination)
            self.assertEqual(destination.read_bytes(), apk())
            impad_source = {"repo": "NKU100/ImPad", "sha": sha}
            impad_name = "impad-1.1.3-release.apk"
            build = {"commit": sha, "buildType": "release",
                     "sha256": {impad_name: hashlib.sha256(apk()).hexdigest()}}
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr(impad_name, apk())
                archive.writestr("build.json", json.dumps(build))
                archive.writestr("impad-1.1.3-source.tar.gz", b"source archive")
            ci.extract_apk(archive_path, ci.MODULES["ImPad"]["apk_pattern"], destination, impad_source)
            self.assertEqual(destination.read_bytes(), apk())
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("impad-1.1.3-debug.apk", apk())
            with self.assertRaisesRegex(ci.BuildError, "exactly one"):
                ci.extract_apk(archive_path, ci.MODULES["ImPad"]["apk_pattern"], destination, impad_source)

    def test_missing_multiple_empty_or_unsafe_apk_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            path, target = Path(directory) / "artifact.zip", Path(directory) / "module.apk"
            cases = [[], [("mod-a.apk", apk()), ("mod-b.apk", apk())],
                     [("mod-a.apk", b"")], [("../mod-a.apk", apk())], [("mod-a.apk", b"not zip")]]
            for entries in cases:
                with self.subTest(entries=[e[0] for e in entries]):
                    with zipfile.ZipFile(path, "w") as archive:
                        for name, data in entries:
                            archive.writestr(name, data)
                    with self.assertRaises(ci.BuildError):
                        ci.extract_apk(path, "mod-*.apk", target)
            for missing in ("AndroidManifest.xml", "classes.dex"):
                data = io.BytesIO()
                with zipfile.ZipFile(data, "w") as archive:
                    for name in {"AndroidManifest.xml", "classes.dex"} - {missing}:
                        archive.writestr(name, b"value")
                with self.assertRaises(ci.BuildError):
                    ci.validate_apk(data.getvalue())

    def test_patched_apk_must_contain_exact_module_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = apk(b"one"), apk(b"two")
            manifest = root / "modules.json"
            manifest.write_text(json.dumps({"modules": [
                {"name": "one", "sha256": hashlib.sha256(one).hexdigest()},
                {"name": "two", "sha256": hashlib.sha256(two).hexdigest()},
            ]}))
            patched = root / "QQ-lspatched.apk"
            for embedded, succeeds in ([one], False), ([one, apk(b"wrong")], False), ([one, two], True):
                with zipfile.ZipFile(patched, "w") as archive:
                    archive.writestr("AndroidManifest.xml", b"manifest")
                    archive.writestr("classes.dex", b"wrapper")
                    for index, value in enumerate(embedded):
                        archive.writestr(f"assets/lspatch/modules/{index}.apk", value)
                if succeeds:
                    ci.verify_patched(root, manifest)
                else:
                    with self.assertRaisesRegex(ci.BuildError, "embedded module bytes differ"):
                        ci.verify_patched(root, manifest)

    def test_named_preset_and_blank_variants_are_both_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module = apk(b"original-upstream-module")
            manifest = root / "modules.json"
            manifest.write_text(json.dumps({"modules": [
                {"name": "module", "sha256": hashlib.sha256(module).hexdigest()},
            ]}))

            def write_variant(name, embedded):
                with zipfile.ZipFile(root / name, "w") as archive:
                    archive.writestr("AndroidManifest.xml", b"manifest")
                    archive.writestr("classes.dex", b"wrapper")
                    archive.writestr("assets/lspatch/modules/module.apk", embedded)

            write_variant("QQ-9.3.85-42-blank.apk", module)
            write_variant("QQ-9.3.85-42-preset.apk", module)
            ci.verify_patched(root, manifest)
            write_variant("QQ-9.3.85-42-preset.apk", apk(b"modified-module"))
            with self.assertRaisesRegex(ci.BuildError, "preset.apk: embedded module bytes differ"):
                ci.verify_patched(root, manifest)

    def test_no_apk_outputs_fails_instead_of_skipping_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / "modules.json"
            manifest.write_text(json.dumps({"modules": [{"name": "module", "sha256": "a" * 64}]}))
            with self.assertRaisesRegex(ci.BuildError, r"No \*\.apk outputs"):
                ci.verify_patched(root, manifest)

    def test_preset_recipe_changes_participate_in_update_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = {
                "config.yml": "modules: {}\n",
                ".github/scripts/ci_modules.py": "# resolver\n",
                ".github/scripts/ci_presets.py": "# paired builder\n",
                ".github/workflows/main.yml": "name: Release\n",
                "presets/default.json": '{"approved":true}\n',
                "preset-runtime/src/io/github/mqga/preset/Bootstrap.java": "class Bootstrap {}\n",
                "preset-runtime/stubs/example/Bridge.java": "class Bridge {}\n",
            }
            for name, content in files.items():
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
            sources = {"modules": {}, "qq": []}
            original = ci.version_identity(sources, ci.builder_file_hashes(root))
            for name in (
                "presets/default.json", ".github/scripts/ci_presets.py",
                "preset-runtime/src/io/github/mqga/preset/Bootstrap.java",
                "preset-runtime/stubs/example/Bridge.java",
            ):
                with self.subTest(changed=name):
                    (root / name).write_text(files[name] + "changed\n")
                    self.assertNotEqual(original, ci.version_identity(sources, ci.builder_file_hashes(root)))
                    (root / name).write_text(files[name])
            added = root / "preset-runtime/src/io/github/mqga/preset/NewAdapter.java"
            added.write_text("class NewAdapter {}\n")
            self.assertNotEqual(original, ci.version_identity(sources, ci.builder_file_hashes(root)))
            added.unlink()
            self.assertEqual(original, ci.version_identity(sources, ci.builder_file_hashes(root)))
            (root / "presets/default.json").unlink()
            with self.assertRaisesRegex(ci.BuildError, "Required build recipe file is missing"):
                ci.builder_file_hashes(root)

    def test_version_identity_retains_sources_and_builder_but_not_temporary_qq_url(self):
        base = {"modules": {"XAutoDaily": {"sha": "a"}}, "config": {"modules": ["XAutoDaily"]},
                "qq": [{"kind": "latest", "version": "9.3.85", "url": "https://qq.test/a"},
                       {"kind": "custom", "version": "9.3.85", "url": "https://qq.test/custom"}]}
        original = ci.version_identity(base, {"builder": "hash"})
        changed = copy.deepcopy(base)
        changed["qq"][0]["url"] = "https://qq.test/b"
        self.assertEqual(original, ci.version_identity(changed, {"builder": "hash"}))
        for change in ("source", "custom_url", "config", "builder"):
            changed = copy.deepcopy(base)
            files = {"builder": "hash"}
            if change == "source":
                changed["modules"]["XAutoDaily"]["sha"] = "b"
            elif change == "custom_url":
                changed["qq"][1]["url"] += "2"
            elif change == "config":
                changed["config"]["modules"].append("ImPad")
            else:
                files["builder"] = "new"
            self.assertNotEqual(original, ci.version_identity(changed, files))


if __name__ == "__main__":
    unittest.main()
