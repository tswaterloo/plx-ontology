"""file_build starts bwrap through the same cap-dropping prefix as ask_shell (the API service
holds an ambient capability; non-setuid bwrap refuses to start with one)."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from operating import ask_shell
from operator_api import file_build


class FileBuildCaps(unittest.TestCase):
    def test_command_starts_with_setpriv_prefix(self):
        seen = {}

        class Proc:
            returncode = 0
            def poll(self):
                return 0
            def wait(self, timeout=None):
                return 0

        def popen(cmd, **kw):
            seen["cmd"] = list(cmd)
            return Proc()

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(file_build.shutil, "which", return_value="/usr/bin/bwrap"), \
                mock.patch.object(file_build, "_scope", return_value=False), \
                mock.patch.object(file_build.subprocess, "Popen", side_effect=popen):
            try:
                file_build.run(Path(d), ["true"])
            except Exception:
                pass
        cmd = seen["cmd"]
        n = len(ask_shell.LAUNCH)
        self.assertEqual(cmd[:n], list(ask_shell.LAUNCH))
        self.assertEqual(cmd[0], "/usr/bin/setpriv")
        self.assertIn("--ambient-caps=-all", cmd[:n])
        self.assertEqual(cmd[n], "/usr/bin/bwrap")


if __name__ == "__main__":
    unittest.main()
