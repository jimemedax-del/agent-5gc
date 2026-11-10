"""Regression for percentage suffixes that previously passed zero-loss checks."""
import importlib.util
from pathlib import Path
import unittest

ROOT=Path(__file__).resolve().parents[1]
s=importlib.util.spec_from_file_location('tested_ping_evidence',ROOT/'scripts/ping-evidence.py')
p=importlib.util.module_from_spec(s);s.loader.exec_module(p)


class PingEvidenceTests(unittest.TestCase):
    def test_real_zero_loss_summaries(self):
        for value in ('5 packets transmitted, 5 received, 0% packet loss, time 802ms',
                      '3 packets transmitted, 3 packets received, 0.0% packet loss'):
            self.assertTrue(p.zero_packet_loss(value))

    def test_nonzero_percentages_and_inconsistent_counts_fail(self):
        for loss,received in ((20,4),(40,3),(60,2),(80,1),(100,0),(33.33,2)):
            with self.subTest(loss=loss):self.assertFalse(p.zero_packet_loss(f'5 packets transmitted, {received} received, {loss}% packet loss'))
        self.assertFalse(p.zero_packet_loss('5 packets transmitted, 4 received, 0% packet loss'))

    def test_unknown_or_empty_evidence_is_not_a_success(self):
        for text in ('','0% packet loss','0 packets transmitted, 0 received, 0% packet loss','ping failed'):
            self.assertFalse(p.zero_packet_loss(text))


if __name__=='__main__':unittest.main()
