"""Release version facts must agree across source, package and install docs."""

from __future__ import annotations

import re
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

import quantide
import quantide.storage_versions as storage_versions
from quantide.storage_versions import VersionInfo, get_version_info

ROOT = Path(__file__).resolve().parents[2]
MINIMUM_RELEASE = (0, 6, 0)


def _pyproject_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as stream:
        return tomllib.load(stream)["tool"]["poetry"]["version"]


class ReleaseVersionSurfaceTest(unittest.TestCase):
    def test_pyproject_package_and_install_docs_share_one_release_version(self) -> None:
        release_version = _pyproject_version()
        native_installation = (ROOT / "docs/native-installation.md").read_text(
            encoding="utf-8"
        )

        self.assertGreaterEqual(
            tuple(int(part) for part in release_version.split(".")), MINIMUM_RELEASE
        )
        self.assertEqual(quantide.__version__, release_version)
        self.assertIn(
            f"millionaire-{release_version}-macos-arm64.tar.gz", native_installation
        )
        self.assertIn(
            f"millionaire-{release_version}-macos-arm64.pkg", native_installation
        )
        self.assertIn(
            f"millionaire-{release_version}-ubuntu-amd64.deb", native_installation
        )
        self.assertIn(
            f"millionaire-{release_version}-windows-x64.exe", native_installation
        )
        self.assertIn("只有 Release 实际列出这些文件时才使用", native_installation)

        documented = set(re.findall(r"millionaire-(\d+\.\d+\.\d+)-", native_installation))
        self.assertEqual(documented, {release_version})

    def test_version_info_uses_runtime_version_and_storage_constants(self) -> None:
        release_version = _pyproject_version()
        with patch.object(
            storage_versions, "get_runtime_version", return_value=release_version
        ):
            info = get_version_info()

        self.assertIsInstance(info, VersionInfo)
        self.assertEqual(info.app_version, release_version)
        self.assertEqual(info.db_schema_version, 1)
        self.assertEqual(info.config_version, 1)
        self.assertEqual(info.data_layout_version, 1)
        self.assertEqual(info.plugin_api_version, 1)
        self.assertEqual(info.model_format_version, 1)
        self.assertEqual(info.cli_schema_version, "1.0")


if __name__ == "__main__":
    unittest.main()
