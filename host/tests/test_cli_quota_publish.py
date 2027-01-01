import unittest
import datetime as dt
from unittest import mock
from agent_hub_host import quota_publish as qp


class QuotaPublishTests(unittest.TestCase):
    def test_claude_cache_spans_one_publisher_tick_and_preserves_capture_time(self):
        observed = 1798778101000
        stamp = dt.datetime.fromtimestamp(observed / 1000, dt.timezone.utc).isoformat()
        entry = {'status': 'ok', 'details': {'observed_at': stamp},
                 'windows': {'7d': {'percent_remaining': 99}}}
        runner = mock.Mock(return_value=mock.Mock(returncode=0, stdout='{}'))

        with mock.patch.dict(qp.os.environ, {'QUSE_CLAUDE_CACHE_TTL': '180'}):
            qp.read_quse({}, runner=runner)
            self.assertEqual(qp.os.environ['QUSE_CLAUDE_CACHE_TTL'], '180')
        ttl = int(runner.call_args.kwargs['env']['QUSE_CLAUDE_CACHE_TTL'])
        self.assertGreater(ttl, 300)
        self.assertLess(ttl, 600)

        request = mock.Mock(return_value={'account': {'capacity': 8}})
        for now in (observed, observed + 300_000):
            result = qp.publish({'claude': entry}, request=request, now_ms=now)
            self.assertEqual(result['published'], ['claude'])
            self.assertEqual(request.call_args_list[-2].args, ('GET', '/api/accounts/claude/api/account?passive=1'))
            body = request.call_args.args[2]
            self.assertEqual(body['captured_at'], observed)
            self.assertEqual(body['valid_until'], observed + qp.VALID_MS)
        self.assertEqual(qp.assess(entry, observed + qp.VALID_MS, claude=True),
                         (None, 'quota_observation_invalid'))

    def test_claude_429_and_401_are_distinguished_without_publishing_a_stale_sample(self):
        entry = {'status': 'stale', 'error': 'PRIVATE',
                 'details': {'http_status': 429, 'next_retry_at': '2027-01-01T05:20:00Z'},
                 'windows': {'7d': {'percent_remaining': 99}}}
        codex = {'status': 'ok', 'windows': {'7d': {'percent_remaining': 70}}}
        request = mock.Mock(return_value={'account': {'capacity': 8}})
        result = qp.publish({'claude': entry, 'codex': codex}, request=request, now_ms=1000)
        self.assertEqual(result['published'], ['codex'])
        self.assertEqual(result['skipped']['claude'], 'quota_rate_limited')
        self.assertTrue(all('/codex/' in call.args[1] for call in request.call_args_list))
        entry['details']['http_status'] = 401
        result = qp.publish({'claude': entry, 'codex': codex}, request=request, now_ms=1000)
        self.assertEqual(result['skipped']['claude'], 'quota_unauthorized')

    def test_quse_cache_request_timestamp_keeps_the_already_published_response_timestamp(self):
        entry = {'status': 'ok', 'details': {'observed_at': '2027-01-01T04:35:01Z'},
                 'windows': {'7d': {'percent_remaining': 99}}}
        now = qp._ms('2027-01-01T04:40:00Z')
        observed = qp._ms(entry['details']['observed_at'])
        previous = {'source': 'quse', 'remaining': 99, 'captured_at': observed + 1000,
                    'valid_until': observed + 1000 + qp.VALID_MS, 'reset_at': None}
        request = mock.Mock(side_effect=[{'account': {'capacity': 8}, 'quota': previous}, {'recorded': True}])
        result = qp.publish({'claude': entry}, request=request, now_ms=now)
        self.assertEqual(result['published'], ['claude'])
        self.assertEqual(request.call_args.args[2], previous)

    def test_superseded_claude_cache_does_not_abort_other_publications(self):
        entry = {'status': 'ok', 'details': {'observed_at': '2027-01-01T04:35:01Z'},
                 'windows': {'7d': {'percent_remaining': 99}}}
        now = qp._ms('2027-01-01T04:40:00Z')
        account = {'account': {'capacity': 8}}
        request = mock.Mock(side_effect=[account, qp.intake.IntakeHTTPError(409, 'stale_quota_evidence'),
                                         account, {'recorded': True}])
        with mock.patch.object(qp, '_remeasure_conflict', return_value=entry), mock.patch.object(
                qp.time, 'time', return_value=now / 1000):
            result = qp.publish({'claude': entry, 'codex': entry}, request=request, now_ms=now)
        self.assertEqual(result['skipped']['claude'], 'quota_evidence_superseded')
        self.assertEqual(result['published'], ['codex'])

    def test_invalid_windows_are_not_partially_published(self):
        for invalid in (True, '42', float('nan'), float('inf'), -1, 101, 10**1000):
            with self.subTest(invalid=invalid):
                self.assertIsNone(qp.evidence({'status': 'ok', 'windows': {
                    'valid': {'percent_remaining': 80}, 'invalid': {'percent_remaining': invalid}}}, 1))
        for windows in ([], 'invalid', {'window': None}, {'window': 12}):
            with self.subTest(windows=windows):
                self.assertIsNone(qp.evidence({'status': 'ok', 'windows': windows}, 1))

    def test_stale_or_failed_observations_are_not_retimestamped(self):
        for fields in ({'status': 'stale'}, {'status': 'error'}, {'status': 'ok', 'error': 'failed refresh'}):
            entry = {'status': 'ok', 'windows': {'7d': {'percent_remaining': 80}}, **fields}
            self.assertIsNone(qp.evidence(entry, 1000))

    def test_reset_must_be_aware_future_and_bounds_validity(self):
        now = 1794340000000
        def entry(reset):
            return {'status': 'ok', 'windows': {'7d': {'percent_remaining': 80, 'reset_at': reset}}}
        for reset in ('invalid', '2026-11-10T19:46:40', '2020-01-01T00:00:00Z', 123):
            with self.subTest(reset=reset):
                self.assertIsNone(qp.evidence(entry(reset), now))
        reset = dt.datetime.fromtimestamp((now+60000)/1000, dt.timezone.utc).isoformat()
        self.assertEqual(qp.evidence(entry(reset), now)['valid_until'], now+60000)

    def test_limit_reached_is_never_published_as_available_headroom(self):
        ev = qp.evidence({'status': 'ok', 'details': {'limit_reached': True},
                          'windows': {'7d': {'percent_remaining': 80}}}, 1000)
        self.assertEqual(ev['remaining'], 0)
        for windows in (None, {}, {'7d': {'percent_remaining': None}}):
            with self.subTest(windows=windows):
                ev = qp.evidence({'status': 'ok', 'details': {'limit_reached': True}, 'windows': windows}, 1000)
                self.assertEqual(ev['remaining'], 0)
                self.assertEqual(ev['valid_until'], 1000+qp.VALID_MS)
        self.assertIsNone(qp.evidence({'status': 'stale', 'details': {'limit_reached': True}}, 1000))

    def test_partial_publish_keeps_skipped_errors_private_and_includes_gemini(self):
        calls = []
        data = {'claude': {'status': 'stale', 'error': 'PRIVATE TOKEN'},
                'codex': {'status': 'ok', 'windows': {'7d': {'percent_remaining': float('nan')}}},
                'gemini': {'status': 'ok', 'windows': {'5h': {'percent_remaining': 60}}}}
        def request(method, path, body=None):
            calls.append((method, path, body))
            return {'account': {'enabled': 1, 'capacity': 8}}
        result = qp.publish(quse=data, request=request, now_ms=1000)
        self.assertEqual(result['published'], ['gemini'])
        self.assertEqual(result['skipped']['claude'], 'quota_stale')
        self.assertNotIn('PRIVATE TOKEN', str(result))
        self.assertTrue(all('/gemini/' in path for _,path,_ in calls))

    def test_invalid_snapshot_clock_and_shape_fail_before_requests(self):
        for data, now in (([], 1), ({}, True), ({}, -1), ({}, 0.5)):
            with self.subTest(data=data, now=now), self.assertRaises(ValueError):
                qp.publish(quse=data, now_ms=now, request=lambda *a: self.fail('no request'))

    def test_binding_window_is_lowest_remaining(self):
        entry = {'status': 'ok', 'windows': {
            '5h': {'percent_remaining': 100.0, 'reset_at': None},
            '7d': {'percent_remaining': 8.0, 'reset_at': '2026-11-12T12:58:00Z'},
            'monthly': {'percent_remaining': None, 'reset_at': None}}}
        ev = qp.evidence(entry, 1000)
        self.assertEqual(ev['remaining'], 8.0)
        self.assertEqual(ev['reset_at'], 1794488280000)
        self.assertEqual(ev['valid_until'], 1000 + qp.VALID_MS)

    def test_zai_central_account_is_published(self):
        calls = []
        def req(method, path, body=None):
            calls.append((method, path)); return {'account': {'id': 1}}
        quse = {'zai': {'status': 'ok', 'windows': {'7d': {'percent_remaining': 76.0, 'reset_at': None}}}}
        self.assertEqual(qp.publish(quse=quse, request=req, now_ms=5)['published'], ['zai-central'])
        self.assertIn(('PUT', '/api/accounts/zai-central/api/account/quota'), calls)

    def test_newer_hub_probe_triggers_one_fresh_measurement_and_no_second_get(self):
        path = '/api/accounts/zai-central/api/account'
        sample = {'status': 'ok', 'windows': {'weekly': {'percent_remaining': 60}}}
        refreshed = {'status': 'ok', 'windows': {'weekly': {'percent_remaining': 55}}}
        calls = []

        def request(method, url, body=None):
            calls.append((method, url, body))
            if method == 'GET':
                return {'account': {'enabled': 0, 'capacity': 8}}
            if body['captured_at'] < 1050:
                raise qp.intake.IntakeHTTPError(409, 'stale_quota_evidence')
            return {'recorded': True}

        with mock.patch.object(qp, '_read_single_quse', return_value=refreshed) as remeasure:
            with mock.patch.object(qp.time, 'time', return_value=1.1):
                result = qp.publish({'zai': sample}, request=request, now_ms=1000)

        self.assertEqual(result['published'], ['zai-central'])
        remeasure.assert_called_once_with('zai', qp.subprocess.run)
        self.assertEqual([(method, url) for method, url, _ in calls],
                         [('GET', path), ('PUT', path + '/quota'), ('PUT', path + '/quota')])
        self.assertEqual(calls[-1][2], qp.evidence(refreshed, 1100))

    def test_retry_is_bounded_and_only_for_stale_evidence(self):
        sample = {'status': 'ok', 'windows': {'weekly': {'percent_remaining': 60}}}
        for code, expected_writes in (('stale_quota_evidence', 2), ('invalid_quota_evidence', 1)):
            with self.subTest(code=code):
                request = mock.Mock(side_effect=[{'account': {'capacity': 8}}] +
                                                 [qp.intake.IntakeHTTPError(409, code)] * 2)
                with mock.patch.object(qp, '_remeasure_conflict', return_value=sample):
                    with self.assertRaises(qp.intake.IntakeHTTPError) as context:
                        qp.publish({'zai': sample}, request=request, now_ms=1000)
                self.assertEqual(context.exception.code, code)
                self.assertEqual(request.call_count, 1 + expected_writes)

    def test_unmeasured_is_skipped_and_all_unmeasured_fails_loud(self):
        self.assertIsNone(qp.evidence({'status': 'error', 'windows': {}}, 1))
        with self.assertRaises(ValueError):
            qp.publish(quse={'claude': {'status': 'error', 'error': 'boom'}}, request=lambda *a: {}, now_ms=1)

    def test_publish_registers_new_account_enabled_then_puts(self):
        calls = []
        def req(method, path, body=None):
            calls.append((method, path, body)); return {}
        quse = {'claude': {'status': 'ok', 'windows': {'7d': {'percent_remaining': 95.0, 'reset_at': None}}}}
        out = qp.publish(quse=quse, request=req, now_ms=5)
        self.assertEqual(out['published'], ['claude'])
        self.assertEqual([c[0] for c in calls], ['GET', 'PATCH', 'PUT'])
        self.assertTrue(calls[1][2]['enabled'])
        self.assertEqual(calls[2][2]['remaining'], 95.0)

    def test_enable_flag_flips_existing_disabled_account(self):
        calls = []
        def req(method, path, body=None):
            calls.append(method)
            return {'account': {'enabled': 0, 'capacity': 8, 'min_remaining': 5}} if method == 'GET' else {}
        quse = {'claude': {'status': 'ok', 'windows': {'7d': {'percent_remaining': 9.0, 'reset_at': None}}}}
        qp.publish(quse=quse, request=req, now_ms=5)
        self.assertEqual(calls, ['GET', 'PUT'])
        calls.clear(); qp.publish(quse=quse, request=req, now_ms=5, enable=True)
        self.assertEqual(calls, ['GET', 'PATCH', 'PUT'])

    def test_low_capacity_account_is_grown_without_enabling(self):
        calls = []
        def req(method, path, body=None):
            calls.append((method, body))
            return {'account': {'enabled': 0, 'capacity': 1, 'min_remaining': 5}} if method == 'GET' else {}
        quse = {'claude': {'status': 'ok', 'windows': {'7d': {'percent_remaining': 9.0, 'reset_at': None}}}}
        qp.publish(quse=quse, request=req, now_ms=5)
        patch = [b for m, b in calls if m == 'PATCH'][0]
        self.assertEqual((patch['capacity'], patch['enabled'], patch['min_remaining']), (qp.DEFAULT_CAPACITY, False, 5))

    def test_assistant_only_grok_stays_disabled_and_go_orin_keeps_assistant_reserve(self):
        # grok stays assistant-only disabled.
        calls = []
        def req_new(method, path, body=None):
            calls.append((method, path, body)); return {}
        quse_grok = {'grok': {'status': 'ok', 'windows': {'5h': {'percent_remaining': 88.0, 'reset_at': None}}}}
        out = qp.publish(quse=quse_grok, request=req_new, now_ms=5, enable=True)
        self.assertEqual(out['published'], ['grok', 'grokbot'])
        self.assertEqual([c[0] for c in calls[:3]], ['GET', 'PATCH', 'PUT'])
        self.assertEqual(calls[1][2]['provider'], 'grok')
        self.assertFalse(calls[1][2]['enabled'])
        self.assertEqual(calls[2][2]['remaining'], 88.0)

        calls.clear()
        def req_enabled(method, path, body=None):
            calls.append((method, path, body))
            return {'account': {'enabled': 1, 'capacity': 8, 'min_remaining': 0}} if method == 'GET' else {}
        qp.publish(quse=quse_grok, request=req_enabled, now_ms=5, enable=True)
        self.assertEqual([c[0] for c in calls[:3]], ['GET', 'PATCH', 'PUT'])
        self.assertFalse(calls[1][2]['enabled'])

        # go-orin is routable with min_remaining >= 25 (assistant reserve floor).
        calls.clear()
        quse_orin = {'go-orin': {'status': 'ok', 'windows': {'5h': {'percent_remaining': 72.0, 'reset_at': None}}}}
        out = qp.publish(quse=quse_orin, request=req_new, now_ms=5, enable=True)
        self.assertEqual(out['published'], ['go-orin'])
        self.assertTrue(calls[1][2]['enabled'])
        self.assertEqual(calls[1][2]['min_remaining'], 25)

        # Existing go-orin with min_remaining=0 gets raised to 25 without weakening higher reserves.
        calls.clear()
        qp.publish(quse=quse_orin, request=req_enabled, now_ms=5)
        self.assertEqual(calls[1][2]['min_remaining'], 25)
        self.assertTrue(calls[1][2]['enabled'])

    def test_read_quse_probes_each_configured_go_account_in_its_own_store(self):
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stores = {}
            for acct in ('shared-go', 'go-orin'):
                base = root / acct
                (base / 'runtime' / 'opencode').mkdir(parents=True)
                (base / 'runtime' / 'opencode' / 'opencode.db').write_text('db')
                (base / 'source').mkdir(parents=True)
                (base / 'source-config').mkdir(parents=True)
                stores[acct] = {
                    'binary': str(root / 'opencode'),
                    'source_data': str(base / 'source'),
                    'source_config': str(base / 'source-config'),
                    'target_data': str(base / 'runtime'),
                }
            seen = []
            def fake_runner(argv, **kwargs):
                seen.append((argv, kwargs.get('env')))
                if argv == ['quse', '--json']:
                    return type('R', (), {'returncode': 0, 'stdout': json.dumps({'claude': {'status': 'ok'}, 'go': {'status': 'error'}})})()
                xdg = (kwargs.get('env') or {}).get('XDG_DATA_HOME', '')
                pct = 91.0 if 'shared-go' in xdg else 64.0
                return type('R', (), {'returncode': 0, 'stdout': json.dumps({'go': {'status': 'ok', 'windows': {'5h': {'percent_remaining': pct, 'reset_at': None}}}})})()
            data = qp.read_quse(opencode_accounts=stores, runner=fake_runner)
            self.assertEqual(data['go']['windows']['5h']['percent_remaining'], 91.0)
            self.assertEqual(data['go-orin']['windows']['5h']['percent_remaining'], 64.0)
            self.assertEqual(len(seen), 3)

    def test_grok_publish_mirrors_grokbot_report_every_run(self):
        now = 1794340000000
        reset = dt.datetime.fromtimestamp((now + 3600000) / 1000, dt.timezone.utc).isoformat()
        for remaining, limit in ((42.5, False), (0.0, False), (80.0, True)):
            with self.subTest(remaining=remaining, limit=limit):
                calls = []
                def req(method, path, body=None):
                    calls.append((method, path, body)); return {'account': {'enabled': 0, 'capacity': 8}}
                entry = {'status': 'ok', 'windows': {'7d': {'percent_remaining': remaining, 'reset_at': reset}}}
                if limit:
                    entry['details'] = {'limit_reached': True}
                out = qp.publish(quse={'grok': entry}, request=req, now_ms=now)
                self.assertEqual(out['published'], ['grok', 'grokbot'])
                report = [(p, b) for m, p, b in calls if m == 'PUT' and p == '/api/quota/grokbot']
                self.assertEqual(len(report), 1)
                body = report[0][1]
                # Real measured remaining (0 when exhausted) so the export reads below_threshold=true.
                self.assertEqual(body['remaining'], 0.0 if limit else remaining)
                self.assertEqual(body['captured_at'], now)
                self.assertEqual(body['source'], 'hub-quota-publish:grok')
                self.assertEqual(body['reset_at'], now + 3600000)
                # Valid across the 5-minute publish cadence; the Hub accepts 1s..1h.
                self.assertEqual(body['valid_for_ms'], qp.GROKBOT_VALID_MS)
                self.assertGreater(body['valid_for_ms'], 5 * 60 * 1000)
                self.assertNotIn('threshold', body)

    def test_grokbot_validity_is_bounded_by_an_imminent_reset(self):
        now = 1794340000000
        reset = dt.datetime.fromtimestamp((now + 60000) / 1000, dt.timezone.utc).isoformat()
        calls = []
        qp.publish(quse={'grok': {'status': 'ok', 'windows': {'5h': {'percent_remaining': 3, 'reset_at': reset}}}},
                   request=lambda m, p, b=None: calls.append((m, p, b)) or {}, now_ms=now)
        self.assertEqual([b for m, p, b in calls if p == '/api/quota/grokbot'][0]['valid_for_ms'], 60000)

    def test_grokbot_not_reported_without_measured_grok_and_failure_is_isolated(self):
        calls = []
        def req(method, path, body=None):
            calls.append(path); return {'account': {'enabled': 1, 'capacity': 8}}
        out = qp.publish(quse={'grok': {'status': 'stale'}, 'gemini': {'status': 'ok', 'windows': {'5h': {'percent_remaining': 60}}}},
                         request=req, now_ms=5)
        self.assertEqual(out['published'], ['gemini'])
        self.assertNotIn('/api/quota/grokbot', calls)
        def failing(method, path, body=None):
            if path == '/api/quota/grokbot':
                raise RuntimeError('PRIVATE upstream failure')
            return {'account': {'enabled': 0, 'capacity': 8}}
        out = qp.publish(quse={'grok': {'status': 'ok', 'windows': {'5h': {'percent_remaining': 60}}}}, request=failing, now_ms=5)
        self.assertEqual(out['published'], ['grok'])
        self.assertEqual(out['skipped']['grokbot'], 'quota_report_failed')
        self.assertNotIn('PRIVATE', str(out))



