import subprocess
import sys
import unittest
from judge_tmpdir import requires_cli
from test_judge_cli import ROOT


@requires_cli
class HelpTests(unittest.TestCase):
    def test_assess_help_describes_input_receipt_and_failures(self):
        result = subprocess.run([sys.executable, '-B', str(ROOT / 'bin/judge'), 'assess', '--help'],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0)
        for word in ('schema', 'work_id', 'purpose', 'revision', 'request', 'receipt',
                     'run_id', 'Exit codes'):
            with self.subTest(word=word):
                self.assertIn(word, result.stdout)

    def test_check_help_describes_receipt_and_exit_codes(self):
        result = subprocess.run([sys.executable, '-B', str(ROOT / 'bin/judge'), 'check', '--help'],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0)
        self.assertIn('--assessment ASSESSMENT', result.stdout)
        self.assertIn('--receipt RECEIPT', result.stdout)
        self.assertIn('Exit codes', result.stdout)
