"""Search result cards label each hit with the clip's SMPTE timecode."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from src import analysis_dashboard as panel


class SearchTimecodeTest(unittest.TestCase):
    def labels(self, frame_rate, seconds):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / 'clips' / 'sample'
            folder.mkdir(parents=True)
            report = {'clip': {'clip_id': 'sample'},
                      'technical': {'video': [{'frame_rate': frame_rate}]}}
            (folder / 'analysis.json').write_text(json.dumps(report), encoding='utf-8')
            rows = panel._v2_enrich_search_results(temp, [
                {'clip_id': 'sample', 'result_type': 'shot', 'start_seconds': s} for s in seconds])
        result = subprocess.run(['node', str(Path(__file__).with_suffix('.cjs')), json.dumps(rows)],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_fractional_rate_counts_frames_at_the_nominal_rate(self):
        # 23.976 fps: 42.0 s and 42.05 s are frames 1007 and 1008.
        self.assertEqual(self.labels('24000/1001', [42.0, 42.05]),
                         ['00:00:41:23', '00:00:42:00'])

    def test_integer_rate(self):
        self.assertEqual(self.labels('25/1', [3725.0, 3725.48]),
                         ['01:02:05:00', '01:02:05:12'])


if __name__ == '__main__':
    unittest.main()