# Live quse shape for an OpenCode Go account at 0% monthly quota (RMTHZ, 18 Dec 2026,
# intake f88b1680): status ok, limit_reached, monthly window 0% with a future reset.
def _go_zero_entry(now_ms):
    iso = lambda ms: dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).isoformat()
    return {'provider': 'go', 'status': 'ok', 'error': None,
            'details': {'limit_reached': True, 'max_used_percent': 100.0},
            'windows': {'5h': {'percent_remaining': 100.0, 'reset_at': iso(now_ms + 5 * 3600000), 'rolling': True},
                        '7d': {'percent_remaining': 59.0, 'reset_at': iso(now_ms + 2 * 86400000)},
                        'monthly': {'percent_remaining': 0.0, 'reset_at': iso(now_ms + 4 * 86400000)}}}


class ZeroQuotaGoAccountTests(unittest.TestCase):
    """t4492u: 0% remaining is a real reading, published as 0 and never omitted."""

    def test_zero_percent_go_accounts_are_published_as_zero(self):
        now = 1797625000000
        puts = {}
        def req(method, path, body=None):
            if method == 'PUT':
                puts[path] = body
            return {'account': {'enabled': 1, 'capacity': 8, 'min_remaining': 25}}
        quse = {'go': _go_zero_entry(now), 'go-orin': _go_zero_entry(now)}
        # Plain 0% window without limit_reached is also a real reading, not falsy/missing.
        plain = {'status': 'ok', 'windows': {'monthly': {'percent_remaining': 0, 'reset_at': None}}}
        quse['zai'] = plain
        out = qp.publish(quse=quse, request=req, now_ms=now)
        for account in ('shared-go', 'go-orin', 'zai-central'):
            self.assertIn(account, out['published'])
            self.assertNotIn(account, out['skipped'])
            body = puts['/api/accounts/%s/api/account/quota' % account]
            self.assertEqual(body['remaining'], 0.0)
            self.assertEqual(body['captured_at'], now)
            self.assertGreater(body['valid_until'], now)

    def test_skip_reasons_are_specific_fixed_slugs(self):
        now = 1797625000000
        past = dt.datetime.fromtimestamp((now - 1000) / 1000, dt.timezone.utc).isoformat()
        for entry, reason in ((None, 'quota_missing'), ({'status': 'error', 'error': 'HTTP 500 PRIVATE'}, 'quota_error'),
                              ({'status': 'stale'}, 'quota_stale'), ({'status': 'weird'}, 'quota_unmeasured'),
                              ({'status': 'ok', 'error': 'PRIVATE'}, 'quota_error'),
                              ({'status': 'ok', 'windows': {'7d': {'percent_remaining': -1}}}, 'quota_window_invalid'),
                              ({'status': 'ok', 'windows': {'7d': {'percent_remaining': None}}}, 'quota_unmeasured'),
                              ({'status': 'ok', 'windows': {'7d': {'percent_remaining': 0, 'reset_at': past}}}, 'quota_reset_past'),
                              ({'status': 'ok', 'windows': {'7d': {'percent_remaining': 0, 'reset_at': 'bad'}}}, 'quota_reset_invalid')):
            with self.subTest(entry=entry):
                self.assertEqual(qp.assess(entry, now), (None, reason))
        out = qp.publish(quse={'go': {'status': 'error', 'error': 'PRIVATE upstream'},
                               'gemini': {'status': 'ok', 'windows': {'5h': {'percent_remaining': 5}}}},
                         request=lambda *a: {'account': {'enabled': 1, 'capacity': 8}}, now_ms=now)
        self.assertEqual(out['skipped']['shared-go'], 'quota_error')
        self.assertEqual(out['skipped']['go-orin'], 'quota_missing')
        self.assertNotIn('PRIVATE', str(out))

    def test_transient_go_probe_error_is_reprobed_once(self):
        import json
        now = int(__import__('time').time() * 1000)
        seen, sleeps = [], []
        def runner(argv, **kwargs):
            seen.append(argv)
            if argv == ['quse', '--json']:
                payload = {'go': _go_zero_entry(now),
                           'go-orin': {'status': 'error', 'error': 'HTTP Error 502: Bad Gateway', 'windows': {}}}
            elif argv == ['quse', 'go-orin', '--json']:
                self.assertLessEqual(kwargs['timeout'], qp.GO_RETRY_TIMEOUT)
                payload = {'go-orin': _go_zero_entry(now)}
            else:
                self.fail(argv)
            return type('R', (), {'returncode': 0, 'stdout': json.dumps(payload)})()
        data = qp.read_quse(opencode_accounts={}, runner=runner, sleep=sleeps.append)
        self.assertEqual(seen, [['quse', '--json'], ['quse', 'go-orin', '--json']])
        self.assertEqual(sleeps, [qp.GO_RETRY_DELAY])
        self.assertIsNotNone(qp.evidence(data['go-orin'], now))
        self.assertEqual(qp.evidence(data['go-orin'], now)['remaining'], 0.0)

    def test_failed_credential_export_is_reprobed_once_then_skipped(self):
        # quse fails open to no-credentials when `opencode auth export` times out.
        import json
        seen, sleeps = [], []
        def runner(argv, **kwargs):
            seen.append(argv)
            bad = {'status': 'error', 'error': 'no-credentials'}
            return type('R', (), {'returncode': 0, 'stdout': json.dumps(
                {'go': bad, 'go-orin': bad} if argv == ['quse', '--json'] else {argv[1]: bad})})()
        data = qp.read_quse(opencode_accounts={}, runner=runner, sleep=sleeps.append)
        self.assertEqual(seen, [['quse', '--json'], ['quse', 'go', '--json'], ['quse', 'go-orin', '--json']])
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(qp.assess(data['go'], 1), (None, 'quota_error'))
        unsupported = []
        qp.read_quse(opencode_accounts={}, sleep=lambda s: self.fail('no retry'), runner=lambda argv, **k: unsupported.append(argv) or type(
            'R', (), {'returncode': 0, 'stdout': json.dumps({'go': {'status': 'unsupported', 'error': 'unsupported'}})})())
        self.assertEqual(unsupported, [['quse', '--json']])


