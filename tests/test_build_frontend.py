import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/build_frontend.sh"


class BuildFrontendTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "checkout"
        for directory in ("scripts", "frontend", "web", "review", "bin"):
            (self.root / directory).mkdir(parents=True)
        self.script = self.root / "scripts/build_frontend.sh"
        shutil.copy2(SCRIPT, self.script)
        for path in ("package.json", "package-lock.json", "frontend/status.jsx", "frontend/theme.css"):
            (self.root / path).touch()
        for name, script in {
            "node": "exit 0",
            "npm": '''case "$1 $2" in
                'ci '*) test -f package-lock.json ;;
                'run build')
                    mkdir -p web review
                    echo generated > review/desk.css
                    echo generated > review/desk.js
                    echo generated > web/ui.css
                    case "$RESULT" in
                        failed) exit 1 ;;
                        incomplete) exit 0 ;;
                    esac
                    echo generated > web/ui.js ;;
                *) exit 1 ;;
            esac''',
        }.items():
            tool = self.root / "bin" / name
            tool.write_text(f"#!/bin/sh\n{script}\n")
            tool.chmod(0o755)

    def build(self, result="success"):
        return subprocess.run(
            [self.script], cwd=self.root.parent, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{self.root}/bin:{os.environ['PATH']}", "RESULT": result},
        )

    def test_identical_rebuild_preserves_asset_files(self):
        proc = self.build()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        assets = [self.root / "web" / name for name in ("ui.js", "ui.css")]
        for asset in assets:
            self.assertEqual(asset.read_text(), "generated\n")
            os.utime(asset, ns=(1, 1))
        proc = self.build()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([asset.stat().st_mtime_ns for asset in assets], [1, 1])

    def test_failed_or_incomplete_build_preserves_shipped_pair(self):
        assets = [self.root / "web" / name for name in ("ui.js", "ui.css")]
        for asset in assets:
            asset.write_text("original")
        for result in ("failed", "incomplete"):
            with self.subTest(result=result):
                self.assertNotEqual(self.build(result).returncode, 0)
                self.assertTrue(all(asset.read_text() == "original" for asset in assets))
                self.assertEqual(list(self.root.glob(".frontend-build.*")), [])
