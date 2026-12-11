#!/usr/bin/env python3
"""Tests for /history downsampling, /info, and new tegrastats parsing."""

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch, mock_open

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app


class TestHistoryRoute(unittest.TestCase):
    """/history returns raw rows for short windows and bucket averages for long ones."""

    def setUp(self):
        app.app.config['TESTING'] = True
        self.tmpdir = tempfile.mkdtemp()
        self.db_patch = patch.object(app, 'DB_PATH', os.path.join(self.tmpdir, 'metrics.db'))
        self.db_patch.start()
        app.init_db()
        self.client = app.app.test_client()

    def tearDown(self):
        self.db_patch.stop()
        shutil.rmtree(self.tmpdir)

    def _insert(self, when, cpu):
        with sqlite3.connect(app.DB_PATH) as conn:
            conn.execute(
                'INSERT INTO metrics (timestamp, cpu_percent, gpu_utilization) VALUES (?, ?, NULL)',
                (when.strftime('%Y-%m-%d %H:%M:%S'), cpu),
            )

    def test_short_window_returns_raw_rows(self):
        now = datetime.now()
        for i in range(10):
            self._insert(now - timedelta(seconds=5 * (10 - i)), float(i))

        response = self.client.get('/history?minutes=60')

        self.assertEqual(response.status_code, 200)
        body = response.json
        self.assertEqual(body['bucket_seconds'], app.METRICS_COLLECTION_INTERVAL_SEC)
        self.assertEqual(len(body['points']), 10)
        self.assertEqual([p['cpu_percent'] for p in body['points']], [float(i) for i in range(10)])
        # Missing data stays null rather than being turned into 0.
        self.assertIsNone(body['points'][0]['gpu_utilization'])
        timestamps = [p['timestamp'] for p in body['points']]
        self.assertEqual(timestamps, sorted(timestamps))

    def test_long_window_is_downsampled(self):
        now = datetime.now()
        # One sample every 5s for 2h: 1440 raw rows over a 24h window.
        for i in range(1440):
            self._insert(now - timedelta(seconds=5 * i), 50.0)

        response = self.client.get('/history?minutes=1440')

        body = response.json
        self.assertEqual(body['bucket_seconds'], app.history_bucket_seconds(1440))
        self.assertGreater(body['bucket_seconds'], app.METRICS_COLLECTION_INTERVAL_SEC)
        self.assertLessEqual(len(body['points']), app.HISTORY_MAX_POINTS)
        self.assertLess(len(body['points']), 1440)
        for point in body['points']:
            self.assertAlmostEqual(point['cpu_percent'], 50.0)

    def test_full_window_never_exceeds_point_budget(self):
        for minutes in (60, 360, 1440, 10080):
            bucket = app.history_bucket_seconds(minutes)
            self.assertLessEqual(minutes * 60 / bucket, app.HISTORY_MAX_POINTS)

    def test_database_error_returns_500(self):
        with patch('app.fetch_history', side_effect=sqlite3.Error('boom')):
            response = self.client.get('/history?minutes=60')
        self.assertEqual(response.status_code, 500)
        self.assertIn('error', response.json)


class TestInfoRoute(unittest.TestCase):

    def setUp(self):
        app.app.config['TESTING'] = True
        app.get_static_device_info.cache_clear()
        self.client = app.app.test_client()

    def tearDown(self):
        app.get_static_device_info.cache_clear()

    @patch('app.get_power_mode', return_value=None)
    @patch('app.is_jetson', return_value=False)
    @patch('app._read_text', return_value=None)
    def test_info_non_jetson(self, mock_read, mock_is_jetson, mock_mode):
        response = self.client.get('/info')
        self.assertEqual(response.status_code, 200)
        body = response.json
        self.assertFalse(body['is_jetson'])
        self.assertEqual(body['collection_interval_sec'], app.METRICS_COLLECTION_INTERVAL_SEC)
        self.assertIsNone(body['jetpack'])
        self.assertIsNone(body['l4t'])
        self.assertTrue(body['model'])
        self.assertIn('hostname', body)

    @patch('app._run_quiet')
    @patch('app.is_jetson', return_value=True)
    @patch('app._read_text')
    def test_info_jetson(self, mock_read, mock_is_jetson, mock_run):
        mock_read.side_effect = lambda path: {
            app.JETSON_MODEL_PATH: 'NVIDIA Jetson Orin Nano Developer Kit',
            app.NV_TEGRA_RELEASE_PATH: '# R36 (release), REVISION: 3.0, GCID: 1, BOARD: generic',
        }.get(path)
        mock_run.side_effect = lambda cmd, timeout=2: {
            'dpkg-query': '6.0+b106',
            'nvpmodel': 'NV Power Mode: 15W\n0',
        }[cmd[0]]

        body = self.client.get('/info').json

        self.assertEqual(body['model'], 'NVIDIA Jetson Orin Nano Developer Kit')
        self.assertEqual(body['l4t'], 'R36.3.0')
        self.assertEqual(body['jetpack'], '6.0')
        self.assertEqual(body['power_mode'], '15W')
        self.assertTrue(body['is_jetson'])

    def test_run_quiet_missing_command(self):
        self.assertIsNone(app._run_quiet(['definitely-not-a-real-command-xyz']))


class TestTegrastatsParsing(unittest.TestCase):

    def test_power_rails_orin(self):
        line = 'GR3D_FREQ 10% VDD_IN 5000mW/4900mW VDD_CPU_GPU_CV 800mW/810mW VDD_SOC 1200mW/1200mW'
        result = app.get_jetson_gpu_metrics(tegrastats_line=line)
        self.assertEqual(
            result['power_rails'],
            {'VDD_IN': 5000.0, 'VDD_CPU_GPU_CV': 800.0, 'VDD_SOC': 1200.0},
        )
        self.assertEqual(result['total_power'], 5000.0)
        self.assertEqual(result['gpu_power'], 800.0)

    def test_power_rails_nano_fill_headline_fields(self):
        result = app.get_jetson_gpu_metrics(tegrastats_line='POM_5V_IN 3000/2900 POM_5V_GPU 120/110')
        self.assertEqual(result['total_power'], 3000.0)
        self.assertEqual(result['gpu_power'], 120.0)

    def test_offline_cores_keep_their_position(self):
        result = app._parse_cpu_cores_from_tegrastats('CPU [10%@1000,off,5%@900]')
        cores = result['cpu_cores']
        self.assertEqual(len(cores), 3)
        self.assertFalse(cores[1]['online'])
        self.assertIsNone(cores[1]['usage'])
        self.assertEqual(cores[2]['usage'], 5.0)


class TestCpuCores(unittest.TestCase):

    def test_prefers_tegrastats_cores(self):
        cores = [{'usage': 1.0, 'frequency': 100.0, 'online': True}]
        self.assertEqual(app.get_cpu_cores({'cpu_cores': cores}), cores)

    @patch('psutil.cpu_freq', return_value=[])
    @patch('psutil.cpu_percent', return_value=[10.0, 20.0])
    def test_falls_back_to_psutil(self, mock_pct, mock_freq):
        cores = app.get_cpu_cores({'error': 'No NVIDIA GPU detected'})
        self.assertEqual([c['usage'] for c in cores], [10.0, 20.0])
        self.assertTrue(all(c['frequency'] is None for c in cores))


if __name__ == '__main__':
    unittest.main()
