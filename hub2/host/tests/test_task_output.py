"""Exact-attempt headless stdout capture, without live processes or credentials."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_hub_host import task_output as output
from agent_hub_host import native_launch
from agent_hub_host.client import Client


class TaskOutputTest(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parents[3] / '.local' / 'tmp'
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.task, self.native = 'hub2-session-1', '11111111-1111-4111-8111-111111111111'
        self.spec = {'workspace': str(self.root), 'operation_id': 'attempt-1', 'epoch': 2}
        self.expected = dict(self.spec, tag='task-' + self.task)
        self.binding = output.prepare_output(self.task, self.spec, 'local-codex', 'codex', 'synthetic prompt')
        self.directory = self.root.joinpath(*self.binding['parts'])
        self.record = dict(session_id=self.native, tag=self.expected['tag'], workspace=str(self.root),
                           created_at_ms=int(time.time()*1000)-1000, task_output=self.binding)
        self.start = dict(schema_version=1, parent_session=dict(id=self.native, tag=self.expected['tag'], workspace=str(self.root)),
                          cwd=str(self.root), output_dir=str(self.directory), started_ms=int(time.time()*1000),
                          profile='local-codex', engine='codex', prompt_sha256=self.binding['prompt_sha256'])
        self.save()

    def save(self):
        (self.root / '.local' / ('launch-' + self.task + '.json')).write_text(json.dumps(self.record))
        (self.directory / 'START.json').write_text(json.dumps(self.start))
        (self.directory / 'stdout.log').write_text('actual child output\n')
        (self.directory / 'stderr.log').write_text('must not be returned')

    def capture(self):
        return output.capture_task_output(self.task, self.expected, self.native)

    def test_reads_stdout_while_task_is_still_running_without_result_file(self):
        self.assertFalse((self.directory/'RESULT.json').exists())
        self.assertEqual(self.capture(), 'actual child output\n')

    def test_first_activity_ignores_the_supervisor_scope_banner(self):
        banner = ('Running as unit: aplexer-workload-11111111-1111-4111-8111-111111111111.scope; '
                  'invocation ID: 12345123451234512345123451234512')
        self.assertFalse(output.has_pty_work_output(banner + '\r\n'))
        self.assertTrue(output.has_pty_work_output(banner + '\r\nworker output\n'))

    def test_first_activity_ignores_startup_metadata_and_errors(self):
        startup = [
            {'type': 'thread.started', 'thread_id': 'example'},
            {'type': 'turn.started'},
            {'type': 'system', 'subtype': 'init'},
            {'type': 'error', 'message': 'unavailable'},
            {'type': 'assistant', 'error': 'authentication_failed', 'message': {'content': 'error'}},
            {'type': 'step_start', 'part': {'type': 'step-start'}},
            # Antigravity startup: init and non-work steps (shape from canary b1de48c3).
            {'event': 'init', 'conversation_id': 'c', 'init': {'model': 'gemini-4-carbon-medium'}},
            {'event': 'step_update', 'step_update': {'conversation_id': 'c', 'step_index': 0, 'state': 'DONE', 'step_type': 'user_input'}},
            {'event': 'step_update', 'step_update': {'conversation_id': 'c', 'step_index': 1, 'state': 'DONE', 'step_type': 'system_message'}},
            {'event': 'step_update', 'step_update': {'conversation_id': 'c', 'step_index': 9, 'state': 'DONE', 'step_type': 'error_message'}},
            {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'error': 'quota'}},
            {'event': 'other', 'step_update': {'step_type': 'agent_response'}},
        ]
        self.assertFalse(output.has_agent_stream_activity('\n'.join(map(json.dumps, startup))))
        for event in (
            {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'hello'}},
            {'type': 'item.started', 'item': {'type': 'command_execution', 'command': 'pwd'}},
            {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'hello'}]}},
            {'type': 'text', 'part': {'type': 'text', 'text': 'hello'}},
            {'type': 'message', 'role': 'assistant', 'content': 'hello'},
            {'event': 'step_update', 'step_update': {'conversation_id': 'c', 'step_index': 2, 'state': 'DONE',
                                                     'step_type': 'agent_response', 'usage': {'output_tokens': 801}}},
            {'event': 'step_update', 'step_update': {'conversation_id': 'c', 'step_index': 3, 'state': 'ACTIVE',
                                                     'step_type': 'tool', 'tool_name': 'run_command'}},
        ):
            with self.subTest(event=event):
                self.assertTrue(output.has_agent_stream_activity(json.dumps(event)))

    def test_partial_task_start_is_empty_and_old_nonprofile_launch_uses_pty(self):
        (self.directory/'START.json').unlink()
        self.assertEqual(self.capture(), '')
        self.record.pop('task_output');self.save()
        self.assertIsNone(self.capture())

    def test_foreign_parent_tag_workspace_or_native_never_returns_output(self):
        original=copy.deepcopy(self.start)
        for field, value in [('id','foreign'),('tag','other'),('workspace',str(self.root.parent))]:
            with self.subTest(field=field):
                self.start=copy.deepcopy(original);self.start['parent_session'][field]=value;self.save()
                with self.assertRaisesRegex(RuntimeError, 'task_output_start_conflict'):self.capture()

    def test_wrong_profile_prompt_time_cwd_and_output_directory_are_refused(self):
        original=copy.deepcopy(self.start)
        for field,value in [('profile','foreign'),('engine','foreign'),('prompt_sha256','foreign'),
                            ('started_ms',1),('started_ms',int(time.time()*1000)+60000),
                            ('cwd',str(self.root.parent)),('output_dir',str(self.root.parent))]:
            with self.subTest(field=field,value=value):
                self.start=dict(original,**{field:value});self.save()
                with self.assertRaisesRegex(RuntimeError, 'task_output_start_conflict'):self.capture()

    def test_previous_attempt_epoch_cannot_capture(self):
        for field,value in [('operation_id','attempt-old'),('epoch',1)]:
            with self.subTest(field=field):
                expected=dict(self.expected,**{field:value})
                with self.assertRaisesRegex(RuntimeError, 'task_output_fence_conflict'):
                    output.capture_task_output(self.task,expected,self.native)

    def test_serialized_path_traversal_is_refused(self):
        self.binding['parts']=['..','foreign'];self.save()
        with self.assertRaisesRegex(RuntimeError, 'task_output_fence_conflict'):self.capture()

    def test_symlinked_manifest_or_stdout_is_never_followed(self):
        for name in ['START.json','stdout.log']:
            with self.subTest(name=name):
                self.save();path=self.directory/name;path.unlink();path.symlink_to(self.root/'foreign')
                (self.root/'foreign').write_text('private sentinel')
                with self.assertRaises(OSError):self.capture()
                path.unlink()

    def test_symlinked_directory_and_launch_evidence_are_never_followed(self):
        path=self.root/'.local'/('launch-'+self.task+'.json');data=path.read_text();path.unlink()
        target=self.root/'foreign.json';target.write_text(data);path.symlink_to(target)
        with self.assertRaises(OSError):self.capture()
        path.unlink();path.write_text(data)
        old=self.directory.with_name('old');self.directory.rename(old);self.directory.symlink_to(old,target_is_directory=True)
        with self.assertRaises(OSError):self.capture()

    def test_oversized_start_is_refused_and_stdout_tail_is_bounded(self):
        (self.directory/'START.json').write_text('x'*131073)
        with self.assertRaisesRegex(RuntimeError,'task_output_record_too_large'):self.capture()
        self.save();(self.directory/'stdout.log').write_text('x'*100000+'TAIL')
        self.assertEqual(len(self.capture().encode()),65536)
        self.assertTrue(self.capture().endswith('TAIL'))

    def test_ack_payload_including_escaped_controls_is_bounded(self):
        for data in ['x'*65536,'\x00'*65536,'😀'*65536]:
            bounded=output.bounded_capture(data)
            self.assertLessEqual(len(json.dumps({'output':bounded},ensure_ascii=True).encode()),output.CAPTURE_RESULT_JSON_BYTES)
            self.assertLess(len(json.dumps({'epoch':2,'result':{'output':bounded}}).encode()),output.CAPTURE_ACK_BODY_BYTES)

    def test_actual_client_serialization_fits_command_ack_limits(self):
        for text in ['😀'*20000, '\x00'*20000, 'я'*20000]:
            with self.subTest(text_type=text[0]):
                payload={'epoch':2,'result':{'output':output.bounded_capture(text)}}
                response=mock.MagicMock()
                response.__enter__.return_value.read.return_value=b'{"ok":true}'
                opener=mock.MagicMock();opener.open.return_value=response
                with mock.patch('urllib.request.build_opener',return_value=opener):
                    Client('https://hub.test').request('POST','/api/sessions/s/commands/c/ack',payload)
                request=opener.open.call_args.args[0]
                self.assertLess(len(request.data),output.CAPTURE_ACK_BODY_BYTES)
                decoded=json.loads(request.data)
                self.assertLess(len(json.dumps(decoded['result'],ensure_ascii=False).encode()),output.CAPTURE_RESULT_JSON_BYTES)

    def test_full_64k_tail_preserves_marker_and_never_expands_split_utf8(self):
        for text in ['x'*65536, '\x00'*65536, '😀'*20000, 'я'*40000]:
            with self.subTest(kind=text[0]):
                bounded=output.bounded_capture(text+'END')
                self.assertLessEqual(len(bounded.encode()),65536)
                self.assertTrue(bounded.endswith('END'))
                self.assertNotIn('\ufffd',bounded)
                self.assertGreater(len(bounded.encode()),65000)
        self.assertEqual(output.bounded_capture('x'*65536),'x'*65536)

    def test_actual_retained_utf8_tail_discards_only_the_cut_codepoint(self):
        for text in ['😀'*20000+'END', 'я'*40000+'END', 'あ'*30000+'END']:
            with self.subTest(kind=text[0]):
                (self.directory/'stdout.log').write_text(text)
                captured=self.capture()
                self.assertEqual(captured,output.capture_tail(text))
                self.assertNotIn('\ufffd',captured)
                self.assertLessEqual(len(captured.encode()),65536)
                for limit in [1,2,3,4,7]:
                    self.assertEqual(output.capture_task_output(self.task,self.expected,self.native,limit=limit),
                                     output.capture_tail(text,limit))
        (self.directory/'stdout.log').write_bytes(b'x'*70000+b'\xffEND')
        self.assertIn('\ufffdEND',self.capture())

    def test_capture_transport_allowance_never_enlarges_other_requests(self):
        payload={'epoch':2,'result':{'output':'\x00'*65536}}
        for path in ['/api/heartbeat','/api/sessions/s/finish',
                     '/api/sessions/s/commands/c/ack?safety=operator_stop',
                     '/api/machines/h/native/n/commands/c/ack']:
            with self.subTest(path=path),self.assertRaisesRegex(ValueError,'request too large'):
                Client('https://hub.test').request('POST',path,payload)
        for result in [{'output':'x'*65537},{'stopped':True,'output':'\x00'*65536},
                       {'output':'\x00'*65536,'capture_binding':{'unknown':'x'*2000}}]:
            with self.subTest(keys=list(result)),self.assertRaisesRegex(ValueError,'request too large'):
                Client('https://hub.test').request('POST','/api/sessions/s/commands/c/ack',{'epoch':2,'result':result})

    def test_profile_launch_passes_exact_output_directory_and_records_binding(self):
        config={'routes':{'codex':{'provider':'codex','profile':'local-codex'}}}
        launcher=native_launch.NativeLauncher(config)
        spec=dict(self.spec,operation_id='attempt-next',engine='codex',model='gpt-6.1-sol',timeout_seconds=90)
        command=launcher.profile_command(self.task,spec,config['routes']['codex'],'synthetic prompt')
        self.assertEqual(command[command.index('--output-dir')+1],str(self.root.joinpath(*spec['_task_output']['parts'])))
        self.assertNotEqual(spec['_task_output']['parts'],self.binding['parts'])

    def test_windows_without_dir_fd_still_retains_and_reads_stdout(self):
        # Regression (intake 42b42c9b): Windows lacks dir_fd/O_NOFOLLOW; headless capture was
        # empty while running and task_output_unavailable after exit.
        with mock.patch.object(output,'_dirfd_supported',return_value=False):
            spec=dict(self.spec,operation_id='attempt-win')
            binding=output.prepare_output('hub2-session-2',spec,'local','codex','prompt')
            self.assertIsNotNone(binding)
            self.assertTrue(self.root.joinpath(*binding['parts']).is_dir())
            self.assertEqual(self.capture(),'actual child output\n')
            self.assertEqual(self.retained(),'actual child output\n')
            self.assertEqual(output.capture_tail('x'*70000),'x'*65536)

    def test_windows_fallback_never_follows_links(self):
        with mock.patch.object(output,'_dirfd_supported',return_value=False):
            log=self.directory/'stdout.log';log.unlink()
            outside=self.root.parent/'outside-secret.txt';outside.write_text('secret')
            self.addCleanup(lambda:outside.unlink(missing_ok=True))
            try:log.symlink_to(outside)
            except OSError:self.skipTest('symlinks unavailable')
            with self.assertRaises(RuntimeError):self.retained()

    def retained(self):
        for path in (self.root/'.local'/('launch-'+self.task+'.json'),self.directory/'START.json'):
            if path.exists() and not path.is_symlink():path.chmod(0o600)
        # Actual aplexer stdout is 0664 inside the private 0700 attempt dir.
        if (self.directory/'stdout.log').exists():(self.directory/'stdout.log').chmod(0o664)
        return output.capture_task_output(self.task,self.expected,self.native,retained_only=True)

    def test_retained_read_uses_private_attempt_without_requiring_stdout_mode_600(self):
        self.assertEqual(self.retained(),'actual child output\n')
        self.assertEqual((self.directory.stat().st_mode & 0o777),0o700)

    def test_missing_retained_records_never_select_native_pane_fallback(self):
        for path in (self.root/'.local'/('launch-'+self.task+'.json'),self.directory/'START.json',self.directory/'stdout.log'):
            saved=path.read_bytes();path.unlink()
            with self.subTest(path=path.name),self.assertRaisesRegex(RuntimeError,'task_output_unavailable'):
                self.retained()
            path.write_bytes(saved)
        self.record.pop('task_output');self.save()
        with self.assertRaisesRegex(RuntimeError,'task_output_unavailable'):self.retained()

    def test_retained_attempt_directory_hardlinks_and_duplicate_metadata_fail_closed(self):
        self.retained();self.directory.chmod(0o755)
        with self.assertRaisesRegex(RuntimeError,'private_path_required'):self.retained()
        self.directory.chmod(0o700)
        os.link(self.directory/'stdout.log',self.root/'outside-output-link')
        with self.assertRaisesRegex(RuntimeError,'file_invalid'):self.retained()
        (self.root/'outside-output-link').unlink()
        manifest=self.root/'.local'/('launch-'+self.task+'.json')
        manifest.write_text('{"session_id":"foreign",'+manifest.read_text()[1:]);manifest.chmod(0o600)
        with self.assertRaisesRegex(RuntimeError,'record_invalid'):self.retained()

    def test_bound_capture_metadata_and_output_together_fit_ack_budget(self):
        meta={'capture_binding':{'native_id':self.native,'operation_id':'op-'+('x'*100),'request_digest':'a'*64},'capture_source':'retained_task_output'}
        for text in ('\x00'*20000,'😀'*20000,'plain'*10000):
            raw=output.bounded_capture(text,meta)
            self.assertLessEqual(len(json.dumps({**meta,'output':raw},ensure_ascii=True).encode()),output.CAPTURE_RESULT_JSON_BYTES)
        with self.assertRaisesRegex(RuntimeError,'capture_fence_conflict'):
            output.bounded_capture('content',{'invalid':'x'*2000})


    def test_missing_or_malformed_prompt_digest_and_boolean_schema_never_qualify_retained_output(self):
        original_start=copy.deepcopy(self.start);original_binding=copy.deepcopy(self.binding)
        for digest in (None,'','not-a-hash'):
            self.binding['prompt_sha256']=digest;self.start['prompt_sha256']=digest;self.save()
            with self.assertRaisesRegex(RuntimeError,'task_output_start_conflict'):self.retained()
        self.binding=original_binding;self.start=original_start;self.start['schema_version']=True;self.save()
        with self.assertRaisesRegex(RuntimeError,'task_output_start_conflict'):self.retained()

    def test_owned_group_writable_parents_allow_only_the_private_attempt_boundary(self):
        (self.root/'.local').chmod(0o775)
        (self.root/'.local/hub2-output').chmod(0o775)
        self.assertEqual(self.retained(),'actual child output\n')
        for mode in (0o770,0o775,0o777):
            self.directory.chmod(mode)
            with self.subTest(attempt_mode=oct(mode)),self.assertRaisesRegex(RuntimeError,'private_path_required'):
                self.retained()
        self.directory.chmod(0o700)
        (self.root/'.local').chmod(0o777)
        with self.assertRaisesRegex(RuntimeError,'private_path_required'):self.retained()


class OutputActivityTest(unittest.TestCase):
    """Progress watchdog signal (intake 85929613): newest stdout/stderr write of the attempt."""
    def setUp(self):
        base = Path(__file__).resolve().parents[3] / '.local' / 'tmp'
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.directory = self.root.joinpath(*output.output_parts('hub2-s1', 'op-1:0', 3))
        self.directory.mkdir(parents=True)
        self.start(['claude', '-p', 'goal', '--output-format', 'stream-json', '--verbose'])

    def start(self, argv):
        (self.directory / 'START.json').write_text(json.dumps({'argv': argv}))

    def test_newest_log_write_is_reported_in_ms(self):
        (self.directory / 'stdout.log').write_text('{}')
        (self.directory / 'stderr.log').write_text('')
        os.utime(self.directory / 'stdout.log', (1000, 1000))
        os.utime(self.directory / 'stderr.log', (2000, 2000))
        self.assertEqual(output.output_activity_ms('hub2-s1', 'op-1:0', 3, str(self.root)), 2_000_000)

    def test_plain_text_launch_proves_nothing(self):
        (self.directory / 'stdout.log').write_text('')
        self.start(['claude', '-p', 'goal'])
        self.assertIsNone(output.output_activity_ms('hub2-s1', 'op-1:0', 3, str(self.root)))
        for argv in (['codex', 'exec', '--json', 'g'], ['go', 'run', '--format', 'json', 'g'], ['agy', '--output-format', 'stream-json', '-p', 'g']):
            self.start(argv)
            self.assertIsInstance(output.output_activity_ms('hub2-s1', 'op-1:0', 3, str(self.root)), int)

    def test_missing_foreign_or_linked_output_is_unknown(self):
        self.assertIsNone(output.output_activity_ms('hub2-s1', 'op-1:0', 3, str(self.root)))
        self.assertIsNone(output.output_activity_ms('hub2-s1', 'op-1:0', 4, str(self.root)))
        self.assertIsNone(output.output_activity_ms('bad/id', 'op-1:0', 3, str(self.root)))
        self.assertIsNone(output.output_activity_ms('hub2-s1', 'op-1:0', 3, str(self.root / 'missing')))
        target = self.root / 'elsewhere.log'
        target.write_text('x')
        if hasattr(os, 'symlink'):
            os.symlink(target, self.directory / 'stdout.log')
            self.assertIsNone(output.output_activity_ms('hub2-s1', 'op-1:0', 3, str(self.root)))


class NativeProgressTest(unittest.TestCase):
    def bridge(self):
        from agent_hub_host.agent import Bridge
        bridge = Bridge.__new__(Bridge)
        return Bridge, bridge

    def test_progress_is_newest_of_pty_hooks_output_log_and_open_tool_call(self):
        from agent_hub_host import agent
        _, bridge = self.bridge()
        row = {'session_id': 's1', 'operation_id': 'op-1:0', 'epoch': 3, 'workspace': '/nonexistent'}
        status = {'reported_state_event_ms': 4_000, 'containment_cgroup': '/x.scope'}
        def run(out, tool, spawned, now=9_000_000):
            with mock.patch.object(output, 'output_activity_ms', return_value=out), \
                    mock.patch.object(output, 'open_stream_tool_call', return_value=tool), \
                    mock.patch.object(output, 'spawned_tool_process', return_value=spawned), \
                    mock.patch.object(agent.time, 'time', return_value=now):
                return bridge._native_progress(row, status, 1_000)
        # No open tool and only launch-time processes: last output write.
        self.assertEqual(run(50_000, False, False), 50_000)
        # Unanswered stream tool call (MCP/in-process) or spawned tool/background process: work now.
        self.assertEqual(run(50_000, True, False), 9_000_000_000)
        self.assertEqual(run(50_000, False, True), 9_000_000_000)
        # Unknown output, stream or process accounting never proves silence.
        self.assertIsNone(run(None, False, False))
        self.assertIsNone(run(50_000, None, False))
        self.assertIsNone(run(50_000, False, None))
        # Empty signal set never raises.
        with mock.patch.object(output, 'output_activity_ms', return_value=0), \
                mock.patch.object(output, 'open_stream_tool_call', return_value=False), \
                mock.patch.object(output, 'spawned_tool_process', return_value=False):
            self.assertIsNone(bridge._native_progress(row, {'containment_cgroup': '/x.scope'}, None))

    def fake_tree(self):
        import shutil
        base = Path(tempfile.mkdtemp(dir=Path(__file__).resolve().parents[3] / '.local' / 'tmp'))
        self.addCleanup(shutil.rmtree, base, True)
        cg, proc = base / 'cg', base / 'proc'
        (cg / 'w.scope' / 'child').mkdir(parents=True)
        proc.mkdir()
        hz = os.sysconf('SC_CLK_TCK')
        def add(pid, where, state, start_ms):
            with open(cg / 'w.scope' / where / 'cgroup.procs', 'a') as handle:
                handle.write(f'{pid}\n')
            (proc / str(pid)).mkdir()
            tail = f'{state} ' + ' '.join(['0'] * 18) + f' {start_ms * hz // 1000} 0 0\n'
            (proc / str(pid) / 'stat').write_text(f'{pid} (a (b)) ' + tail)
        (cg / 'w.scope' / 'cgroup.procs').write_text('')
        (cg / 'w.scope' / 'child' / 'cgroup.procs').write_text('')
        return cg, proc, add

    def test_spawned_tool_process_counts_any_post_launch_process_in_the_tree(self):
        cg, proc, add = self.fake_tree()
        check = lambda: output.spawned_tool_process('/w.scope', root=str(cg), proc=str(proc))
        add(10, '.', 'S', 100_000)          # wrapper
        add(11, 'child', 'S', 100_500)      # engine
        add(12, 'child', 'S', 110_000)      # MCP server at launch
        self.assertIs(check(), False)
        add(13, 'child', 'Z', 900_000)      # finished tool (zombie) is not open
        self.assertIs(check(), False)
        add(14, 'child', 'S', 700_000)      # parallel build started long ago, still running
        self.assertIs(check(), True)
        self.assertIsNone(output.spawned_tool_process('/a/../etc', root=str(cg), proc=str(proc)))
        self.assertIsNone(output.spawned_tool_process(None))
        self.assertIsNone(output.spawned_tool_process('/missing.scope', root=str(cg), proc=str(proc)))

    def test_unreadable_nested_cgroup_is_unknown_not_silence(self):
        cg, proc, add = self.fake_tree()
        add(10, '.', 'S', 100_000)
        (cg / 'w.scope' / 'child' / 'cgroup.procs').unlink()
        self.assertIsNone(output.spawned_tool_process('/w.scope', root=str(cg), proc=str(proc)))

    def test_open_stream_tool_call_tracks_unanswered_tool_use_and_codex_items(self):
        import shutil
        base = Path(tempfile.mkdtemp(dir=Path(__file__).resolve().parents[3] / '.local' / 'tmp'))
        self.addCleanup(shutil.rmtree, base, True)
        out = base.joinpath(*output.output_parts('hub2-s1', 'op-1:0', 3))
        out.mkdir(parents=True)
        check = lambda: output.open_stream_tool_call('hub2-s1', 'op-1:0', 3, str(base))
        self.assertIsNone(check())
        start = lambda engine, argv: (out / 'START.json').write_text(json.dumps({'engine': engine, 'argv': argv}))
        claude = ['x', '-p', '--output-format', 'stream-json']
        start('claude', claude)
        self.assertIsNone(check())  # no stdout yet
        use = lambda i: json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': i, 'name': 'Bash'}]}})
        result = lambda i: json.dumps({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': i}]}})
        (out / 'stdout.log').write_text('partial-line}\n' + use('a') + '\n' + use('b') + '\n' + result('b') + '\n')
        self.assertIs(check(), True)   # parallel call a still running after b answered
        (out / 'stdout.log').write_text(use('a') + '\n' + result('a') + '\n' + result('older') + '\n')
        self.assertIs(check(), False)
        # Formats we do not parse are unknown (opencode reports a tool only once finished).
        start('opencode', ['x', '--format', 'json'])
        self.assertIsNone(check())
        start('claude', ['x', '-p'])
        self.assertIsNone(check())
        # Oversized logs are unknown, not tail-guessed.
        start('claude', claude)
        with mock.patch.object(output, 'OPEN_TOOL_MAX_BYTES', 10):
            self.assertIsNone(check())
        start('codex', ['x', 'exec', '--json'])
        (out / 'stdout.log').write_text(json.dumps({'type': 'item.started', 'item': {'id': 'item_1'}}) + '\n')
        self.assertIs(check(), True)
        (out / 'stdout.log').write_text(json.dumps({'type': 'item.started', 'item': {'id': 'item_1'}}) + '\n'
                                        + json.dumps({'type': 'item.completed', 'item': {'id': 'item_1'}}) + '\n')
        self.assertIs(check(), False)

