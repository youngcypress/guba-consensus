"""股吧共识离线回归：所有请求/模型调用均 mock，产物只写临时目录。"""
import ast
import contextlib
import csv
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests
from flask import Flask, jsonify

BASE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('guba_consensus', BASE / 'guba_consensus.py')
guba = importlib.util.module_from_spec(spec)
# 导入时不读取真实 token 文件。
with patch.dict(os.environ, {'AIHOT_ENV_FILE': str(BASE / '__test_no_env__')}):
    spec.loader.exec_module(guba)


def response(text, status=200):
    r = requests.Response()
    r.status_code = status
    r._content = text.encode('utf-8')
    r.encoding = 'utf-8'
    return r


def post():
    return {'post_publish_time': guba.datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'post_id': 1, 'post_title': '买入', 'user_id': 'test', 'post_click_count': 10}


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.sleep = patch.object(guba.time, 'sleep').start()
        self.addCleanup(patch.stopall)

    def test_valid_empty_list_is_success(self):
        with patch.object(guba.requests, 'get', return_value=response('var article_list = {"re": []};')):
            self.assertEqual(guba.fetch_bar('A'), [])

    def test_invalid_json_and_missing_field_are_local_failures(self):
        for text in ('var article_list={bad};', 'var article_list={"other": []};', '<html>missing</html>'):
            with self.subTest(text=text), patch.object(guba.requests, 'get', return_value=response(text)):
                with self.assertRaises(ValueError):
                    guba.fetch_bar('A')
                self.assertEqual(self.sleep.call_count, 0)

    def test_http_errors_and_timeout_are_local_failures(self):
        for status in (404, 500):
            with self.subTest(status=status), patch.object(guba.requests, 'get', return_value=response('', status)):
                with self.assertRaises(requests.HTTPError) as cm:
                    guba.fetch_bar('A')
                self.assertNotIsInstance(cm.exception, guba.RateLimited)
        with patch.object(guba.requests, 'get', side_effect=requests.Timeout('mock')):
            with self.assertRaises(requests.Timeout):
                guba.fetch_bar('A')

    def test_explicit_limit_and_known_shell_retry_then_raise(self):
        for r in (response('', 429), response('', 403), response('<html>' + ' ' * 2813 + '</html>')):
            with self.subTest(status=r.status_code), patch.object(guba.requests, 'get', return_value=r) as get:
                self.sleep.reset_mock()
                with self.assertRaises(guba.RateLimited):
                    guba.fetch_bar('A')
                self.assertEqual(get.call_count, 3)
                self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [45, 90])

    def test_limit_retry_recovers(self):
        with patch.object(guba.requests, 'get', side_effect=[response('', 429), response('var article_list={"re": []};')]) as get:
            self.assertEqual(guba.fetch_bar('A'), [])
            self.assertEqual(get.call_count, 2)
            self.assertEqual(self.sleep.call_args_list[0].args, (45,))

    def test_later_page_failure_preserves_first_page(self):
        row = post()
        with patch.object(guba.requests, 'get', side_effect=[response('var article_list=' + json.dumps({'re': [row]}) + ';'), requests.Timeout('mock')]):
            self.assertEqual(guba.fetch_bar('A', pages=2), [row])


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.snapshot = Path(self.tmp.name) / 'snapshot.csv'
        self.output = Path(self.tmp.name) / 'consensus.json'
        for name, value in [('SNAPSHOT_CSV', str(self.snapshot)), ('CONSENSUS_JSON', str(self.output)),
                            ('WATCHLIST', ['A', 'B', 'C', 'D'])]:
            patch.object(guba, name, value).start()
        patch.object(guba, 'load_stock_meta', return_value={}).start()
        patch.object(guba, 'extract_keywords', return_value=[]).start()
        patch.object(guba, 'llm_focus', return_value=None).start()
        patch.object(guba, 'llm_classify_stances', return_value={}).start()
        patch.object(guba.requests, 'get', side_effect=AssertionError('unexpected network')).start()
        patch.object(guba.requests, 'post', side_effect=AssertionError('unexpected network')).start()
        patch.object(guba.urllib.request, 'urlopen', side_effect=AssertionError('unexpected network')).start()
        self.sleep = patch.object(guba.time, 'sleep').start()
        patch.object(guba.sys, 'argv', ['guba_consensus.py']).start()
        self.addCleanup(patch.stopall)

    def seed(self):
        with self.snapshot.open('w', newline='', encoding='utf-8-sig') as f:
            w = csv.writer(f)
            w.writerow(['ts', 'code', 'posts_24h', 'clicks_24h', 'comments_24h', 'bull', 'bear', 'sentiment', 'authors', 'hot1', 'hot1_url', 'kw'])
            for code in guba.WATCHLIST:
                w.writerow(['2026-11-20 14:39', code, 3, 30, 0, 0, 0, '中性', '', '', '', ''])

    def run_main(self, results):
        with patch.object(guba, 'fetch_bar', side_effect=results) as fetch, contextlib.redirect_stdout(io.StringIO()):
            guba.main()
        return fetch, json.loads(self.output.read_text(encoding='utf-8'))

    def test_two_local_failures_do_not_skip_later_stocks(self):
        self.seed()
        fetch, data = self.run_main([requests.Timeout('mock'), ValueError('mock parse'), [post()], [post()]])
        self.assertEqual([c.args[0] for c in fetch.call_args_list], ['A', 'B', 'C', 'D'])
        stocks = {s['code']: s for s in data['stocks']}
        self.assertTrue(stocks['A']['stale'])
        self.assertEqual(stocks['A']['data_at'], '2026-11-20 14:39')
        self.assertNotIn('stale', stocks['C'])
        self.assertTrue(stocks['C']['data_at'])
        with self.snapshot.open(encoding='utf-8-sig') as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 6)  # 两只旧快照不能重复入表
        self.assertEqual([r['code'] for r in rows[-2:]], ['C', 'D'])

    def test_two_limits_backoff_probe_and_recover(self):
        fetch, data = self.run_main([guba.RateLimited('mock'), guba.RateLimited('mock'), [post()], [post()]])
        self.assertEqual(fetch.call_count, 4)
        self.assertEqual([c.kwargs['retries'] for c in fetch.call_args_list], [2, 2, 0, 2])
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list if c.args[0] >= 45], [45])
        self.assertEqual({s['code'] for s in data['stocks']}, {'C', 'D'})

    def test_persistent_limits_continue_bounded_backoff_probes(self):
        with patch.object(guba, 'WATCHLIST', list('ABCDEFG')):
            self.seed()
            fetch, data = self.run_main([guba.RateLimited('mock')] * 7)
        self.assertEqual(fetch.call_count, 7)
        self.assertEqual([c.kwargs['retries'] for c in fetch.call_args_list], [2, 2, 0, 0, 0, 0, 0])
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list if c.args[0] >= 45], [45, 90, 135, 180, 180])
        self.assertTrue(all(s['stale'] for s in data['stocks']))
        self.assertEqual(guba.build_items(data['stocks']), [])

    def test_empty_valid_response_replaces_old_snapshot_with_zero(self):
        self.seed()
        _, data = self.run_main([[], [], [], []])
        self.assertTrue(all(s['posts_24h'] == 0 and not s.get('stale') for s in data['stocks']))
        with self.snapshot.open(encoding='utf-8-sig') as f:
            self.assertEqual(len(list(csv.DictReader(f))), 8)

    def test_local_failure_breaks_limit_streak(self):
        self.seed()
        fetch, _ = self.run_main([guba.RateLimited('mock'), ValueError('mock'), guba.RateLimited('mock'), [post()]])
        self.assertEqual(fetch.call_count, 4)
        self.assertTrue(all(c.args[0] < 45 for c in self.sleep.call_args_list))

    def test_api_reads_same_producer_file_and_reloads_by_mtime(self):
        # 仅加载真实路由的 AST，不导入整站模块/数据库，也不启动服务。
        source = BASE.parent / '基金网页' / 'signals' / 'api_server.py'
        tree = ast.parse(source.read_text(encoding='utf-8'))
        nodes = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name == 'get_consensus') or
                 (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in ('_CONSENSUS_JSON', '_consensus_cache') for t in n.targets))]
        app = Flask(__name__)
        env = {'app': app, 'os': os, '_json': json, 'jsonify': jsonify}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), env)
        self.assertEqual(Path(env['_CONSENSUS_JSON']), BASE / 'consensus_latest.json')
        env['_CONSENSUS_JSON'] = str(self.output)
        with app.test_client() as client:
            self.assertEqual(client.get('/api/consensus').json['code'], 1)
            _, first = self.run_main([[post()]] * 4)
            self.assertEqual(client.get('/api/consensus').json['data'], first)
            stamp = self.output.stat().st_mtime
            _, second = self.run_main([[]] * 4)
            os.utime(self.output, (stamp + 2, stamp + 2))
            self.assertEqual(client.get('/api/consensus').json['data'], second)
            self.assertNotEqual(first['stocks'][0]['posts_24h'], second['stocks'][0]['posts_24h'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
