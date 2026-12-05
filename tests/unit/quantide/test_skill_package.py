"""Official Agent skill packaging, version binding and doctor exposure."""

from __future__ import annotations

import io
import json
import tarfile
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path

from quantide.service.skill_cli import (
    SKILL_FILE_NAME,
    packaged_skill_file,
    read_skill_facts,
)
from quantide.service.upgrade_cli import doctor_payload
from quantide.storage_versions import PLUGIN_API_VERSION, get_version_info
from scripts import build_installer, validate_release_artifacts

ROOT = Path(__file__).resolve().parents[3]
SKILL_ID = "millionaire-factor-mining"
SOURCE_SKILL = ROOT / "skills" / SKILL_ID / SKILL_FILE_NAME
MIRROR_SKILL = ROOT / ".github" / "skills" / SKILL_ID / SKILL_FILE_NAME


def _release_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as stream:
        return tomllib.load(stream)["tool"]["poetry"]["version"]


class RepositorySkillCopiesTest(unittest.TestCase):
    def test_repository_and_mirror_skill_files_are_byte_identical(self):
        self.assertTrue(SOURCE_SKILL.is_file())
        self.assertTrue(MIRROR_SKILL.is_file())

        self.assertEqual(SOURCE_SKILL.read_bytes(), MIRROR_SKILL.read_bytes())
        self.assertEqual(SOURCE_SKILL.read_bytes(), packaged_skill_file().read_bytes())

    def test_frontmatter_versions_bind_to_release_and_plugin_contract(self):
        facts = read_skill_facts(SOURCE_SKILL)

        self.assertEqual(facts.skill_id, SKILL_ID)
        self.assertEqual(facts.skill_version, _release_version())
        self.assertIsNotNone(facts.plugin_api_version)
        assert facts.plugin_api_version is not None
        self.assertLessEqual(facts.plugin_api_version, PLUGIN_API_VERSION)
        self.assertEqual(facts.plugin_api_version, PLUGIN_API_VERSION)

    def test_source_skill_directory_matches_embedded_package_resource(self):
        source_dir = ROOT / "skills" / SKILL_ID
        package_dir = ROOT / "quantide" / "skills" / SKILL_ID

        self.assertEqual(
            sorted(path.name for path in source_dir.iterdir()),
            sorted(path.name for path in package_dir.iterdir()),
        )


class WheelPackagingTest(unittest.TestCase):
    def test_wheel_declaration_ships_embedded_skill(self):
        with (ROOT / "pyproject.toml").open("rb") as stream:
            packages = tomllib.load(stream)["tool"]["poetry"]["packages"]

        self.assertEqual(packages, [{"include": "quantide"}])
        self.assertTrue((ROOT / "quantide" / "skills" / SKILL_ID / SKILL_FILE_NAME).is_file())

    def test_native_payload_stages_a_read_only_skill_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            payload = Path(directory) / "payload"
            payload.mkdir()

            build_installer.stage_skills(payload)

            staged = payload / "skills" / SKILL_ID / SKILL_FILE_NAME
            self.assertEqual(staged.read_bytes(), SOURCE_SKILL.read_bytes())
            self.assertEqual(staged.stat().st_mode & 0o222, 0)
            self.assertNotEqual(staged.parent.stat().st_mode & 0o200, 0)

    def test_missing_skill_source_blocks_packaging(self):
        with tempfile.TemporaryDirectory() as directory:
            payload = Path(directory) / "payload"
            payload.mkdir()
            original = build_installer.ROOT
            build_installer.ROOT = Path(directory) / "checkout"
            try:
                with self.assertRaisesRegex(ValueError, "Missing official Agent skill"):
                    build_installer.stage_skills(payload)
            finally:
                build_installer.ROOT = original

    def test_wheel_source_verification_covers_the_embedded_skill(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module = root / "quantide/module.py"
            module.parent.mkdir()
            module.write_text("VALUE = 1\n", encoding="utf-8")
            skill = root / "quantide/skills" / SKILL_ID / SKILL_FILE_NAME
            skill.parent.mkdir(parents=True)
            skill.write_bytes(SOURCE_SKILL.read_bytes())
            wheel = root / "same-version.whl"
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.write(module, "quantide/module.py")
                archive.write(skill, f"quantide/skills/{SKILL_ID}/{SKILL_FILE_NAME}")
            original = build_installer.ROOT
            build_installer.ROOT = root
            try:
                build_installer.verify_wheel_source(wheel)
                skill.write_bytes(b"stale\n")
                with self.assertRaisesRegex(ValueError, "differs from current source"):
                    build_installer.verify_wheel_source(wheel)
            finally:
                build_installer.ROOT = original


class ReleaseArtifactSkillTest(unittest.TestCase):
    def _wheel(self, path: Path, content: bytes) -> None:
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(f"quantide/skills/{SKILL_ID}/{SKILL_FILE_NAME}", content)

    def test_release_validation_requires_the_embedded_skill(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good = root / "good.whl"
            self._wheel(good, SOURCE_SKILL.read_bytes())
            self.assertEqual(validate_release_artifacts._skill_errors(good), [])

            missing = root / "missing.whl"
            with zipfile.ZipFile(missing, "w") as archive:
                archive.writestr("quantide/__init__.py", "")
            self.assertTrue(validate_release_artifacts._skill_errors(missing))

            stale = root / "stale.whl"
            self._wheel(stale, b"---\nname: millionaire-factor-mining\n---\n")
            errors = validate_release_artifacts._skill_errors(stale)
            self.assertTrue(errors)
            self.assertIn("skill_version", errors[0])

            wrong_path = root / "wrong-path.whl"
            with zipfile.ZipFile(wrong_path, "w") as archive:
                archive.writestr(f"skills/{SKILL_ID}/{SKILL_FILE_NAME}", SOURCE_SKILL.read_bytes())
            self.assertTrue(validate_release_artifacts._skill_errors(wrong_path))

    def test_source_archive_skill_is_accepted_with_its_version_prefix(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "millionaire-0.6.0.tar.gz"
            with tarfile.open(source, "w:gz") as archive:
                payload = SOURCE_SKILL.read_bytes()
                member = tarfile.TarInfo(
                    f"millionaire-0.6.0/quantide/skills/{SKILL_ID}/{SKILL_FILE_NAME}"
                )
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))

            self.assertEqual(validate_release_artifacts._skill_errors(source), [])


class SkillVersionExposureTest(unittest.TestCase):
    def test_version_info_reads_the_shipped_skill(self):
        facts = get_version_info()

        self.assertEqual(facts.skill_version, _release_version())

    def test_doctor_json_reports_the_skill_version(self):
        with tempfile.TemporaryDirectory() as directory:
            config_home = Path(directory) / "config"
            config_home.mkdir()

            payload, _exit_code = doctor_payload(config_home=config_home)

        rendered = json.dumps(payload)
        self.assertEqual(payload["data"]["versions"]["skill"], _release_version())
        self.assertNotIn("SKILL_OUTDATED", rendered)
        self.assertEqual(payload["data"]["app_version"], _release_version())


if __name__ == "__main__":
    unittest.main()
