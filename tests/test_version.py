import unittest
from pathlib import Path

from mesh_alerts import __version__


class VersionTests(unittest.TestCase):
    def test_version_is_single_sourced_from_package_attribute(self):
        pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
        # No static version in pyproject that could diverge from the tag;
        # setuptools reads mesh_alerts.__version__ instead.
        self.assertNotRegex(pyproject, r'(?m)^version = "')
        self.assertIn('dynamic = ["version"]', pyproject)
        self.assertIn('version = {attr = "mesh_alerts.__version__"}', pyproject)

    def test_package_version_is_pep440_shaped(self):
        self.assertRegex(
            __version__,
            r"^\d+\.\d+\.\d+(?:[-.]?(?:alpha|beta|rc|a|b)\.?\d+)?$",
        )


if __name__ == "__main__":
    unittest.main()
