"""End-to-end checks for model-scoped pulses and guidance waits."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

try:
    from ._mcp_test_base import FAKE_CODEX_SCRIPT, McpServerTestBase, codex_run, mcp_server
    from .test_runtime_broker import FAKE, eventually, wire
except ImportError:
    from _mcp_test_base import FAKE_CODEX_SCRIPT, McpServerTestBase, codex_run, mcp_server
    from test_runtime_broker import FAKE, eventually, wire


# Only the upstream CLI is synthetic. Deliver JSONL from a real subprocess, one batch at a time.
_STREAM = r'''
root = Path(__file__).parent
seq = 0
until = time.monotonic() + 30
while out_file and not (root / 'finish').exists() and time.monotonic() < until:
    batch = root / f'events-{seq}'
    if batch.exists():
        for line in batch.read_text(encoding='utf-8').splitlines():
            print(line, flush=True)
        seq += 1
    time.sleep(0.01)
'''

_PRIVATE = {'guidance_seq', 'latest_commentary', 'recent_steps', 'consecutive_command_failures',
            'live_touched_files', 'live_touched_files_more', 'latest_event'}


class TestProactiveCollab(McpServerTestBase):
    @contextmanager
    def _stream(self, **params):
        source = FAKE_CODEX_SCRIPT.replace('time.sleep(sleep_sec)', _STREAM)
        (self.root / 'fake_codex.py').write_text(source, encoding='utf-8', newline='\n')
        started = self._runtime_tool('start_codex_task', cwd=str(self.workdir), prompt='verify caller contract',
                                     mode=params.pop('mode', 'read-only'), **params)
        rid = started['run_id']
        state = self.manager._runs[rid]
        try:
            self.assertEqual(state.backend, 'exec')
            eventually(lambda: state.completed_commands == 1)
            yield state, {'run_id': rid, 'reply_token': started['reply_token']}
        finally:
            (self.root / 'finish').touch()
            self.assertTrue(state.done_event.wait(10))

    def _emit(self, seq, items):
        batch = self.root / 'batch.tmp'
        batch.write_text(''.join(json.dumps({'type': 'item.completed', 'item': item}) + '\n'
                                 for item in items), encoding='utf-8', newline='\n')
        batch.replace(self.root / f'events-{seq}')

    @staticmethod
    def _cmd(n, code=1):
        return {'id': f'command-{n}', 'type': 'command_execution', 'status': 'completed',
                'command': f'check-module-{n}', 'exit_code': code, 'aggregated_output': 'diagnose missing input'}

    def _poll(self, name, **kwargs):
        response = self._call_tool_raw(513, name, kwargs)
        self.assertNotIn('error', response)
        result = response['result']
        return result['structuredContent'], result['content'][0]['text']

    def test_guidance_schema_and_invalid_cursors_are_rejected_before_wait(self):
        desc = next(t for t in mcp_server.TOOLS_DEF if t['name'] == 'wait_codex_task')
        props = desc['inputSchema']['properties']
        self.assertEqual(props['after_guidance_seq'], props['after_control_seq'])
        for cursor in (None, 2, [], {'a': -1}, {'a': 1.0}, {'a': True}, {'a': '1'}, {'': 2}):
            with self.subTest(cursor=cursor):
                result = self._call_tool_raw(512, 'wait_codex_task', {'run_id': 'a', 'after_guidance_seq': cursor})
                self.assertIn('after_guidance_seq', self._assert_rejected(result))

    def test_exec_guidance_wait_wakes_once_and_rearms_after_success(self):
        with self._stream() as (state, access), ThreadPoolExecutor(1) as pool:
            rid = state.run_id
            waiting = threading.Event()
            wait = self.manager._any_done_cond.wait

            def ready(**kwargs):
                waiting.set()
                return wait(**kwargs)

            with mock.patch.object(self.manager._any_done_cond, 'wait', side_effect=ready):
                pending = pool.submit(self._poll, 'wait_codex_task', timeout=7, **access)
                self.assertTrue(waiting.wait(2))
                self._emit(0, [self._cmd(i) for i in range(3)])
                first, text = pending.result(timeout=3)
            self.assertEqual(first.get('wake_reason'), 'needs_guidance')
            self.assertEqual(first['guidance_seq'], 1)
            self.assertEqual(first['consecutive_command_failures'], 3)
            self.assertEqual(first['guidance_run_ids'], [rid])
            self.assertTrue(first['recent_errors'])
            for word in ('after_guidance_seq', 'steer_codex_task', 'check-module-2', 'needs_guidance'):
                self.assertIn(word, text)
            self._emit(1, [self._cmd(3)])
            eventually(lambda: state.completed_commands == 5)
            # Both explicit cursors and old clients that omit the new parameter must actually block.
            for cursor in ({'after_guidance_seq': {rid: 1}}, {}):
                started = time.monotonic()
                payload, _ = self._poll('wait_codex_task', timeout=1, **access, **cursor)
                self.assertTrue(payload.get('wait_timed_out'))
                self.assertGreaterEqual(time.monotonic() - started, 0.85)
            self._emit(2, [self._cmd(4, 0), *(self._cmd(n) for n in range(5, 8))])
            second, _ = self._poll('wait_codex_task', timeout=5, after_guidance_seq={rid: 1}, **access)
            self.assertEqual((second['wake_reason'], second['guidance_seq']), ('needs_guidance', 2))
        final = self._runtime_tool('wait_codex_task', timeout=1, **access)
        self.assertEqual(final['status'], 'done')
        self.assertFalse(_PRIVATE.intersection(final))

    def test_exec_loop_and_stalled_wake_without_another_event(self):
        with self._stream() as (state, access):
            rid = state.run_id
            self._emit(0, [{'type': 'mcp_tool_call', 'id': f'tool-{n}', 'tool': 'verify',
                            'arguments': {'target': 'same'}} for n in range(6)])
            loop, _ = self._poll('wait_codex_task', timeout=5, **access)
            self.assertEqual((loop['wake_reason'], loop['health'], loop['guidance_seq']),
                             ('needs_guidance', 'loop_warning', 1))
            # Move the actual worker just before the idle edge; no more events until cleanup.
            with state.lock:
                state.last_activity_at = time.time() - 179.80
            start = time.monotonic()
            stuck, _ = self._poll('wait_codex_task', timeout=5, after_guidance_seq={rid: 1}, **access)
            self.assertEqual((stuck['wake_reason'], stuck['health'], stuck['guidance_seq']),
                             ('needs_guidance', 'stalled', 2))
            self.assertLess(time.monotonic() - start, 2)
            again, _ = self._poll('wait_codex_task', timeout=1, after_guidance_seq={rid: 2}, **access)
            self.assertTrue(again.get('wait_timed_out'))

    def test_model_pulse_requires_real_authorization_and_never_reads_the_event_log(self):
        with self._stream() as (state, access):
            self._emit(0, [{'type': 'agent_message', 'id': 'comment',
                            'text': 'private-plan\n\x1b[31mcheck\x1b[0m ' + ('x' * 200)},
                           *(self._cmd(i) for i in range(3))])
            eventually(lambda: state.completed_commands == 4)
            rid = state.run_id
            with (mock.patch.object(self.manager, 'get_run_events', side_effect=AssertionError('no log scan')),
                  mock.patch.object(codex_run, 'run_git_limited', side_effect=AssertionError('read-only'))):
                for scope in ('', 'unrelated'):
                    with mock.patch.dict(os.environ, {'ANTIGRAVITY_CONVERSATION_ID': scope}):
                        args = access if scope else {'run_id': rid}
                        for tool in ('get_codex_task_status', 'wait_codex_task'):
                            obj, text = self._poll(tool, **args, **({'timeout': 1} if tool.startswith('wait') else {}))
                            run = obj['runs'][0] if 'runs' in obj else obj
                            self.assertIs(run['authorized'], False)
                            self.assertFalse(_PRIVATE.intersection(run))
                            self.assertNotIn('needs_guidance', json.dumps(obj))
                            self.assertNotIn('private-plan', json.dumps(obj) + text)
                            self.assertNotIn('check-module', json.dumps(obj) + text)
                obj, text = self._poll('get_codex_task_status', **access)
                run = obj['runs'][0]
                self.assertTrue(run['authorized'])
                self.assertIn('private-plan', text)
                self.assertLessEqual(len(run['latest_commentary']), 160)
                self.assertNotIn('\n', run['latest_commentary'])
                self.assertEqual(len(run['recent_steps']), 3)
                self.assertEqual(run['latest_event']['kind'], 'command')
                self.assertNotIn('output', run['latest_event'])
                self.assertNotIn('live_touched_files', run)
                self.assertNotIn('events', run)
                self.assertEqual(self._poll('wait_codex_task', **access, timeout=2)[0]['wake_reason'], 'needs_guidance')
            for tool, args in (('get_run_events', {'run_id': rid}), ('list_runs', {}), ('get_history', {})):
                # App tools stay callable. No new pulse keys in a raw or nested run snapshot.
                obj, text = self._poll(tool, **args)
                for key in _PRIVATE:
                    self.assertNotIn(f'"{key}":', json.dumps(obj) + text)

    def test_worktree_sample_is_real_throttled_lock_free_and_only_after_authorization(self):
        self._init_review_repo()
        manager = self.manager
        with self._stream(mode='write', worktree='pulse-files') as (state, access):
            rid = state.run_id
            tree = Path(state.cwd)
            self.assertNotEqual(tree, self.workdir)
            (tree / 'working.txt').write_bytes(b'edit')
            for i in range(11):
                (tree / f'file {i:02}.py').touch()
            (tree / '.env').touch()
            real = codex_run.run_git_limited
            samples = []
            entered, release = threading.Event(), threading.Event()

            def check(path, args, **kw):
                if 'status' in args:
                    self.assertEqual(path, tree)
                    self.assertLessEqual(kw['timeout'], 2)
                    self.assertFalse(state.lock._is_owned())
                    for lock in (manager._lock, manager._cache_lock, manager._live_files._lock):
                        self.assertTrue(lock.acquire(timeout=0.2))
                        lock.release()
                    for name in ('.thread-groups.lock', '.run-lifecycle.lock'):
                        with codex_run.run_state_lock(manager._groups_path, lock_name=name, timeout=0.3):
                            pass
                    with codex_run.run_state_lock(manager._state_path(rid), timeout=0.3):
                        pass
                    samples.append(path)
                    entered.set()
                    self.assertTrue(release.wait(4))
                return real(path, args, **kw)

            with mock.patch.object(codex_run, 'run_git_limited', wraps=real, side_effect=check), ThreadPoolExecutor(2) as pool:
                self._poll('get_codex_task_status', run_id=rid)
                self.assertEqual(samples, [])
                first = pool.submit(self._poll, 'get_codex_task_status', **access)
                try:
                    self.assertTrue(entered.wait(3))
                    other, _ = pool.submit(self._poll, 'get_codex_task_status', **access).result(timeout=2)
                    self.assertNotIn('live_touched_files', other['runs'][0])
                    self.assertEqual(len(samples), 1)
                finally:
                    release.set()
                result, text = first.result(timeout=3)
                run = result['runs'][0]
                files = run['live_touched_files']
                self.assertEqual(len(files), 10)
                self.assertIn('file 00.py', files)
                self.assertNotIn('.env', files)
                self.assertTrue(all(not Path(f).is_absolute() for f in files))
                self.assertEqual(run['live_touched_files_more'], 2)
                self.assertIn('(+2 more)', text)
                files.clear()  # Caller mutation cannot corrupt the shared cache.
                (tree / 'added-later.txt').touch()
                obj, _ = self._poll('wait_codex_task', **access, timeout=1)
                self.assertEqual(len(obj['live_touched_files']), 10)
                self.assertEqual(len(samples), 1)
                with mock.patch('codex_live_progress.time', wraps=time) as timer:
                    timer.monotonic.return_value = time.monotonic() + 5.1
                    refreshed, _ = self._poll('get_codex_task_status', **access)
                self.assertEqual(refreshed['runs'][0]['live_touched_files_more'], 3)
                self.assertEqual(len(samples), 2)

    def test_failed_git_sample_does_not_delay_retries_or_leak_filenames(self):
        self._init_review_repo()
        with self._stream(mode='write', worktree='offline') as (_, access):
            with mock.patch.object(codex_run, 'run_git_limited', side_effect=subprocess.TimeoutExpired('git', 2)) as git:
                for _ in range(2):
                    status, _ = self._poll('get_codex_task_status', **access)
                    self.assertTrue(status['runs'][0]['authorized'])
                    self.assertNotIn('live_touched_files', status['runs'][0])
                git.assert_called_once()

    def test_in_place_write_never_samples_the_users_tree(self):
        self._init_review_repo()
        with self._stream(mode='write') as (_, access), mock.patch.object(
            codex_run, 'run_git_limited', side_effect=AssertionError('sampled primary checkout')
        ):
            status, _ = self._poll('get_codex_task_status', **access)
            self.assertNotIn('live_touched_files', status['runs'][0])

    def test_ipc_wait_scopes_guidance_by_run_and_preserves_control_priority(self):
        from runtime_broker import RuntimeBroker, RuntimeBrokerClient, RuntimeBrokerServer

        broker = RuntimeBroker(self.data_dir)
        launch = broker.start_managed_turn

        def start(group_id, **params):
            params['cmd'] = [sys.executable, '-B', '-u', '-c', FAKE, str(self.root)]
            return launch(group_id, **params)

        def fail_commands(rid):
            view = broker.get_run(rid)
            client = broker._run(rid).client
            for n in range(3):
                client._dispatch_notification('item/completed', {
                    'threadId': view['thread_id'], 'turnId': view['turn_id'],
                    'item': {'id': f'fail-{n}', 'type': 'commandExecution', 'exitCode': 1,
                             'command': f'check-{rid}-{n}', 'aggregatedOutput': 'missing file'},
                })

        with RuntimeBrokerServer(self.data_dir, broker=broker), mock.patch.object(broker, 'start_managed_turn', start):
            self.manager.broker = RuntimeBrokerClient(self.data_dir)
            left, right = [self._runtime_tool('start_codex_task', cwd=str(self.workdir), mode='read-only',
                                               prompt=label) for label in ('first', 'second')]
            a, b = left['run_id'], right['run_id']
            both = {a: left['reply_token'], b: right['reply_token']}
            self.assertFalse(_PRIVATE.intersection(left))
            try:
                view = broker.get_run(b)
                broker._run(b).client._dispatch_notification('error.willRetry', {
                    'threadId': view['thread_id'], 'turnId': view['turn_id'],
                    'error': {'message': 'private-retry-detail'},
                })
                eventually(lambda: 'private-retry-detail' in broker.get_run(b)['recent_errors'])
                with mock.patch.dict(os.environ, {'ANTIGRAVITY_CONVERSATION_ID': 'foreign'}):
                    for tool, args in (('get_run_events', {'run_id': b}), ('list_runs', {}), ('get_history', {})):
                        obj, brief = self._poll(tool, **args)
                        self.assertNotIn('private-retry-detail', json.dumps(obj) + brief)
                trusted = self.server._call_tool('get_run_events', {'run_id': b}, trusted_ui=True)
                self.assertIn('private-retry-detail', trusted['structuredContent']['recent_errors'])
                fail_commands(b)
                eventually(lambda: broker.get_run(b).get('guidance_seq') == 1)
                with ThreadPoolExecutor(1) as pool:
                    entered = threading.Event()
                    original_wait = broker.wait_for_events

                    def record(run_ids, **kwargs):
                        if kwargs.get('after_guidance_seq') == {a: 0} and kwargs.get('timeout', 0) > 0:
                            entered.set()
                        return original_wait(run_ids, **kwargs)

                    with mock.patch.object(broker, 'wait_for_events', side_effect=record):
                        pending = pool.submit(self._poll, 'wait_codex_task', run_ids=[a, b], timeout=6,
                                              after_control_seq={a: 0, b: 0}, after_guidance_seq={a: 0, b: 0},
                                              reply_tokens={a: both[a]})
                        self.assertTrue(entered.wait(3))
                        self.assertFalse(pending.done())
                        fail_commands(a)
                        data, text = pending.result(timeout=3)
                self.assertEqual(data['wake_reason'], 'needs_guidance')
                self.assertEqual(data['guidance_run_ids'], [a])
                self.assertEqual(data['runs'][0]['guidance_seq'], 1)
                self.assertIn(f'check-{a}-2', text)
                self.assertNotIn(f'check-{b}', json.dumps(data) + text)
                self.assertFalse(_PRIVATE.intersection(data['runs'][1]))
                unconsumed, _ = self._poll('wait_codex_task', run_ids=[a, b], timeout=2,
                                            after_guidance_seq={a: 1}, reply_tokens=both)
                self.assertEqual(unconsumed['guidance_run_ids'], [b])
                start_wait = time.monotonic()
                quiet, _ = self._poll('wait_codex_task', run_ids=[a, b], timeout=1,
                                      after_guidance_seq={a: 1, b: 1}, reply_tokens=both)
                self.assertEqual(quiet['wake_reason'], 'timeout')
                self.assertGreaterEqual(time.monotonic() - start_wait, 0.85)
                broker._run(a).client.request('test/question', {})
                eventually(lambda: broker.get_run(a)['pending_questions'])
                prompt, _ = self._poll('wait_codex_task', run_ids=[a, b], timeout=2, reply_tokens=both,
                                       after_control_seq={a: 0, b: 0}, after_guidance_seq={a: 0, b: 0})
                self.assertEqual(prompt['wake_reason'], 'question_pending')
                self.assertNotIn('guidance_run_ids', prompt)
            finally:
                for rid in (a, b):
                    broker._run(rid).client.request('test/complete', {'status': 'interrupted'})
                eventually(lambda: all(broker.get_run(rid)['status'] == 'cancelled' for rid in (a, b)))
                self.manager.wait_runs([a, b], timeout=5)

    def test_default_waiters_share_an_edge_without_consuming_each_others_wake(self):
        with self._stream() as (state, access), ThreadPoolExecutor(2) as pool:
            entered = set()
            sleeping = threading.Event()
            wait = self.manager._any_done_cond.wait

            def ready(**kwargs):
                entered.add(threading.get_ident())  # protected by the actual manager Condition
                if len(entered) == 2:
                    sleeping.set()
                return wait(**kwargs)

            with mock.patch.object(self.manager._any_done_cond, 'wait', side_effect=ready):
                requests = [pool.submit(self._poll, 'wait_codex_task', timeout=5, **access) for _ in range(2)]
                self.assertTrue(sleeping.wait(2))
                self._emit(0, [self._cmd(n) for n in range(3)])
                for request in requests:
                    answer, _ = request.result(3)
                    self.assertEqual(answer.get('wake_reason'), 'needs_guidance')
                    self.assertEqual(answer['still_running_ids'], [state.run_id])
                    self.assertFalse(answer['wait_timed_out'])

    def test_host_authorization_with_a_second_manager_reads_only_the_sanitized_snapshot(self):
        with mock.patch.dict(os.environ, {'ANTIGRAVITY_CONVERSATION_ID': 'original-owner'}), self._stream() as (state, access):
            self._emit(0, [{'id': 'plan', 'type': 'agent_message', 'text': 'spec change: check old callers'},
                           *(self._cmd(n) for n in range(3))])
            path = self.manager._state_path(state.run_id)
            eventually(lambda: json.loads(path.read_text(encoding='utf-8')).get('guidance_seq') == 1)
            reader = mcp_server.RunManager(self.data_dir, self.codex_home)
            try:
                with mock.patch.object(reader, '_read_persisted_events', side_effect=AssertionError('read events.jsonl')):
                    obj = reader.get_status([state.run_id], model_visible=True)['runs'][0]
                    self.assertEqual(obj['latest_commentary'], 'spec change: check old callers')
                    self.assertEqual(obj['guidance_seq'], 1)
                    with mock.patch.dict(os.environ, {'ANTIGRAVITY_CONVERSATION_ID': 'other-owner'}):
                        foreign = reader.get_status([state.run_id], model_visible=True,
                                                    reply_token=access['reply_token'])['runs'][0]
                        self.assertFalse(foreign['authorized'])
                        self.assertFalse(_PRIVATE.intersection(foreign))
            finally:
                reader.shutdown()

    def test_long_poll_started_before_turn_ack_observes_the_first_running_warning(self):
        from runtime_broker import RuntimeBroker, RuntimeBrokerClient, RuntimeBrokerServer

        broker = RuntimeBroker(self.data_dir)
        launch = broker.start_managed_turn
        poll = broker.wait_for_events
        entered = threading.Event()

        def pause_thread_start(group_id, **params):
            params['cmd'] = [sys.executable, '-u', '-c', FAKE, str(self.root), 'thread/start']
            return launch(group_id, **params)

        def observe(run_ids, **kwargs):
            if kwargs.get('timeout', 0) > 0:
                entered.set()
            return poll(run_ids, **kwargs)

        with (RuntimeBrokerServer(self.data_dir, broker=broker),
              mock.patch.object(broker, 'start_managed_turn', pause_thread_start),
              mock.patch.object(broker, 'wait_for_events', observe),
              mock.patch.dict(os.environ, {'ANTIGRAVITY_CONVERSATION_ID': 'launch-owner'}),
              ThreadPoolExecutor(2) as pool):
            self.manager.broker = RuntimeBrokerClient(self.data_dir)
            starting = pool.submit(self._runtime_tool, 'start_codex_task', cwd=str(self.workdir),
                                   mode='read-only', prompt='startup coverage')
            eventually(lambda: wire(self.root, 'thread/start'))
            with self.manager._lock:
                rid, = self.manager._runs
            peer = broker._run(rid).client
            try:
                pending = pool.submit(self._poll, 'wait_codex_task', run_id=rid, timeout=8)
                self.assertTrue(entered.wait(3))
                self.assertEqual(broker.get_run(rid)['status'], 'starting')
            finally:
                peer.request('test/release', {'method': 'thread/start'})
            try:
                self.assertEqual(starting.result(timeout=3)['run_id'], rid)
                view = broker.get_run(rid)
                for i in range(3):
                    peer._dispatch_notification('item/completed', {
                        'threadId': view['thread_id'], 'turnId': view['turn_id'],
                        'item': {'id': f'cmd-{i}', 'type': 'commandExecution', 'command': 'verify', 'exitCode': 1},
                    })
                result, _ = pending.result(timeout=3)
                self.assertEqual(result.get('wake_reason'), 'needs_guidance')
                self.assertEqual(result['guidance_seq'], 1)
            finally:
                peer.request('test/complete', {'status': 'interrupted'})
                eventually(lambda: broker.get_run(rid)['status'] == 'cancelled')
                self.manager.wait_runs([rid], timeout=5)

    def test_live_worktree_files_accepts_unresolved_data_dir(self):
        import codex_live_progress

        self._init_review_repo()
        wt = codex_run.create_isolated_worktree(self.workdir, 'unnorm-wt', '20261224-145500-unnorm',
                                                data_dir=self.data_dir)
        (Path(wt['path']) / 'touched.py').write_text('ok = True\n', encoding='utf-8', newline='\n')
        unresolved = self.data_dir / '.' / '..' / self.data_dir.name
        sampler = codex_live_progress.LiveWorktreeFiles(unresolved)
        run = {
            'run_id': '20261224-145500-unnorm', 'authorized': True, 'status': 'running',
            'mode': 'write', 'cwd': wt['path'], 'worktree': wt,
        }
        sampler.attach(run, ())
        self.assertEqual(run.get('live_touched_files'), ['touched.py'])

    def test_unmirrored_broker_needs_guidance_rechecks_without_condition_sleep(self):
        rid = '20261224-145501-remote'
        with self.manager._locked_groups() as groups:
            groups[rid] = {
                'thread_group_id': rid, 'head_run_id': rid, 'parent_session_id': 'remote-owner',
                'trusted_owner_session_id': 'remote-owner', 'origin': 'agent',
                'status': 'running', 'closed': False, 'turns': [rid],
            }
            self.manager._write_groups(groups)
        snapshots = iter([
            {'run_id': rid, 'thread_group_id': rid, 'status': 'running', 'backend': 'broker',
             'origin': 'agent', 'guidance_seq': 0, 'last_activity_at': time.time(), 'health': 'healthy'},
            {'run_id': rid, 'thread_group_id': rid, 'status': 'running', 'backend': 'broker',
             'origin': 'agent', 'guidance_seq': 1, 'last_activity_at': time.time(), 'health': 'loop_warning',
             'health_reason': 'repeated failure'},
        ])
        with (mock.patch.dict(os.environ, {'ANTIGRAVITY_CONVERSATION_ID': 'remote-owner'}),
              mock.patch.object(self.manager, '_get_summary', side_effect=lambda _: next(snapshots)),
              mock.patch.object(self.manager, '_wait_control_page', return_value={'wake_reason': 'needs_guidance'}),
              mock.patch.object(self.manager._any_done_cond, 'wait',
                                side_effect=AssertionError('slept after broker needs_guidance'))):
            result = self.manager.wait_runs([rid], timeout=5, model_visible=True)
        self.assertEqual(result.get('wake_reason'), 'needs_guidance')
        self.assertEqual(result.get('guidance_seq'), 1)
