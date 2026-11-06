"""KATMA's public Ops interface, with fake external service launches."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).parents[1]))
import katma_pipeline as katma
from operations import Store


class KatmaTest(unittest.TestCase):
    def test_missing_data_delivers_result_without_claiming_ai_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            state = home / 'job.json'
            (home / 'katma.json').write_text(json.dumps({'state': str(state)}))
            state.write_text(json.dumps({'status': 'pending', 'pending_days': ['2026-04-10'],
                'failure_kind': 'missing_data', 'notifications': [{'key': 'late-1', 'body': 'IDX data is late.'}]}))
            store = Store(home / 'ops.sqlite')
            self.addCleanup(store.close)
            katma.observe(store, home)
            katma.observe(store, home)
            self.assertIsNone(store.claim_repair(katma.TARGET))
            sent = []
            store.deliver(sent.append)
            self.assertEqual(sent, ['IDX data is late.'])
            self.assertIn('2026-04-10', katma.status(home))

    def test_manual_retry_launches_existing_job_and_reports_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            wrapper = home / 'retry.sh'
            (home / 'katma.json').write_text(json.dumps({'state': str(home/'job.json'), 'retry_script': str(wrapper)}))
            with patch('katma_pipeline.subprocess.run') as run:
                run.return_value.returncode = 0
                self.assertIn('started', katma.retry(home))
                run.return_value.returncode = 1
                self.assertIn('already running', katma.retry(home))

    def test_source_data_conclusion_stops_ai_until_raw_evidence_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            state = home / 'job.json'
            (home / 'katma.json').write_text(json.dumps({'state': str(state)}))
            data = {'status': 'failure', 'failure_kind': 'verification', 'raw_digest': 'old', 'error': 'Share count mismatch.'}
            state.write_text(json.dumps(data))
            store = Store(home / 'ops.sqlite')
            self.addCleanup(store.close)
            katma.observe(store, home)
            self.assertEqual(store.claim_repair(katma.TARGET), 1)
            store.outcome(katma.TARGET, {'status': 'source_data', 'summary': 'IDX records disagree.', 'raw_digest': 'old'})
            katma.observe(store, home)
            self.assertIsNone(store.claim_repair(katma.TARGET))
            data['raw_digest'] = 'new'
            state.write_text(json.dumps(data))
            katma.observe(store, home)
            self.assertEqual(store.claim_repair(katma.TARGET), 2)

    def test_killed_pipeline_alerts_and_becomes_investigable(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            state = home / 'job.json'
            (home / 'katma.json').write_text(json.dumps({'state': str(state)}))
            state.write_text(json.dumps({'status': 'success', 'run_active': True,
                'started_at': '2020-01-01T18:00:00+07:00'}))
            store = Store(home / 'ops.sqlite')
            self.addCleanup(store.close)
            katma.observe(store, home)
            self.assertTrue(katma.ready_to_investigate(home))
            sent = []
            store.deliver(sent.append)
            self.assertEqual(len(sent), 1)
            self.assertIn('stopped', sent[0])
