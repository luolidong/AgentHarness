"""Safety checks for the isolated drill; real replication runs in PostgreSQL CI."""
from contextlib import redirect_stderr
import io
from pathlib import Path
import tempfile
import unittest

from examples.postgres_failover import main


class FailoverSafetyTest(unittest.TestCase):
    def test_requires_isolated_host_confirmation(self):
        with redirect_stderr(io.StringIO()),self.assertRaises(SystemExit) as exc:
            main(["--pg-bin-dir","/nonexistent"])
        self.assertEqual(exc.exception.code,2)

    def test_missing_server_binaries_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp,redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--pg-bin-dir",tmp,"--confirmed-isolated-host"]),1)
            self.assertEqual(list(Path(tmp).iterdir()),[])
