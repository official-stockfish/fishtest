"""Test how the nets backup runs the AWS CLI."""

import os
import subprocess
import sys
import sysconfig
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from utils import aws_nets_sync


class AwsCliTest(unittest.TestCase):
    def test_the_cli_comes_from_this_python_environment(self):
        with patch.dict(os.environ, {}, clear=True):
            config = aws_nets_sync.AwsConfig()
        self.assertEqual(config.bin, Path(sysconfig.get_path("scripts")) / "aws")

    def test_a_command_reads_the_keys_from_this_process_environment(self):
        show_key = "import os; print(os.environ['AWS_ACCESS_KEY_ID'])"
        with patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": "test-access-key-id"}):
            output = aws_nets_sync.execute_aws_command(
                [sys.executable, "-c", show_key],
            )
        self.assertEqual(output, ["test-access-key-id"])

    def test_a_failing_command_raises(self):
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            aws_nets_sync.execute_aws_command(
                [sys.executable, "-c", "import sys; sys.exit(255)"],
            )
        self.assertEqual(raised.exception.returncode, 255)

    def test_a_failed_backup_logs_the_exception_and_exits_1(self):
        refused = subprocess.CalledProcessError(253, "aws")
        with (
            TemporaryDirectory() as nets,
            patch.object(aws_nets_sync, "execute_aws_command", side_effect=refused),
            self.assertLogs(aws_nets_sync.logger) as logs,
            self.assertRaises(SystemExit) as raised,
        ):
            aws_nets_sync.backup_nets_to_aws(Path(nets))
        self.assertEqual(raised.exception.code, 1)
        self.assertFalse(any("End nets backup" in line for line in logs.output))
        self.assertTrue(
            any("Exception during nets backup" in line for line in logs.output)
        )

    def test_the_sync_passes_each_net_pattern_as_an_argument(self):
        config = aws_nets_sync.AwsConfig(bin=Path("aws"))
        with patch.object(aws_nets_sync, "execute_aws_command", return_value=[]) as run:
            aws_nets_sync.sync_aws_directory(Path("nets"), config)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--exclude") + 1], "*")
        self.assertEqual(command[command.index("--include") + 1], "*.nnue.gz")


if __name__ == "__main__":
    unittest.main()