def test_managed_claude_fallback_is_scoped_and_preserves_exhaustion(tmp_path, monkeypatch):
    import json
    import subprocess
    from agent_hub_host import managed_claude_repin as repin

    revision = '12345678-1234-1234-1234-123456789012'
    monkeypatch.setenv('AGENT_HUB_MANAGED_DIR', str(tmp_path))
    monkeypatch.setenv('CLAUDE_SECURESTORAGE_CONFIG_DIR', 'other')
    monkeypatch.setattr(repin, 'local_receipt', lambda: (revision, {}, 110))
    home = tmp_path / ('hub-claude-' + revision) / 'home'
    native = {'claude': {'status': 'error', 'error': 'no-credentials'}, 'codex': {'status': 'ok'}}
    measured = {'status': 'ok', 'details': {'limit_reached': True}, 'windows': {'7d': {'percent_remaining': 3}}}

    def runner(argv, **kwargs):
        assert kwargs['env']['QUSE_CLAUDE_CACHE_TTL'] == str(qp.CLAUDE_PUBLISH_CACHE_SECONDS)
        if argv == ['quse', '--json']:
            return subprocess.CompletedProcess(argv, 0, json.dumps(native))
        assert argv == ['quse', '--json', 'claude']
        assert kwargs['env']['HOME'] == str(home)
        assert kwargs['env']['CLAUDE_CONFIG_DIR'] == str(home / '.claude')
        assert 'CLAUDE_SECURESTORAGE_CONFIG_DIR' not in kwargs['env']
        return subprocess.CompletedProcess(argv, 0, json.dumps({'claude': measured, 'codex': {}}))

    result = qp.read_quse({}, runner)
    assert result == dict(native, claude=measured)
    assert qp.evidence(result['claude'], 1000)['remaining'] == 0
    for failure in ('{}', 'invalid', '{"claude":{"status":"stale"}}'):
        def failed(argv, **kwargs):
            if argv == ['quse', '--json']:
                return runner(argv, **kwargs)
            return subprocess.CompletedProcess(argv, 0, failure)
        assert qp.read_quse({}, failed) == native


def test_claude_fallback_never_masks_native_evidence_or_uses_an_unverified_home(tmp_path, monkeypatch):
    import json
    import subprocess
    monkeypatch.setenv('AGENT_HUB_MANAGED_DIR', str(tmp_path))
    for entry in ({'status': 'ok'}, {'status': 'error', 'error': 'rate-limited'},
                  {'status': 'error', 'error': 'no-credentials'}):
        def runner(argv, **kwargs):
            assert argv == ['quse', '--json']
            return subprocess.CompletedProcess(argv, 0, json.dumps({'claude': entry}))
        assert qp.read_quse({}, runner) == {'claude': entry}


if __name__ == '__main__':
    unittest.main()
