import unittest
import zipfile
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from itertools import chain, repeat
from pathlib import Path
from unittest.mock import ANY, Mock, patch
from scripts import coverage_standby as s
from scripts.coverage_pr_entry import RELEASE_BASE


class IsolatedActionsTestCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop('GITHUB_ENV', None)
        os.environ.pop('COVERAGE_API_RETRY_AT', None)


class ParentAdmission(IsolatedActionsTestCase):
    def setUp(self):
        super().setUp()
        self.sha = '3b95c0878f88b3da58bf3e65c369b7ef4d13104e'
        self.src = 'Ariznawlll/matrixone'
        self.t = dict(parent=42, attempt=1, group=0, pr=32922, source=self.src, head=self.sha,
                      key=s.digest('test-nonce'), revision='b'*40)
        self.p = dict(id=42, run_attempt=1, repository={'full_name':s.REPO}, path=s.ENTRY,
                      event='pull_request_target', head_repository={'full_name':self.src},
                      head_sha=self.sha, status='in_progress', conclusion=None)
        self.grant = dict(child=51, ticket=self.t, pool='cs', nonce='test-nonce')
        self.worker = dict(id=51, repository={'full_name':s.REPO}, run_attempt=1,
                           path='.github/workflows/'+s.WORKER, event='workflow_dispatch',
                           head_branch=s.WORKER_REF, head_sha=self.t['revision'],
                           display_title=s.title(self.t, 'cs'), status='in_progress')
        self.selector_env = dict(GITHUB_RUN_ID='42', GITHUB_RUN_ATTEMPT='1', GROUP='0', PR='32922',
                                 HEAD=self.sha, SOURCE=self.src, CHILD='51', COVERAGE_INITIAL_LABEL=s.capacity.LABEL)
        self.worker_env = dict(TICKET=json.dumps(self.t), GROUP='0', HEAD=self.sha, SOURCE=self.src, POOL='cs',
                               GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_ID='51')
        self.proof = dict(schema=2, allowed='true', verified_membership_http_status=204, pr_number='32922',
                          author='dev', head_repository=self.src, head_sha=self.sha, base_ref='main')
        self.pr = dict(number=32922, user={'login': 'dev'}, state='open', draft=False,
                       head={'repo': {'full_name': self.src, 'archived': False}, 'sha': self.sha},
                       base={'repo': {'full_name': s.REPO}, 'ref': 'main'}, labels=[])

    def test_rerun_parent_identity_is_attempt_bound(self):
        rerun = dict(self.t,attempt=2)
        s.parent_identity(rerun,dict(self.p,run_attempt=2))
        with self.assertRaisesRegex(ValueError,'identity mismatch: run_attempt'):
            s.parent_identity(rerun,self.p)

    def test_only_active_parent_returns(self):
        with patch.object(s,'run',side_effect=[dict(self.p,status=v) for v in
                          ('queued','waiting','in_progress')]) as read, \
             patch.object(s,'selector_active',return_value=False), patch.object(s.time,'sleep') as sleep:
            self.assertEqual(s.parent_meta(self.t)['id'],42)
            self.assertEqual((read.call_count,sleep.call_count),(3,2))

    def test_queued_parent_revalidated_each_time(self):
        for field,bad in [('id',43),('run_attempt',2),('repository',{'full_name':'fork/other'}),
                          ('path','wrong-workflow'),('event','workflow_dispatch'),
                          ('head_repository',None),('head_sha','c'*40)]:
            with self.subTest(field=field), patch.object(s,'run',side_effect=[
                    dict(self.p,status='queued'),{**self.p,field:bad}]), \
                 patch.object(s,'selector_active',return_value=False), patch.object(s.time,'sleep') as sleep:
                with self.assertRaisesRegex(ValueError,'identity mismatch: '+field):
                    s.parent_meta(self.t)
                self.assertEqual(sleep.call_count,1)

    def test_terminal_unknown_and_incomplete_states_fail_closed(self):
        for p in (dict(self.p,status='completed'),dict(self.p,conclusion='cancelled'),
                  dict(self.p,status='unexpected'),{k:v for k,v in self.p.items() if k!='conclusion'}):
            with self.subTest(p=p), patch.object(s,'run',return_value=p), patch.object(s.time,'sleep') as sleep:
                with self.assertRaisesRegex(ValueError,'not active'):
                    s.parent_meta(self.t)
                sleep.assert_not_called()

    def test_queued_is_bounded_and_never_grants(self):
        with patch.object(s,'run',return_value=dict(self.p,status='queued')) as read, \
             patch.object(s,'selector_active',return_value=False), \
             patch.object(s.time,'sleep') as sleep, patch.object(s,'artifact') as artifact:
            with self.assertRaisesRegex(ValueError,'still not active'):
                s.parent_meta(self.t)
            self.assertEqual((read.call_count,sleep.call_count),(s.PARENT_POLLS,s.PARENT_POLLS-1))
            artifact.assert_not_called()

    def selector(self, group=0, **changes):
        return {
            'id': 123,
            'run_id': 42,
            'run_attempt': 1,
            'name': f'Matrixone UT Coverage execution / Route Coverage group {group} / GROUP{group}',
            'status': 'in_progress',
            'conclusion': None,
            'steps': [
                {'name': 'Release exactly one worker', 'status': 'pending', 'conclusion': None},
                {'name': 'Wait for selected group, including its UT result', 'status': 'pending', 'conclusion': None},
                {'name': 'Cancel the selected worker if the selector stops', 'status': 'pending', 'conclusion': None},
            ],
            **changes,
        }

    def test_queued_run_admits_only_its_active_selector(self):
        queued = dict(self.p, status='queued')
        with patch.object(s,'run',return_value=queued) as read, \
             patch.object(s,'one',return_value={'jobs':[self.selector()]}) as jobs, \
             patch.object(s.time,'sleep') as sleep:
            self.assertEqual(s.parent_meta(self.t),queued)
            self.assertEqual(read.call_count,2)
            jobs.assert_called_once_with('/actions/runs/42/attempts/1/jobs?per_page=100&page=1')
            sleep.assert_not_called()

    def test_running_selector_does_not_require_its_own_stale_job_metadata(self):
        # The job API can lag behind the step that is currently executing.
        stale = self.selector(steps=[
            {'name': 'Run actions/checkout', 'status': 'in_progress', 'conclusion': None},
        ])

        def select(ticket, *_):
            ticket.update(revision=self.t['revision'], key=self.t['key'])
            return 51, self.grant['nonce'], 'cs'

        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {**self.selector_env, 'RUNNER_TEMP': tmp,
                                     'GITHUB_OUTPUT': str(Path(tmp, 'outputs'))}), \
             patch.object(s, 'run', return_value=dict(self.p, status='queued')), \
             patch.object(s, 'one', return_value={'jobs': [stale]}), \
             patch.object(s, 'select_worker', side_effect=select) as select_worker, \
             patch.object(s, 'PARENT_POLLS', 2), patch.object(s.time, 'sleep') as sleep:
            s.choose()
            self.assertEqual(json.loads(Path(tmp, 'grant.json').read_text())['child'], 51)
            select_worker.assert_called_once()
            sleep.assert_not_called()

    def test_self_liveness_is_bound_to_the_selector_run_attempt_and_group(self):
        queued = dict(self.p, status='queued')
        for changed in ({'GITHUB_RUN_ID': '51'}, {'GITHUB_RUN_ATTEMPT': '2'}, {'GROUP': '1'}):
            with self.subTest(changed=changed), patch.dict(os.environ, {**self.selector_env, **changed}), \
                 patch.object(s, 'run', return_value=queued), patch.object(s, 'one', return_value={'jobs': []}), \
                 patch.object(s, 'PARENT_POLLS', 1):
                with self.assertRaisesRegex(ValueError, 'still not active'):
                    s.parent_meta(self.t)
        with patch.dict(os.environ, self.selector_env), patch.object(s, 'run', return_value=queued), \
             patch.object(s, 'one', return_value={'jobs': []}), patch.object(s, 'PARENT_POLLS', 1):
            with self.assertRaisesRegex(ValueError, 'still not active'):
                s.parent_meta(self.t, require_selector=True)

    def test_worker_waits_for_indexed_wait_step_before_final_admission(self):
        reserve = self.selector(steps=[{'name': s.RESERVE_STEP,
                                        'status': 'in_progress', 'conclusion': None}])
        grant = self.selector(steps=[{'name': s.RESERVE_STEP,
                                      'status': 'completed', 'conclusion': 'success'},
                                     {'name': s.GRANT_STEP, 'status': 'in_progress', 'conclusion': None}])
        for wait_indexed in (True, False):
            expected = [reserve, reserve, grant, self.selector() if wait_indexed else grant]
            observations, observed = iter(expected), []
            now = [0]

            def one(path):
                if path.startswith('/pulls/'):
                    return self.pr
                job = next(observations)
                observed.append(job)
                return {'jobs': [job]}

            with self.subTest(wait_indexed=wait_indexed), patch.dict(os.environ, self.worker_env), \
                 patch.object(s, 'run', return_value=dict(self.p, status='queued')), \
                 patch.object(s, 'one', side_effect=one), patch.object(s, 'child_meta'), \
                 patch.object(s, 'artifact', side_effect=[self.grant, self.proof]), \
                 patch.object(s, 'WORKER_ADMISSION_SECONDS', 10), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
                 patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)) as sleep:
                if wait_indexed:
                    s.admit()
                else:
                    with self.assertRaisesRegex(ValueError, 'still not active'):
                        s.admit()
                self.assertEqual(observed, expected)
                sleep.assert_called_once_with(s.PARENT_POLL_SECONDS)

    def test_worker_admission_recovers_when_selector_metadata_lags_over_a_minute(self):
        stale = self.selector(steps=[dict(name='Run actions/checkout', status='completed', conclusion='success')])
        stopped = self.selector(steps=[dict(name=s.RESERVE_STEP, status='completed', conclusion='failure')])
        cleanup = self.selector(steps=[dict(name=s.REVOKE_STEP, status='in_progress', conclusion=None)])
        pr_changes = ('pr_changed', 'pr_changed_unconfirmed', 'pr_throttled_pending',
                      'pr_throttled_changed', 'parent_throttled_changed')
        for outcome, budget in (('recover', 120), ('pr_changed', 120), ('pr_changed_unconfirmed', 120),
                                ('pr_throttled_pending', 120), ('pr_throttled_changed', 120),
                                ('parent_throttled_changed', 120),
                                ('stopped', 120), ('cleanup', 120),
                                ('unconfirmed', s.WORKER_ADMISSION_SECONDS)):
            now, reads, pr_reads = [0], [], [0]

            def parent(_run):
                if outcome == 'parent_throttled_changed' and pr_reads[0] >= 2 and now[0] == 0:
                    raise urllib.error.HTTPError('/parent', 429, 'throttled', {'Retry-After': '40'}, None)
                return dict(self.p, status='queued')

            def one(path):
                if path.startswith('/pulls/'):
                    if (now[0] == 0 and (outcome == 'pr_throttled_changed'
                                         or (outcome == 'pr_throttled_pending' and pr_reads[0] >= 1))):
                        raise urllib.error.HTTPError(path, 429, 'throttled', {'Retry-After': '40'}, None)
                    pr_reads[0] += 1
                    return dict(self.pr, state='closed') if outcome in pr_changes and now[0] >= 40 else self.pr
                reads.append(now[0])
                job = (self.selector() if outcome in ('pr_throttled_changed', 'parent_throttled_changed')
                       or (outcome in ('recover', 'pr_changed') and now[0] >= 80) else
                       stopped if outcome == 'stopped' and now[0] >= 20 else
                       cleanup if outcome == 'cleanup' and now[0] >= 20 else stale)
                return {'jobs': [job]}

            with self.subTest(outcome=outcome), patch.dict(os.environ, self.worker_env), \
                 patch.object(s, 'run', side_effect=parent), \
                 patch.object(s, 'one', side_effect=one), patch.object(s, 'child_meta'), \
                 patch.object(s, 'artifact', side_effect=[self.grant, self.proof]), \
                 patch.object(s, 'WORKER_ADMISSION_SECONDS', budget), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
                 patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)), \
                 patch.object(s.secrets, 'randbelow', return_value=0):
                if outcome == 'recover':
                    s.admit()
                    self.assertGreaterEqual(now[0], 80)
                else:
                    error = ('selector is stopping' if outcome in ('stopped', 'cleanup') else
                             'PR no longer matches authorization' if outcome in pr_changes
                             else 'still not active')
                    with self.assertRaisesRegex(ValueError, error):
                        s.admit()
                    if outcome in ('stopped', 'cleanup'):
                        self.assertLess(now[0], 40)
                    elif outcome in ('pr_changed_unconfirmed', 'pr_throttled_pending'):
                        self.assertLess(now[0], 80)
                    elif outcome == 'unconfirmed':
                        self.assertGreaterEqual(now[0], budget - 30)
                self.assertLess(now[0], budget)
                self.assertLessEqual(len(reads), 8 + budget // s.GRANT_SELECTOR_POLL_SECONDS)
                self.assertLessEqual(pr_reads[0], len(reads) + 1)

    def test_worker_waits_on_partial_selector_metadata_but_rejects_definite_stop(self):
        reserve = dict(name=s.RESERVE_STEP, status='in_progress', conclusion=None)
        for steps, active in (([reserve, dict(name=s.GRANT_STEP, status='pending', conclusion=None)], True),
                              ([reserve, dict(name=s.WAIT_STEP, status='pending', conclusion=None)], True),
                              ([dict(name=s.WAIT_STEP, status='in_progress', conclusion=None)], True),
                              ([reserve, dict(name=s.GRANT_STEP, status='completed', conclusion='skipped')], False),
                              ([reserve, dict(name=s.WAIT_STEP, status='completed', conclusion='skipped')], False)):
            selector = self.selector(steps=steps)
            with self.subTest(steps=steps), patch.object(s, 'run', return_value=dict(self.p, status='queued')) as parent, \
                 patch.object(s, 'one', return_value={'jobs': [selector]}), \
                 patch.object(s, 'PARENT_POLLS', 1), s.admission_window(ticket=self.t):
                if active:
                    self.assertEqual(s.parent_meta(self.t)['id'], self.t['parent'])
                else:
                    with self.assertRaisesRegex(ValueError, 'selector is stopping'):
                        s.parent_meta(self.t)
                parent.assert_called_once_with(self.t['parent'])
                if active:
                    self.assertFalse(s.selector_active(self.t, reject_stopped=True))
                else:
                    with self.assertRaisesRegex(ValueError, 'selector is stopping'):
                        s.selector_active(self.t, reject_stopped=True)

    def test_worker_rejects_definitively_stopped_partial_selector(self):
        for name, status, conclusion in ((s.RESERVE_STEP, 'completed', 'failure'),
                                         (s.GRANT_STEP, 'completed', 'skipped'),
                                         (s.WAIT_STEP, 'completed', 'skipped'),
                                         (s.REVOKE_STEP, 'in_progress', None)):
            failed = self.selector(steps=[{'name': name, 'status': status, 'conclusion': conclusion}])
            with self.subTest(step=name), patch.dict(os.environ, self.worker_env), \
                 patch.object(s, 'run', return_value=dict(self.p, status='queued')), \
                 patch.object(s, 'one', return_value={'jobs': [failed]}), patch.object(s, 'artifact') as artifact:
                with self.assertRaisesRegex(ValueError, 'selector is stopping.*no PR code executed'):
                    s.admit()
                artifact.assert_not_called()

    def test_completed_cleanup_without_conclusion_is_not_definite_failure(self):
        unknown = self.selector(steps=[dict(name=s.REVOKE_STEP, status='completed', conclusion=None)])
        with patch.object(s, 'one', return_value={'jobs': [unknown]}):
            self.assertEqual(s.check_grant_selector(self.t), (s.GRANT_SELECTOR_POLL_SECONDS, False))
            self.assertFalse(s.selector_active(self.t, reject_stopped=True))

    def test_invalid_receipt_fails_before_waiting_for_selector(self):
        for proof in (dict(self.proof, allowed='false'), dict(self.proof, head_sha='c' * 40),
                      dict(self.proof, verified_membership_http_status=403), dict(self.proof, base_ref='other')):
            with self.subTest(proof=proof), patch.dict(os.environ, self.worker_env), \
                 patch.object(s, 'wait_for_grant'), patch.object(s, 'artifact', return_value=proof), \
                 patch.object(s, 'one', return_value=self.pr) as read, patch.object(s.time, 'sleep') as sleep:
                with self.assertRaisesRegex(ValueError, 'PR no longer matches authorization'):
                    s.admit()
                read.assert_called_once_with('/pulls/32922')
                sleep.assert_not_called()

    def test_final_selector_transport_errors_remain_bounded(self):
        for code, latency in ((403, 0), (503, 0), (503, 12)):
            now, reads = [0], []

            def selector(_path):
                reads.append(now[0])
                now[0] += latency
                raise urllib.error.HTTPError('/jobs', code, 'unavailable', None, None)

            with self.subTest(code=code, latency=latency), patch.object(s, 'run', return_value=self.p), \
                 patch.object(s, 'one', side_effect=selector), patch.object(s, 'WORKER_READ_RECOVERY_SECONDS', 30), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
                 patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)), \
                 patch.object(s.secrets, 'randbelow', return_value=0), s.admission_window(deadline=300, ticket=self.t):
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    s.parent_meta(self.t, require_selector=True)
            raised.exception.close()
            if code == 403:
                self.assertEqual((now[0], len(reads)), (0, 1))
            else:
                self.assertLess(reads[-1], latency + 30)
                self.assertLessEqual(now[0], 30 + 2 * latency)
                self.assertLessEqual(len(reads), 6)

    def test_partial_selector_metadata_still_requires_exact_live_group_and_attempt(self):
        reserve = {'name': s.RESERVE_STEP, 'status': 'in_progress', 'conclusion': None}
        cases = (
            ([self.selector(group=1, steps=[reserve])], 'still not active'),
            ([self.selector(run_attempt=2, steps=[reserve])], 'selector identity mismatch'),
            ([self.selector(steps=[reserve]), self.selector(id=124, steps=[reserve])], 'ambiguous parent selector'),
            ([self.selector(steps=[dict(reserve, status='pending')])], 'still not active'),
            ([self.selector(status='completed', conclusion='cancelled', steps=[reserve])], 'still not active'),
        )
        for jobs, error in cases:
            with self.subTest(jobs=jobs), patch.object(s, 'run', return_value=dict(self.p, status='queued')), \
                 patch.object(s, 'one', return_value={'jobs': jobs}), patch.object(s, 'PARENT_POLLS', 1):
                with self.assertRaisesRegex(ValueError, error):
                    s.parent_meta(self.t)

    def test_sibling_placement_uses_indexed_control_steps(self):
        for status, conclusion, grant, expected in (
            ('in_progress', None, False, True),
            ('completed', 'success', False, False),
            ('completed', 'failure', False, False),
            ('completed', 'success', True, False),
            ('completed', None, False, None),
            ('pending', None, False, None),
        ):
            steps = [dict(name=s.RESERVE_STEP, status=status, conclusion=conclusion)]
            if grant:
                steps.append(dict(name=s.GRANT_STEP, status='pending', conclusion=None))
            with self.subTest(status=status, conclusion=conclusion, grant=grant), \
                 patch.object(s, 'one', return_value={'jobs': [self.selector(group=1, steps=steps)]}):
                self.assertIs(s.sibling_needs_runner(self.t, time.monotonic() + 10), expected)
        for status, expected in (('in_progress', False), ('pending', None)):
            steps = [dict(name=s.WAIT_STEP, status=status, conclusion=None)]
            with self.subTest(wait_status=status), \
                 patch.object(s, 'one', return_value={'jobs': [self.selector(group=1, steps=steps)]}):
                self.assertIs(s.sibling_needs_runner(self.t, time.monotonic() + 10), expected)
        steps = [dict(name=s.REVOKE_STEP, status='in_progress', conclusion=None)]
        with patch.object(s, 'one', return_value={'jobs': [self.selector(group=1, steps=steps)]}):
            self.assertIs(s.sibling_needs_runner(self.t, time.monotonic() + 10), False)

    def test_selector_lookup_checks_group_attempt_and_pages(self):
        others = [self.selector(group=1,id=i) for i in range(100)]
        with patch.object(s,'one',side_effect=[{'jobs':others}, {'jobs':[self.selector()]}]) as jobs:
            self.assertTrue(s.selector_active(self.t))
            self.assertEqual(jobs.call_count,2)
        stopped_waits = [
            self.selector(steps=[
                {'name': 'Release exactly one worker', 'conclusion': 'success'},
                {'name': 'Wait for selected group, including its UT result', 'conclusion': conclusion},
            ])
            for conclusion in ('failure', 'cancelled', 'timed_out', 'skipped')
        ]
        for job in (self.selector(group=1), self.selector(status='completed', conclusion='cancelled'),
                    self.selector(status='queued'), self.selector(steps=[]),
                    *stopped_waits,
                    self.selector(steps=[{'name': 'Release exactly one worker', 'conclusion': 'success'}]),
                    self.selector(steps=[{'name': 'Release exactly one worker', 'conclusion': 'success'},
                                         {'name': 'Wait for selected group, including its UT result', 'conclusion': None},
                                         {'name': 'Wait for selected group, including its UT result', 'conclusion': 'skipped'}]),
                    self.selector(steps=[{'name': 'Release exactly one worker', 'conclusion': 'skipped'}]),
                    self.selector(steps=[{'name': 'Release exactly one worker'}])):
            with self.subTest(job=job), patch.object(s,'one',return_value={'jobs':[job]}):
                self.assertFalse(s.selector_active(self.t))
        for field, value in (('run_id',43),('run_attempt',2)):
            with self.subTest(field=field), patch.object(s,'one',return_value={'jobs':[self.selector(**{field:value})]}):
                with self.assertRaisesRegex(ValueError,'selector identity mismatch'):
                    s.selector_active(self.t)
        with patch.object(s,'one',return_value={'jobs':[self.selector(),self.selector(id=124)]}):
            with self.assertRaisesRegex(ValueError,'ambiguous parent selector'):
                s.selector_active(self.t)

    def test_startup_ignores_watch_and_sibling_without_relaxing_worker_admission(self):
        watch = self.selector(name='Route Coverage group 0 / Check startup / GROUP0')
        others = [watch, self.selector(group=1)]
        for state in ('in_progress', 'completed'):
            started = self.selector(status=state, steps=[])
            responses = [{'jobs': others}, {'jobs': others + [self.selector(status='queued', steps=[])]},
                         {'jobs': others + [started]}]
            with self.subTest(state=state), patch.dict(os.environ, self.selector_env), \
                 patch.object(s, 'one', side_effect=responses) as read, patch.object(s.time, 'sleep'):
                s.startup()
                self.assertEqual(read.call_count, 3)
            with patch.object(s, 'one', return_value=responses[-1]):
                self.assertFalse(s.selector_active(self.t))
        with patch.object(s, 'one', return_value={'jobs': others + [self.selector()]}):
            self.assertTrue(s.selector_active(self.t))

    def test_startup_respects_github_cooldown_and_bounds_a_missing_runner(self):
        now = 0
        queued = self.selector(status='queued', steps=[], runner_id=0, runner_name='')
        reads = []

        def sleep(delay):
            nonlocal now
            now += delay

        def read(path):
            if path == '/actions/jobs/123':
                self.assertEqual(now, s.SELECTOR_STARTUP_SECONDS)
                return queued
            self.assertEqual(path, '/actions/runs/42/attempts/1/jobs?per_page=100&page=1')
            reads.append(now)
            if len(reads) <= 2:
                headers = {'Retry-After': '45'} if len(reads) == 1 else {}
                raise urllib.error.HTTPError('test', 429, 'slow down', headers, None)
            return {'jobs': [queued]}

        with patch.dict(os.environ, self.selector_env), patch.object(s, 'one', side_effect=read), \
             patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', sleep), \
             patch.object(s, 'output') as output:
            s.startup()
            output.assert_called_once_with(queued='true')
            self.assertEqual(reads[:3], [0, 45, 45 + s.RATE_LIMIT_FALLBACK_SECONDS])
            self.assertEqual(now, s.SELECTOR_STARTUP_SECONDS)

    def test_startup_never_cancels_on_a_stale_list_or_missing_evidence(self):
        queued = self.selector(status='queued', steps=[], runner_id=0, runner_name='')
        for current in (self.selector(), self.selector(status='completed'), dict(queued, runner_id=7),
                        self.selector(status='queued', steps=[]), dict(queued, runner_name='started'),
                        dict(queued, steps=[{'name': 'Checkout'}]),
                        dict(queued, run_attempt=2), dict(queued, id=77), None):
            replies = [{'jobs': [queued]}, current] if current else [{'jobs': []}]
            with self.subTest(current=current), patch.dict(os.environ, self.selector_env), \
                 patch.object(s, 'SELECTOR_STARTUP_SECONDS', 0), patch.object(s, 'one', side_effect=replies), \
                 patch.object(s, 'output') as output:
                s.startup()
                output.assert_not_called()

        throttle = urllib.error.HTTPError('test', 429, 'busy', {'Retry-After': '300'}, None)
        with patch.dict(os.environ, self.selector_env), patch.object(s, 'one', side_effect=throttle), \
             patch.object(s.time, 'sleep') as sleep, patch.object(s, 'output') as output:
            s.startup()
            sleep.assert_not_called()
            output.assert_not_called()

    def test_parent_is_rechecked_after_active_selector(self):
        for changed in (dict(self.p,status='completed',conclusion='cancelled'),
                        dict(self.p,run_attempt=2),dict(self.p,head_sha='c'*40)):
            with self.subTest(changed=changed), \
                 patch.object(s,'run',side_effect=[dict(self.p,status='queued'),changed]), \
                 patch.object(s,'one',return_value={'jobs':[self.selector()]}):
                with self.assertRaises(ValueError):
                    s.parent_meta(self.t)

    def test_running_parent_waits_for_selector_metadata_before_checkout(self):
        responses = [{'jobs':[]}, {'jobs':[self.selector()]}]
        with patch.object(s, 'run', return_value=self.p) as read, \
             patch.object(s, 'one', side_effect=responses), patch.object(s.time, 'sleep') as sleep:
            self.assertEqual(s.parent_meta(self.t, require_selector=True), self.p)
            self.assertEqual(read.call_count, 3)
            sleep.assert_called_once_with(s.PARENT_POLL_SECONDS)

    def test_final_authorization_never_accepts_a_skipped_grant_step(self):
        selector = self.selector(steps=[
            {'name': s.GRANT_STEP, 'status': 'completed', 'conclusion': 'skipped'},
            {'name': s.WAIT_STEP, 'status': 'pending', 'conclusion': None},
            {'name': s.REVOKE_STEP, 'status': 'pending', 'conclusion': None},
        ])
        with patch.object(s, 'PARENT_POLLS', 2), patch.object(s, 'run', return_value=self.p), \
             patch.object(s, 'one', return_value={'jobs': [selector]}), patch.object(s.time, 'sleep') as sleep, \
             s.admission_window(ticket=self.t):
            with self.assertRaisesRegex(ValueError, 'selector is stopping'):
                s.parent_meta(self.t, require_selector=True)
        sleep.assert_not_called()

    def test_parent_metadata_errors_retry_only_when_transient(self):
        def http(code, headers=None):
            return urllib.error.HTTPError('https://api.github.com', code, 'injected', headers, None)
        cases = ((http(503), 5), (OSError('connection reset'), 5), (http(403), None),
                 (http(429, {'Retry-After':'7'}), 7), (http(429), 60),
                 (http(429, {'Retry-After':'Thu, 01 Jan 1970 00:16:47 GMT'}), 7),
                 (http(403, {'X-RateLimit-Remaining':'0', 'X-RateLimit-Reset':'1007'}), 7),
                 (http(429, {'Retry-After':'5', 'X-RateLimit-Remaining':'0', 'X-RateLimit-Reset':'1040'}), 40),
                 (http(503, {'Retry-After':'40', 'X-RateLimit-Remaining':'0', 'X-RateLimit-Reset':'1005'}), 40),
                 (http(403, {'X-RateLimit-Remaining':'0', 'X-RateLimit-Reset':'invalid'}), None),
                 (http(503, {'Retry-After':'7'}), 7), (http(429, {'Retry-After':'300'}), None),
                 (http(429, {'Retry-After':'invalid'}), None))
        for error, delay in cases:
            with self.subTest(error=error, delay=delay), patch.object(s, 'run', return_value=self.p), \
                 patch.object(s, 'one', side_effect=[error, {'jobs':[self.selector()]}]) as jobs, \
                 patch.object(s.time, 'time', return_value=1000), patch.object(s.time, 'sleep') as sleep:
                if delay is not None:
                    self.assertEqual(s.parent_meta(self.t, require_selector=True), self.p)
                    self.assertEqual(jobs.call_count, 2)
                    sleep.assert_called_once_with(delay)
                else:
                    with self.assertRaises(urllib.error.HTTPError):
                        s.parent_meta(self.t, require_selector=True)
                    jobs.assert_called_once()
                    sleep.assert_not_called()

    def test_exhausted_quota_does_not_retry_invalid_or_unauthorized_requests(self):
        for code in (400, 401):
            now = 0

            def sleep(seconds):
                nonlocal now
                now += seconds

            def read():
                raise urllib.error.HTTPError('/actions', code, 'permanent',
                    {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': '1040'}, None)

            with self.subTest(code=code), patch.object(s.time, 'time', side_effect=lambda: 1000 + now), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep), \
                 s.admission_window(deadline=100):
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    s.required_admission_read(read)
                self.assertEqual(raised.exception.code, code)
                raised.exception.close()
            self.assertEqual(now, 0)

    def test_persistent_parent_metadata_error_stops_at_poll_bound(self):
        error = urllib.error.HTTPError('https://api.github.com', 503, 'unavailable', None, None)
        with patch.object(s, 'run', return_value=self.p), patch.object(s, 'one', side_effect=error) as jobs, \
             patch.object(s, 'PARENT_POLLS', 2), patch.object(s.time, 'sleep') as sleep:
            with self.assertRaises(urllib.error.HTTPError):
                s.parent_meta(self.t, require_selector=True)
            self.assertEqual(jobs.call_count, 2)
            sleep.assert_called_once_with(s.PARENT_POLL_SECONDS)

    def test_retry_rechecks_parent_identity_before_admission(self):
        error = urllib.error.HTTPError('https://api.github.com', 503, 'unavailable', None, None)
        with patch.object(s, 'run', side_effect=[self.p, dict(self.p, run_attempt=2)]), \
             patch.object(s, 'one', side_effect=error) as jobs, patch.object(s.time, 'sleep') as sleep:
            with self.assertRaisesRegex(ValueError, 'identity mismatch: run_attempt'):
                s.parent_meta(self.t, require_selector=True)
            jobs.assert_called_once()
            sleep.assert_called_once_with(s.PARENT_POLL_SECONDS)

    def test_retry_restarts_parent_and_selector_validation(self):
        for reads in ([OSError('timeout'), self.p, self.p], [self.p, OSError('timeout'), self.p, self.p]):
            with self.subTest(reads=reads), patch.object(s, 'run', side_effect=reads) as parent, \
                 patch.object(s, 'one', return_value={'jobs':[self.selector()]}) as jobs, \
                 patch.object(s.time, 'sleep') as sleep:
                self.assertEqual(s.parent_meta(self.t, require_selector=True), self.p)
                self.assertEqual(parent.call_count, len(reads))
                self.assertEqual(jobs.call_count, len(reads) - 2)
                sleep.assert_called_once_with(s.PARENT_POLL_SECONDS)

    def test_parent_metadata_retry_respects_elapsed_deadline(self):
        with patch.object(s, 'run', side_effect=OSError('timeout')) as read, \
             patch.object(s.time, 'monotonic', side_effect=[0, 66]), patch.object(s.time, 'sleep') as sleep:
            with self.assertRaisesRegex(OSError, 'timeout'):
                s.parent_meta(self.t)
            read.assert_called_once()
            sleep.assert_not_called()

    def test_choose_rechecks_the_same_parent_after_grant_read_throttle(self):
        def select(ticket, *_):
            ticket.update(revision=self.t['revision'], key=self.t['key'])
            return 51, self.grant['nonce'], 'cs'

        for scenario, cooldown, selection_limit, failure in (
            ('active', 120, s.SELECTOR_RESERVATION_SECONDS, None),
            ('rerun', 120, s.SELECTOR_RESERVATION_SECONDS, (ValueError, 'identity mismatch: run_attempt')),
            ('selection deadline', 120, 100, (s.AdmissionDeadlineExceeded, 'cooldown exceeds')),
            ('long cooldown', 301, s.SELECTOR_RESERVATION_SECONDS, None),
        ):
            now = 0
            reads = []
            error = urllib.error.HTTPError('/actions/runs/42', 429, 'throttled',
                                           {'Retry-After': str(cooldown)}, None)
            after = dict(self.p, run_attempt=2) if scenario == 'rerun' else self.p
            responses = iter([self.p, error, after])

            def read(run_id):
                reads.append((run_id, now))
                response = next(responses)
                if isinstance(response, Exception):
                    raise response
                return response

            def sleep(seconds):
                nonlocal now
                now += seconds

            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp, \
                 patch.dict(os.environ, {**self.selector_env, 'RUNNER_TEMP': tmp,
                                         'GITHUB_OUTPUT': str(Path(tmp, 'outputs'))}), \
                 patch.object(s, 'SELECTOR_RESERVATION_SECONDS', selection_limit), \
                 patch.object(s, 'select_worker', side_effect=select) as reserve, patch.object(s, 'run', side_effect=read), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                grant = Path(tmp, 'grant.json')
                if failure is None:
                    s.choose()
                    self.assertEqual(json.loads(grant.read_text()),
                                     dict(self.grant, ticket=dict(self.t, title_version=2)))
                else:
                    with self.assertRaisesRegex(*failure):
                        s.choose()
                    self.assertFalse(grant.exists())
                    self.assertFalse(Path(tmp, 'outputs').exists())
                reserve.assert_called_once()
                expected_times = [0, 0] if scenario == 'selection deadline' else [0, 0, cooldown]
                self.assertEqual(reads, [(42, t) for t in expected_times])
                self.assertEqual(now, expected_times[-1])

    def test_running_selector_never_dispatches_for_stopped_or_wrong_parent(self):
        env = dict(GITHUB_RUN_ATTEMPT='1',GITHUB_RUN_ID='42',GROUP='0',HEAD=self.sha,
                   SOURCE=self.src,PR='32922')
        for parent, error in ((dict(self.p, status='completed', conclusion='cancelled'), 'not active'),
                              (dict(self.p, status='queued', run_attempt=2), 'identity mismatch: run_attempt')):
            with self.subTest(parent=parent), tempfile.TemporaryDirectory() as tmp, \
                 patch.dict(os.environ,{**env,'RUNNER_TEMP':tmp,'COVERAGE_INITIAL_LABEL':s.capacity.LABEL}), \
                 patch.object(s,'run',return_value=parent), patch.object(s,'dispatch') as dispatch:
                with self.assertRaisesRegex(ValueError, error):
                    s.choose()
                dispatch.assert_not_called()

    def test_real_grant_path_and_terminal_change_before_checkout(self):
        grant=dict(child=51,ticket=self.t,pool='cs',nonce='test-nonce')
        proof=dict(allowed='true',verified_membership_http_status=204,pr_number='32922',
                   author='dev',head_repository=self.src,head_sha=self.sha)
        pr=dict(number=32922,user={'login':'dev'},head={'repo':{'full_name':self.src,'archived':False},
                'sha':self.sha},state='open',draft=False,base={'repo':{'full_name':s.REPO},'ref':'main'},
                labels=[{'name':'kind/test-ci'}])
        env=dict(TICKET=json.dumps(self.t),GROUP='0',HEAD=self.sha,SOURCE=self.src,POOL='cs',
                 GITHUB_RUN_ATTEMPT='1',GITHUB_RUN_ID='51')
        for cancel in (False,True):
            reads=[dict(self.p,status='queued'),self.p,self.p,
                   dict(self.p,status='completed',conclusion='cancelled') if cancel else self.p,self.p]
            with self.subTest(cancel=cancel), patch.dict(os.environ,env), patch.object(s,'run',side_effect=reads), \
                 patch.object(s,'selector_active',side_effect=[False, True]), patch.object(s,'child_meta'), \
                 patch.object(s.time,'sleep'), patch.object(s,'one',return_value=pr), \
                 patch.object(s,'artifact',side_effect=[grant,proof]):
                if cancel:
                    with self.assertRaisesRegex(ValueError,'parent 42 not active'):
                        s.admit()
                else:
                    s.admit()

    def test_queued_worker_checks_selector_before_checkout(self):
        grant = dict(child=51,ticket=self.t,pool='cs',nonce='test-nonce')
        proof = dict(allowed='true',verified_membership_http_status=204,pr_number='32922',
                     author='dev',head_repository=self.src,head_sha=self.sha)
        pr = dict(number=32922,user={'login':'dev'},head={'repo':{'full_name':self.src,'archived':False},
                  'sha':self.sha},state='open',draft=False,base={'repo':{'full_name':s.REPO},'ref':'main'},
                  labels=[{'name':'kind/test-ci'}])
        env = dict(TICKET=json.dumps(self.t),GROUP='0',HEAD=self.sha,SOURCE=self.src,POOL='cs',
                   GITHUB_RUN_ATTEMPT='1',GITHUB_RUN_ID='51')
        for parent_status in ('queued', 'in_progress'):
            for scenario in ('running', 'pending', 'failed', 'skipped', 'cleanup', 'cleanup_done', 'transient'):
                calls = 0

                def metadata(path):
                    nonlocal calls
                    if path.startswith('/pulls/'):
                        return pr
                    calls += 1
                    prior_checks = 2 if parent_status == 'queued' else 0
                    if scenario == 'transient' and calls == prior_checks + 1:
                        raise urllib.error.HTTPError('https://api.github.com', 503, 'unavailable', None, None)
                    if calls > prior_checks:
                        wait_status = ('completed' if scenario in ('failed', 'skipped') else
                                       'pending' if scenario in ('pending', 'cleanup', 'cleanup_done') else 'in_progress')
                        wait_conclusion = {'failed': 'failure', 'skipped': 'skipped'}.get(scenario)
                        steps = [
                            {'name': 'Release exactly one worker', 'conclusion': 'success'},
                            {'name': 'Wait for selected group, including its UT result',
                             'status': wait_status, 'conclusion': wait_conclusion},
                            {'name': 'Cancel the selected worker if the selector stops',
                             'status': ('completed' if scenario == 'cleanup_done' else
                                        'in_progress' if scenario in ('skipped', 'cleanup') else 'pending'),
                             'conclusion': 'success' if scenario == 'cleanup_done' else None},
                        ]
                        job = self.selector(steps=steps)
                    else:
                        job = self.selector()
                    return {'jobs':[job]}

                with self.subTest(parent_status=parent_status, scenario=scenario), patch.dict(os.environ,env), \
                     patch.object(s,'run',return_value=dict(self.p,status=parent_status)), \
                     patch.object(s,'child_meta'), patch.object(s.time,'sleep') as sleep, patch.object(s,'PARENT_POLLS',2), \
                     patch.object(s,'one',side_effect=metadata), patch.object(s,'artifact',side_effect=[grant,proof]):
                    if scenario in ('failed', 'skipped', 'cleanup', 'cleanup_done'):
                        with self.assertRaisesRegex(ValueError,'selector is stopping'):
                            s.admit()
                        sleep.assert_not_called()
                    else:
                        s.admit()

    def test_admission_waits_for_own_identity_before_looking_up_grant(self):
        proof = dict(schema=2, allowed='true', verified_membership_http_status=204, pr_number='32922',
                     author='dev', head_repository=self.src, head_sha=self.sha, base_ref='main')
        pr = dict(number=32922, user={'login': 'dev'},
                  head={'repo': {'full_name': self.src, 'archived': False}, 'sha': self.sha},
                  state='open', draft=False, base={'repo': {'full_name': s.REPO}, 'ref': 'main'}, labels=[])
        env = dict(TICKET=json.dumps(self.t), GROUP='0', HEAD=self.sha, SOURCE=self.src, POOL='cs',
                   GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_ID='51')
        for code, resolves in ((404, True), (404, False), (503, True), (503, False)):
            now = 0
            interval = s.WORKER_METADATA_POLL_SECONDS
            def unavailable():
                return urllib.error.HTTPError('/actions/runs/51', code, 'temporarily unavailable', None, None)

            reads = [unavailable(), self.worker if resolves else unavailable()]

            def sleep(seconds):
                nonlocal now
                now += seconds

            def parent_check(*_args, **kwargs):
                if verify_pr := kwargs.get('verify_pr'):
                    verify_pr()

            with self.subTest(code=code, resolves=resolves), patch.dict(os.environ, env), \
                 patch.object(s, 'parent_meta', side_effect=parent_check) as parent, \
                 patch.object(s, 'run', side_effect=reads) as get, \
                 patch.object(s, 'artifact') as artifact, patch.object(s, 'one', return_value=pr), \
                 patch.object(s, 'selector_job', return_value=None), patch.object(s, 'WORKER_ADMISSION_SECONDS', 2 * interval), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                if resolves:
                    def read(t_parent, name, _filename):
                        self.assertEqual(t_parent, self.t['parent'])
                        self.assertEqual(get.call_count, len(reads))
                        return self.grant if name == 'coverage-admit-51' else proof

                    artifact.side_effect = read
                    s.admit()
                    self.assertEqual(artifact.call_count, 2)
                    self.assertTrue(parent.call_args.kwargs['require_selector'])
                    self.assertTrue(callable(parent.call_args.kwargs['verify_pr']))
                else:
                    failure = (ValueError, 'no PR code executed') if code == 404 else (TimeoutError, 'retry budget')
                    with self.assertRaisesRegex(*failure):
                        s.admit()
                    artifact.assert_not_called()
                self.assertEqual([call.args[0] for call in get.call_args_list], [51] * len(reads))
                self.assertEqual(now, 2 * interval if code == 404 and not resolves else interval)

    def test_worker_started_first_can_obtain_the_later_selector_grant(self):
        env = dict(TICKET=json.dumps(self.t), GROUP='0', HEAD=self.sha, SOURCE=self.src, POOL='cs',
                   GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_ID='51')
        proof = dict(schema=2, allowed='true', verified_membership_http_status=204, pr_number='32922',
                     author='dev', head_repository=self.src, head_sha=self.sha, base_ref='main')
        pr = dict(number=32922, user={'login': 'dev'}, state='open', draft=False,
                  head={'repo': {'full_name': self.src, 'archived': False}, 'sha': self.sha},
                  base={'repo': {'full_name': s.REPO}, 'ref': 'main'}, labels=[])
        for fails in (False, True):
            now = 0
            worker_reads, selector_reads, artifact_reads = [], [], []

            def sleep(seconds):
                nonlocal now
                now += seconds

            def run(run_id):
                if run_id == 42:
                    return self.p  # The parent stays active even if this group's selector failed.
                self.assertEqual(run_id, 51)
                worker_reads.append(now)
                if now < 75:  # after the old worker bound of 55s, before selector's 115s
                    raise urllib.error.HTTPError('/actions/runs/51', 404, 'unindexed', None, None)
                return self.worker

            def one(path):
                if path == '/pulls/32922':
                    return pr
                self.assertEqual(path, '/actions/runs/42/attempts/1/jobs?per_page=100&page=1')
                selector_reads.append(now)
                selector = self.selector()
                if fails and now >= 40:
                    selector.update(status='completed', conclusion='failure', steps=[
                        {'name': s.GRANT_STEP, 'conclusion': 'skipped'},
                    ])
                return {'jobs': [self.selector(group=1), selector]}

            def artifact(parent, name, filename):
                self.assertEqual(parent, 42)
                self.assertGreaterEqual(now, 75, 'read a grant before verifying the worker identity')
                artifact_reads.append((now, name))
                if name == 'coverage-admit-51':
                    return self.grant if now >= 85 else None
                self.assertEqual((name, filename), (s.proof_name(self.t), 'real-pr-authorization.json'))
                return proof

            with self.subTest(selector_fails=fails), patch.dict(os.environ, env), \
                 patch.object(s, 'run', side_effect=run), patch.object(s, 'one', side_effect=one), \
                 patch.object(s, 'artifact', side_effect=artifact), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                if fails:
                    with self.assertRaisesRegex(ValueError, r'group 0 selector completed \(failure\).*no PR code executed'):
                        s.admit()
                    self.assertEqual(now, 60)
                    self.assertEqual(artifact_reads, [])
                else:
                    s.admit()
                    self.assertGreaterEqual(now, 85)
                    self.assertLessEqual(now, 105)
                    self.assertEqual(artifact_reads[-1], (now, s.proof_name(self.t)))
                    self.assertEqual(selector_reads[-1], now, 'grant must still be checked against a live selector')
                self.assertEqual(worker_reads[0], 0)
                if fails:
                    self.assertEqual(worker_reads[-1], 60)
                else:
                    self.assertGreaterEqual(worker_reads[-1], 75)
                self.assertEqual(selector_reads[:3], [0, 30, 60])

    def test_first_cs_reservation_404_shares_the_dispatch_reconciliation_budget(self):
        cases = (
            ('ready after first 404', 0, 1, 2, None),
            ('last allowed poll can recover', 2, 1, 2, None),
            ('persistent 404', 0, 4, 4, (ValueError, 'attempt jobs lookup returned HTTP 404; no worker granted')),
            ('title and jobs share the same bound', 2, 2, 2,
             (ValueError, 'attempt jobs lookup returned HTTP 404; no worker granted')),
            ('forbidden jobs read', 0, 0, 1, (urllib.error.HTTPError, '403')),
            ('wrong job attempt', 0, 0, 1, (ValueError, 'wrong job identity')),
        )
        for name, delayed_title, missing_jobs, expected_jobs, error in cases:
            now = 0
            dispatched, run_reads, job_reads = [], [], []
            worker_job = dict(id=9, name='cs / Coverage reservation CS group 0', run_id=51, run_attempt=1,
                              status='in_progress', conclusion=None, labels=[s.POOLS['cs']], runner_id=3,
                              runner_name='cs-jed-nc-n1-pr-v1-abc-runner-def')

            def sleep(seconds):
                nonlocal now
                now += seconds

            def api(path, data=None):
                if data is not None:
                    self.assertEqual(path, f'/actions/workflows/{s.WORKER}/dispatches')
                    self.assertEqual(data['inputs']['pool'], 'cs')
                    dispatched.append(json.loads(data['inputs']['ticket']))
                    return {'workflow_run_id': 51}, now
                if path == '/actions/runs/42':
                    return self.p, now
                if path == f'/git/ref/heads/{s.WORKER_REF}':
                    return {'object': {'sha': self.t['revision']}}, now
                if path == '/actions/runs/51':
                    run_reads.append(now)
                    display = 'unindexed' if len(run_reads) <= delayed_title else s.title(dispatched[0], 'cs')
                    return dict(self.worker, display_title=display), now
                self.assertEqual(path, '/actions/runs/51/attempts/1/jobs?per_page=100')
                job_reads.append(now)
                if len(job_reads) <= missing_jobs:
                    raise urllib.error.HTTPError(path, 404, 'unindexed', None, None)
                if name == 'forbidden jobs read':
                    raise urllib.error.HTTPError(path, 403, 'forbidden', None, None)
                if name == 'wrong job attempt':
                    return {'total_count': 1, 'jobs': [dict(worker_job, run_attempt=2)]}, now
                return {'total_count': 1, 'jobs': [worker_job]}, now

            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                env = {**self.selector_env, 'RUNNER_TEMP': tmp, 'GITHUB_OUTPUT': str(Path(tmp, 'outputs')),
                       'COVERAGE_INITIAL_LABEL': s.capacity.LABEL}
                with patch.dict(os.environ, env), patch.object(s, 'api', side_effect=api), \
                     patch.object(s, 'DISPATCH_METADATA_POLLS', 4), \
                     patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                    if error is None:
                        s.choose()
                        grant = json.loads(Path(tmp, 'grant.json').read_text())
                        self.assertEqual((grant['child'], grant['pool'], grant['ticket']), (51, 'cs', dispatched[0]))
                        self.assertEqual(s.digest(grant['nonce']), dispatched[0]['key'])
                    else:
                        with self.assertRaisesRegex(*error) as raised:
                            s.choose()
                        if isinstance(raised.exception, urllib.error.HTTPError):
                            raised.exception.close()
                        self.assertFalse(Path(tmp, 'grant.json').exists())
                        self.assertFalse(Path(tmp, 'outputs').exists())
                self.assertEqual(len(dispatched), 1)
                self.assertEqual(len(job_reads), expected_jobs)
                self.assertEqual(len(run_reads), delayed_title + expected_jobs)
                self.assertEqual(job_reads[0], delayed_title * s.WORKER_METADATA_POLL_SECONDS)

    def test_ungranted_worker_stops_when_its_exact_selector_failed(self):
        env = dict(TICKET=json.dumps(self.t), GROUP='0', HEAD=self.sha, SOURCE=self.src, POOL='cs',
                   GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_ID='51')
        terminal = self.selector(status='completed', conclusion='failure', steps=[
            {'name': s.GRANT_STEP, 'conclusion': 'skipped'},
        ])
        with patch.dict(os.environ, env), patch.object(s, 'run', return_value=self.p), \
             patch.object(s, 'child_meta'), patch.object(s.time, 'sleep') as sleep, \
             patch.object(s, 'artifact', return_value=None) as artifact, \
             patch.object(s, 'one', return_value={'jobs': [self.selector(group=1), terminal]}) as one:
            with self.assertRaisesRegex(ValueError, r'attempt 1 group 0 selector completed \(failure\).*no PR code executed'):
                s.admit()
            one.assert_called_once_with('/actions/runs/42/attempts/1/jobs?per_page=100&page=1')
            artifact.assert_called_once_with(42, 'coverage-admit-51', 'grant.json')
            sleep.assert_not_called()

    def test_worker_stops_when_selector_has_finished_or_started_cleanup(self):
        for selector in (
            self.selector(status='completed', conclusion='success'),
            self.selector(status='completed', conclusion='neutral'),
            self.selector(steps=[{'name': s.GRANT_STEP, 'status': 'completed', 'conclusion': 'failure'}]),
            self.selector(steps=[{'name': s.REVOKE_STEP, 'status': 'in_progress', 'conclusion': None}]),
            self.selector(steps=[{'name': s.REVOKE_STEP, 'status': 'completed', 'conclusion': 'success'}]),
        ):
            with self.subTest(selector=selector), patch.object(s, 'selector_job', return_value=selector):
                with self.assertRaisesRegex(ValueError, 'selector .*no PR code executed'):
                    s.check_grant_selector(self.t)
        # Skipped cleanup is normal while a selector is still running.
        with patch.object(s, 'selector_job', return_value=self.selector(steps=[
                {'name': s.REVOKE_STEP, 'status': 'completed', 'conclusion': 'skipped'}])):
            self.assertEqual(s.check_grant_selector(self.t), (s.GRANT_SELECTOR_POLL_SECONDS, False))
        with patch.object(s, 'selector_job', return_value=self.selector(steps=[
                {'name': s.GRANT_STEP, 'status': 'in_progress', 'conclusion': 'failure'}])):
            self.assertEqual(s.check_grant_selector(self.t), (s.GRANT_SELECTOR_POLL_SECONDS, False))

    def test_selector_probe_never_grants_or_stops_a_live_group_for_a_sibling(self):
        env = dict(TICKET=json.dumps(self.t), GROUP='0', HEAD=self.sha, SOURCE=self.src, POOL='cs',
                   GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_ID='51')
        for observation in (
            {'jobs': [self.selector(group=1, status='completed', conclusion='failure'), self.selector()]},
            {'jobs': [self.selector(status='completed', conclusion=None)]},
            {'jobs': [self.selector(status='completed', conclusion='failure', run_attempt=2)]},
            {'jobs': [self.selector(status='completed', conclusion='failure'), self.selector(id=124)]},
            urllib.error.HTTPError('https://api.github.com', 404, 'not yet indexed', None, None),
            urllib.error.HTTPError('https://api.github.com', 401, 'unreadable', None, None),
        ):
            now = 0

            def sleep(seconds):
                nonlocal now
                now += seconds

            with self.subTest(observation=observation), patch.dict(os.environ, env), \
                 patch.object(s, 'run', return_value=self.p), patch.object(s, 'child_meta'), \
                 patch.object(s.time, 'sleep', side_effect=sleep), patch.object(s.time, 'monotonic', side_effect=lambda: now), \
                 patch.object(s, 'WORKER_ADMISSION_SECONDS', 2 * s.GRANT_POLL_SECONDS), \
                 patch.object(s, 'artifact', return_value=None) as artifact, \
                 patch.object(s, 'one', side_effect=[observation]) as one:
                with self.assertRaisesRegex(ValueError, '^no grant; no PR code executed$'):
                    s.admit()
                self.assertEqual(artifact.call_count, 2)
                self.assertEqual(now, 2 * s.GRANT_POLL_SECONDS)
                one.assert_called_once()

    def test_selector_throttle_pauses_worker_reads_then_requires_the_exact_selector(self):
        env = dict(TICKET=json.dumps(self.t), GROUP='0', HEAD=self.sha, SOURCE=self.src, POOL='cs',
                   GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_ID='51')
        proof = dict(schema=2, allowed='true', verified_membership_http_status=204, pr_number='32922',
                     author='dev', head_repository=self.src, head_sha=self.sha, base_ref='main')
        pr = dict(number=32922, user={'login': 'dev'}, state='open', draft=False,
                  head={'repo': {'full_name': self.src, 'archived': False}, 'sha': self.sha},
                  base={'repo': {'full_name': s.REPO}, 'ref': 'main'}, labels=[])
        for code, headers, cooldown, final_forbidden in (
            (403, {'X-RateLimit-Remaining': '4999'}, 60, False),
            (429, {'Retry-After': '75'}, 75, False),
            (503, {'Retry-After': '75'}, 75, False),
            (403, {'X-RateLimit-Remaining': '4999'}, 60, True),
        ):
            now = 0
            request_times, selector_reads, sleeps = [], [], []

            def sleep(seconds):
                nonlocal now
                sleeps.append(seconds)
                now += seconds

            def run(run_id):
                request_times.append(now)
                return {42: self.p, 51: self.worker}[run_id]

            def one(path):
                request_times.append(now)
                if path == '/pulls/32922':
                    return pr
                self.assertEqual(path, '/actions/runs/42/attempts/1/jobs?per_page=100&page=1')
                selector_reads.append(now)
                if now == 0:
                    raise urllib.error.HTTPError(path, code, 'throttled', headers,
                        BytesIO(b'{"message":"You have exceeded a secondary rate limit."}'))
                if final_forbidden:
                    raise urllib.error.HTTPError(path, 403, 'forbidden', {'X-RateLimit-Remaining': '4998'},
                        BytesIO(b'{"message":"Resource not accessible by integration"}'))
                return {'jobs': [self.selector()]}

            def artifact(parent, name, filename):
                request_times.append(now)
                self.assertEqual(parent, 42)
                if name == 'coverage-admit-51':
                    return self.grant if now >= cooldown else None
                self.assertEqual((name, filename), (s.proof_name(self.t), 'real-pr-authorization.json'))
                return proof

            with self.subTest(code=code, cooldown=cooldown, final_forbidden=final_forbidden), \
                 patch.dict(os.environ, env), patch.object(s, 'run', side_effect=run), \
                 patch.object(s, 'one', side_effect=one), patch.object(s, 'artifact', side_effect=artifact), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                if final_forbidden:
                    with self.assertRaisesRegex(urllib.error.HTTPError, '403: forbidden') as exc:
                        s.admit()
                    exc.exception.close()
                else:
                    s.admit()
                self.assertEqual(selector_reads, [0, cooldown])
                self.assertEqual(set(request_times), {0, cooldown})
                self.assertEqual(sleeps, [cooldown])

    def test_repeated_selector_throttle_backs_off_without_extending_admission_deadline(self):
        now = 0
        sleeps, selector_reads = [], []

        def sleep(seconds):
            nonlocal now
            sleeps.append(seconds)
            now += seconds

        def selector(path):
            selector_reads.append(now)
            raise urllib.error.HTTPError(path, 429, 'throttled', None, None)

        with patch.object(s, 'WORKER_ADMISSION_SECONDS', 130), patch.object(s, 'parent_meta'), \
             patch.object(s, 'reconcile_child_meta'), patch.object(s, 'admission_artifact', return_value=None) as grant, \
             patch.object(s, 'one', side_effect=selector), patch.object(s.time, 'monotonic', side_effect=lambda: now), \
             patch.object(s.time, 'sleep', side_effect=sleep):
            with self.assertRaisesRegex(ValueError, '^no grant; no PR code executed$'):
                s.wait_for_grant(self.t, 51, 'cs')
            self.assertEqual(selector_reads, [0, 60, 120])
            self.assertEqual(grant.call_count, 3)
            self.assertEqual(sleeps, [60, 60, 10])
            self.assertEqual(now, 130)

    def test_grant_polling_checks_parent_at_selector_cadence(self):
        now = 0
        parents, selectors, grants = [], [], []

        def sleep(seconds):
            nonlocal now
            now += seconds

        def grant(*_):
            grants.append(now)
            return self.grant if now >= 65 else None

        with patch.object(s, 'parent_meta', side_effect=lambda *_: parents.append(now)), \
             patch.object(s, 'reconcile_child_meta'), patch.object(s, 'admission_artifact', side_effect=grant), \
             patch.object(s, 'selector_job', side_effect=lambda *_, **__: selectors.append(now)), \
             patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
            s.wait_for_grant(self.t, 51, 'cs')
        self.assertEqual(grants, list(range(0, 71, 10)))
        self.assertEqual(parents, [0, 0, 30, 60])
        self.assertEqual(selectors, [0, 30, 60])

    def test_selector_throttling_keeps_its_backoff_when_other_reads_succeed(self):
        now, selectors = 0, []

        def sleep(seconds):
            nonlocal now
            now += seconds

        def selector(*_, **__):
            selectors.append(now)
            raise urllib.error.HTTPError('/jobs', 429, 'limited', {'Retry-After': '5'}, None)

        with patch.object(s, 'WORKER_ADMISSION_SECONDS', 350), patch.object(s, 'parent_meta'), \
             patch.object(s, 'reconcile_child_meta'), patch.object(s, 'admission_artifact', return_value=None) as grant, \
             patch.object(s, 'selector_job', side_effect=selector), \
             patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
            with self.assertRaisesRegex(ValueError, '^no grant; no PR code executed$'):
                s.wait_for_grant(self.t, 51, 'cs')
        self.assertEqual(selectors[:6], [0, 30, 60, 90, 130, 210])
        self.assertGreater(grant.call_count, len(selectors))
        self.assertEqual(now, 350)

    def test_worker_waits_for_complete_identity_without_hot_polling(self):
        ticket = dict(self.t, title_version=2)
        worker = dict(self.worker, display_title='GROUP0')
        marker = dict(run_id=51, run_attempt=1, status='completed', conclusion='skipped',
                      name=s.title(ticket, 'cs') + s.IDENTITY_SUFFIX)
        grant = dict(self.grant, ticket=ticket)
        now = 0
        reads, parents, grants = [], [], []

        def sleep(seconds):
            nonlocal now
            now += seconds

        def one(path):
            self.assertEqual(path, '/actions/runs/51/attempts/1/jobs?per_page=100')
            reads.append(now)
            return {'total_count': 2 if now < 60 else 1, 'jobs': [marker]}

        def artifact(*_):
            grants.append(now)
            return grant

        with patch.object(s, 'parent_meta', side_effect=lambda *_: parents.append(now)), \
             patch.object(s, 'selector_job', return_value=None), patch.object(s, 'run', return_value=worker), \
             patch.object(s, 'one', side_effect=one), patch.object(s, 'admission_artifact', side_effect=artifact), \
             patch.object(s.secrets, 'randbelow', return_value=0), \
             patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
            s.wait_for_grant(ticket, 51, 'cs')
        self.assertEqual(reads[:4], [0, 5, 10, 15])
        self.assertLessEqual(len(reads), 7)
        self.assertEqual(grants, [60])
        self.assertEqual(parents[:3], [0, 30, 60])

    def test_worker_checks_selector_while_respecting_identity_retry_after(self):
        for code, retry_after, selector_failure, recovery in ((404, 5, 0, None), (404, 5, 30, None),
                (404, 60, 30, None), (404, 60, None, 60), (503, 5, 30, None),
                (503, 60, 30, None), (503, 60, None, 60)):
            now = 0
            reads, selectors, grants = [], [], []

            def sleep(seconds):
                nonlocal now
                now += seconds

            def run(_):
                reads.append(now)
                if recovery is not None and now >= recovery:
                    return self.worker
                raise urllib.error.HTTPError('/actions/runs/51', code, 'unavailable',
                                             {'Retry-After': str(retry_after)}, None)

            def selector(*_, **__):
                selectors.append(now)
                return ({'status': 'completed', 'conclusion': 'failure'}
                        if selector_failure is not None and now >= selector_failure else None)

            def artifact(*_):
                grants.append(now)
                return self.grant

            with self.subTest(code=code, retry_after=retry_after, failure=selector_failure), \
                 patch.object(s, 'parent_meta'), patch.object(s, 'selector_job', side_effect=selector), \
                 patch.object(s, 'run', side_effect=run), patch.object(s, 'admission_artifact', side_effect=artifact), \
                 patch.object(s.secrets, 'randbelow', return_value=0), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                if selector_failure is None:
                    s.wait_for_grant(self.t, 51, 'cs')
                    self.assertEqual(grants, [recovery])
                else:
                    with self.assertRaisesRegex(ValueError, 'selector completed \\(failure\\).*no PR code executed'):
                        s.wait_for_grant(self.t, 51, 'cs')
                    self.assertEqual(now, selector_failure)
                    self.assertEqual(grants, [])
            check_until = now + 1 if selector_failure is not None else now
            self.assertEqual(selectors, list(range(0, check_until, 30)))
            self.assertTrue(all(b - a >= retry_after for a, b in zip(reads, reads[1:])))

    def test_worker_liveness_cooldown_does_not_inherit_identity_cooldown(self):
        for hint, throttle, stopped_at in ((120, 5, 30), (900, 5, 30), (900, 60, 60)):
            now, reads, selectors = [0], [], []

            def run(_):
                reads.append(now[0])
                raise urllib.error.HTTPError('/worker/jobs', 404, 'not indexed', {'Retry-After': str(hint)}, None)

            def selector(*_args, **_kwargs):
                selectors.append(now[0])
                if len(selectors) == 1:
                    raise urllib.error.HTTPError('/parent/jobs', 429, 'limited', {'Retry-After': str(throttle)}, None)
                return dict(status='completed', conclusion='failure')

            with self.subTest(hint=hint, throttle=throttle), patch.object(s, 'parent_meta'), \
                 patch.object(s, 'run', side_effect=run), patch.object(s, 'selector_job', side_effect=selector), \
                 patch.object(s, 'admission_artifact') as artifact, \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
                 patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                with self.assertRaisesRegex(ValueError, 'selector completed \\(failure\\)'):
                    s.wait_for_grant(self.t, 51, 'cs')
                self.assertEqual(now[0], stopped_at)
                self.assertEqual(reads, [0])
                self.assertEqual(selectors, [0, stopped_at])
                artifact.assert_not_called()

    def test_worker_can_recover_after_one_bounded_service_cooldown(self):
        for initial_transport_error, recover, hint in ((False, True, 120), (True, True, 120),
                                                        (False, False, 120), (False, True, 900),
                                                        (False, False, 900)):
            now, reads, parents = [0], [], []
            hint_at = 5 if initial_transport_error else 0

            def run(_):
                reads.append(now[0])
                if initial_transport_error and now[0] == 0:
                    raise OSError('connection reset')
                if recover and now[0] >= hint_at + hint:
                    return self.worker
                raise urllib.error.HTTPError('/worker/jobs', 503, 'unavailable', {'Retry-After': str(hint)}, None)

            with self.subTest(initial_transport_error=initial_transport_error, recover=recover, hint=hint), \
                 patch.object(s, 'parent_meta', side_effect=lambda *_: parents.append(now[0])), \
                 patch.object(s, 'run', side_effect=run), patch.object(s, 'selector_job', return_value=None), \
                 patch.object(s, 'admission_artifact', return_value=self.grant) as artifact, \
                 patch.object(s.secrets, 'randbelow', return_value=0), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
                 patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                if recover:
                    s.wait_for_grant(self.t, 51, 'cs')
                    self.assertEqual(now[0], hint_at + hint)
                    artifact.assert_called_once()
                else:
                    with self.assertRaisesRegex(TimeoutError, 'identity.*retry budget'):
                        s.wait_for_grant(self.t, 51, 'cs')
                    self.assertLessEqual(now[0], s.WORKER_READ_RECOVERY_SECONDS + hint)
                    artifact.assert_not_called()
                self.assertIn(30, parents)
                self.assertEqual(reads, ([0] if not initial_transport_error else [0, 5]) + [hint_at + hint])

    def test_worker_bounds_transient_identity_errors_and_rejects_permission_errors(self):
        for code in (503, 403, 'network'):
            now = 0
            reads, selectors = [], []

            def sleep(seconds):
                nonlocal now
                now += seconds

            def run(_):
                reads.append(now)
                if code == 'network':
                    raise OSError('transport unavailable')
                raise urllib.error.HTTPError('/actions/runs/51', code, 'unavailable', None, None)

            with self.subTest(code=code), patch.object(s, 'WORKER_ADMISSION_SECONDS', 180), \
                 patch.object(s, 'parent_meta'), patch.object(s, 'run', side_effect=run), \
                 patch.object(s, 'selector_job', side_effect=lambda *_, **__: selectors.append(now)), \
                 patch.object(s, 'admission_artifact') as artifact, patch.object(s.secrets, 'randbelow', return_value=0), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                if code != 403:
                    with self.assertRaisesRegex(TimeoutError, 'identity.*retry budget'):
                        s.wait_for_grant(self.t, 51, 'cs')
                    self.assertLessEqual(now, s.WORKER_READ_RECOVERY_SECONDS)
                    self.assertEqual(selectors, [0, 30, 60])
                else:
                    with self.assertRaises(urllib.error.HTTPError):
                        s.wait_for_grant(self.t, 51, 'cs')
                    self.assertEqual((now, reads), (0, [0]))
                artifact.assert_not_called()

    def test_throttled_reads_check_liveness_through_final_authorization(self):
        env = dict(TICKET=json.dumps(self.t), GROUP='0', HEAD=self.sha, SOURCE=self.src, POOL='cs',
                   GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_ID='51')
        proof = dict(schema=2, allowed='true', verified_membership_http_status=204, pr_number='32922',
                     author='dev', head_repository=self.src, head_sha=self.sha, base_ref='main')
        pr = dict(number=32922, user={'login': 'dev'}, state='open', draft=False,
                  head={'repo': {'full_name': self.src, 'archived': False}, 'sha': self.sha},
                  base={'repo': {'full_name': s.REPO}, 'ref': 'main'}, labels=[])
        for blocked in ('parent', 'identity', 'grant', 'proof', 'pr', 'final parent'):
            for stopped in ('selector', 'parent', 'rerun'):
                if blocked in ('parent', 'final parent') and stopped != 'selector':
                    continue  # The parent endpoint itself cannot be read in this scenario.
                now = 0
                parent_reads = 0
                requests = []

                def sleep(seconds):
                    nonlocal now
                    now += seconds

                def read(endpoint, throttled=False):
                    requests.append((now, endpoint, throttled))
                    if throttled:
                        raise urllib.error.HTTPError(endpoint, 429, 'throttled', {'Retry-After': '5'}, None)

                def run(_):
                    nonlocal parent_reads
                    parent_reads += 1
                    read('parent', blocked == 'parent' or (blocked == 'final parent' and parent_reads >= 3))
                    if stopped == 'parent' and now >= 30:
                        return dict(self.p, status='completed', conclusion='cancelled')
                    if stopped == 'rerun' and now >= 30:
                        return dict(self.p, run_attempt=2)
                    return self.p

                def identify(*_, **__):
                    read('identity', blocked == 'identity')

                def artifact(_, name, __):
                    phase = 'grant' if name == 'coverage-admit-51' else 'proof'
                    read(phase, blocked == phase)
                    return self.grant if phase == 'grant' else proof

                def one(path):
                    phase = 'pr' if path == '/pulls/32922' else 'selector'
                    read(phase, blocked == phase)
                    if phase == 'pr':
                        return pr
                    selector = (self.selector(status='completed', conclusion='failure')
                                if stopped == 'selector' and now >= 30 else self.selector())
                    return {'jobs': [selector]}

                with self.subTest(blocked=blocked, stopped=stopped), patch.dict(os.environ, env), \
                     patch.object(s, 'run', side_effect=run), patch.object(s, 'reconcile_child_meta', side_effect=identify), \
                     patch.object(s, 'artifact', side_effect=artifact), patch.object(s, 'one', side_effect=one), \
                     patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                    expected = 'selector' if stopped == 'selector' else 'parent'
                    with self.assertRaisesRegex(ValueError, f'{expected} .*no PR code executed'):
                        s.admit()
                self.assertLessEqual(now, 300)
                for (when, _, throttled), (following, _, _) in zip(requests, requests[1:]):
                    if throttled:
                        self.assertGreaterEqual(following - when, 5, requests)

    def test_throttled_identity_checks_selector_after_secondary_limit(self):
        now = 0
        requests = []

        def sleep(seconds):
            nonlocal now
            now += seconds

        def identity(*_, **__):
            requests.append(('identity', now))
            raise urllib.error.HTTPError('/actions/runs/51', 403, 'limited', {},
                BytesIO(b'{"message":"You have exceeded a secondary rate limit."}'))

        def selector(*_, **__):
            requests.append(('selector', now))
            return {'status': 'completed', 'conclusion': 'cancelled'} if now >= 30 else None

        with patch.object(s, 'parent_meta'), patch.object(s, 'reconcile_child_meta', side_effect=identity), \
             patch.object(s, 'selector_job', side_effect=selector), patch.object(s, 'admission_artifact') as artifact, \
             patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
            with self.assertRaisesRegex(ValueError, 'selector completed \\(cancelled\\).*no PR code executed'):
                s.wait_for_grant(self.t, 51, 'cs')
        self.assertEqual(requests, [('identity', 0), ('selector', 60)])
        artifact.assert_not_called()

    def test_secondary_limit_rechecks_liveness_when_it_stops_after_first_probe(self):
        for stopped, stopped_at, expected_time in (
                ('selector', 61, 300), ('selector', 421, 540),
                ('parent', 61, 300), ('parent', 421, 540)):
            now, selector_reads, parent_reads = 0, [], []

            def sleep(seconds):
                nonlocal now
                now += seconds

            def identity(*_, **__):
                raise urllib.error.HTTPError('/actions/runs/51', 403, 'limited', {},
                    BytesIO(b'{"message":"You have exceeded a secondary rate limit."}'))

            def parent(_):
                parent_reads.append(now)
                return (dict(self.p, status='completed', conclusion='cancelled')
                        if stopped == 'parent' and now >= stopped_at else self.p)

            def selector(*_, **__):
                selector_reads.append(now)
                return (self.selector(status='completed', conclusion='failure')
                        if stopped == 'selector' and now >= stopped_at else self.selector())

            with self.subTest(stopped=stopped, stopped_at=stopped_at), \
                 patch.object(s, 'run', side_effect=parent), patch.object(s, 'reconcile_child_meta', side_effect=identity), \
                 patch.object(s, 'selector_job', side_effect=selector), patch.object(s, 'admission_artifact') as grant, \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                with self.assertRaisesRegex(ValueError, f'{stopped} .*no PR code executed'):
                    s.wait_for_grant(self.t, 51, 'cs')
            self.assertEqual(now, expected_time)
            self.assertEqual(selector_reads[:2], [60, 300])
            self.assertIn(60, parent_reads)
            grant.assert_not_called()

    def test_liveness_checks_do_not_starve_recovering_required_read(self):
        for quota, recovery in ((1, 0), (2, 0), (1, 31), (2, 31)):
            now, reads = 0, []

            def sleep(seconds):
                nonlocal now
                now += seconds

            def request(phase):
                reads.append((phase, now))
                used = sum(1 for _, at in reads if at == now)
                if (phase == 'identity' and (now == 0 or now < recovery)) or used > quota:
                    raise urllib.error.HTTPError('/actions', 429, 'limited', {'Retry-After': '5'}, None)

            def identity(*_, **__):
                request('identity')

            def selector(*_, **__):
                request('selector')
                return self.selector()

            def parent(_):
                request('parent')
                return self.p

            with self.subTest(quota=quota, recovery=recovery), patch.object(s, 'parent_meta'), \
                 patch.object(s, 'reconcile_child_meta', side_effect=identity), patch.object(s, 'run', side_effect=parent), \
                 patch.object(s, 'selector_job', side_effect=selector), patch.object(s, 'admission_artifact', return_value=self.grant), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                s.wait_for_grant(self.t, 51, 'cs')
            self.assertGreaterEqual(now, recovery)
            self.assertLessEqual(now, 150)
            self.assertEqual(reads[-1], ('identity', now))

    def test_final_authorization_makes_progress_with_a_narrow_quota(self):
        # A full selector lookup and the following parent read must fit into
        # one quota window. The initial parent read need not be repeated.
        for pages in (1, 2):
            for stopped in (None, 'parent', 'selector', 'rerun'):
                now, counts, reads = 0, {}, []
                others = [self.selector(group=1, id=i) for i in range(100)]

                def request(phase):
                    period = int(now // 5)
                    counts[period] = counts.get(period, 0) + 1
                    limited = counts[period] > pages + 1
                    reads.append((now, phase, limited))
                    if limited:
                        raise urllib.error.HTTPError('/actions', 429, 'limited', {'Retry-After': '5'}, None)

                def parent(_):
                    request('parent')
                    if stopped == 'rerun' and now >= 5:
                        return dict(self.p, run_attempt=2)
                    return (dict(self.p, status='completed', conclusion='cancelled')
                            if stopped == 'parent' and now >= 5 else self.p)

                def one(path):
                    request('selector')
                    selector = (self.selector(status='completed', conclusion='cancelled')
                                if stopped == 'selector' and now >= 5 else self.selector())
                    return {'jobs': others if pages == 2 and path.endswith('page=1') else [selector]}

                def sleep(seconds):
                    nonlocal now
                    now += seconds

                with self.subTest(pages=pages, stopped=stopped), \
                     patch.object(s, 'run', side_effect=parent), patch.object(s, 'one', side_effect=one), \
                     patch.object(s.time, 'monotonic', side_effect=lambda: now), \
                     patch.object(s.time, 'sleep', side_effect=sleep), s.admission_window(deadline=400, ticket=self.t):
                    if stopped:
                        with self.assertRaisesRegex(ValueError, 'parent ' if stopped == 'rerun' else f'{stopped} '):
                            s.parent_meta(self.t, require_selector=True)
                    else:
                        self.assertEqual(s.parent_meta(self.t, require_selector=True), self.p)
                        self.assertLess(now, 100)
                        self.assertEqual(reads[-pages - 1:], [(now, 'selector', False)] * pages + [(now, 'parent', False)])

    def test_final_authorization_fails_closed_if_a_fresh_pair_cannot_fit(self):
        now, counts = 0, {}

        def request():
            period = int(now // 5)
            counts[period] = counts.get(period, 0) + 1
            if counts[period] > 1:
                raise urllib.error.HTTPError('/actions', 429, 'limited', {'Retry-After': '5'}, None)

        def parent(_):
            request()
            return self.p

        def selector(*_args, **_kwargs):
            request()
            return self.selector()

        def sleep(seconds):
            nonlocal now
            now += seconds

        with patch.object(s, 'run', side_effect=parent), patch.object(s, 'selector_job', side_effect=selector), \
             patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep), \
             s.admission_window(deadline=30, ticket=self.t):
            with self.assertRaises(s.AdmissionDeadlineExceeded):
                s.parent_meta(self.t, require_selector=True)
        self.assertLessEqual(now, 30)

    def test_throttled_liveness_probe_does_not_starve_the_other_probe(self):
        for blocked, status in (('selector', 429), ('selector', 503), ('parent', 429),
                                ('parent-after-selector', 429), ('selector-after-parent', 429)):
            now, reads = 0, []

            def sleep(seconds):
                nonlocal now
                now += seconds

            def identity(*_, **__):
                reads.append(('identity', now, True))
                raise urllib.error.HTTPError('/identity', 429, 'limited', {'Retry-After': '5'}, None)

            def parent(_):
                limited = ((blocked == 'parent' and now > 0)
                           or (blocked == 'parent-after-selector'
                               and any(name == 'selector' and when == now and not failed
                                       for name, when, failed in reads)))
                reads.append(('parent', now, limited))
                if limited:
                    raise urllib.error.HTTPError('/parent', status, 'limited', {'Retry-After': '5'}, None)
                return (dict(self.p, status='completed', conclusion='cancelled')
                        if blocked in ('selector', 'parent-after-selector') and now >= 6 else self.p)

            def selector(*_, **__):
                limited = (blocked == 'selector' or (blocked == 'selector-after-parent'
                           and (now == 5 or any(name == 'parent' and when == now and not failed
                                               for name, when, failed in reads))))
                reads.append(('selector', now, limited))
                if limited:
                    raise urllib.error.HTTPError('/selector', status, 'limited', {'Retry-After': '5'}, None)
                return (self.selector(status='completed', conclusion='failure')
                        if now >= 6 else self.selector())

            with self.subTest(blocked=blocked, status=status), patch.object(s, 'run', side_effect=parent), \
                 patch.object(s, 'selector_job', side_effect=selector), \
                 patch.object(s, 'reconcile_child_meta', side_effect=identity), \
                 patch.object(s, 'admission_artifact') as grant, \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                expected = 'parent' if blocked in ('selector', 'parent-after-selector') else 'selector'
                with self.assertRaisesRegex(ValueError, f'{expected} .*no PR code executed'):
                    s.wait_for_grant(self.t, 51, 'cs')
            self.assertLessEqual(now, 300)
            for (_, when, limited), (_, following, _) in zip(reads, reads[1:]):
                if limited:
                    self.assertGreaterEqual(following - when, 5, reads)
            grant.assert_not_called()

    def test_rate_limited_reads_can_recover_near_the_deadline(self):
        for phase in ('admission', 'worker'):
            now, reads = 0, []

            def sleep(seconds):
                nonlocal now
                now += seconds

            def read():
                reads.append(now)
                if now < 100:
                    raise urllib.error.HTTPError('/read', 429, 'limited', {'Retry-After': '5'}, None)
                return 'recovered'

            with self.subTest(phase=phase), patch.object(s.time, 'monotonic', side_effect=lambda: now), \
                 patch.object(s.time, 'sleep', side_effect=sleep):
                if phase == 'admission':
                    with s.admission_window(deadline=130):
                        self.assertEqual(s.required_admission_read(read), 'recovered')
                else:
                    self.assertEqual(s.read_worker('test', read, deadline=130), 'recovered')
            self.assertEqual(reads, [0, 5, 15, 35, 75, 102.5])

    def test_liveness_probe_order_survives_intermittent_required_reads(self):
        for blocked in ('selector', 'parent'):
            now, artifact_reads = 0, 0

            def sleep(seconds):
                nonlocal now
                now += seconds

            def parent(_):
                if blocked == 'parent' and now > 0:
                    raise urllib.error.HTTPError('/parent', 429, 'limited', {'Retry-After': '5'}, None)
                return (dict(self.p, status='completed', conclusion='cancelled')
                        if blocked == 'selector' and now > 0 else self.p)

            def selector(*_, **__):
                if blocked == 'selector':
                    raise urllib.error.HTTPError('/selector', 429, 'limited', {'Retry-After': '5'}, None)
                return (self.selector(status='completed', conclusion='failure')
                        if now >= 6 else self.selector())

            def artifact(*_):
                nonlocal artifact_reads
                artifact_reads += 1
                if artifact_reads % 2:
                    raise urllib.error.HTTPError('/artifact', 429, 'limited', {'Retry-After': '5'}, None)
                return None

            with self.subTest(blocked=blocked), patch.object(s, 'WORKER_ADMISSION_SECONDS', 200), \
                 patch.object(s, 'run', side_effect=parent), patch.object(s, 'selector_job', side_effect=selector), \
                 patch.object(s, 'reconcile_child_meta'), patch.object(s, 'artifact', side_effect=artifact), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                expected = 'parent' if blocked == 'selector' else 'selector'
                with self.assertRaisesRegex(ValueError, f'{expected} .*no PR code executed'):
                    s.wait_for_grant(self.t, 51, 'cs')
            self.assertLess(now, 150)
            self.assertGreater(artifact_reads, 2)

    def test_cleanup_inherits_the_server_cooldown_not_the_client_backoff(self):
        for hint, remaining, expected, cleanup in ((0, 100, 60, 60), (5, 100, 50, 5),
                                                   (70, 100, 70, 70), (150, 100, 150, 150)):
            with self.subTest(hint=hint), tempfile.TemporaryDirectory() as tmp, \
                 patch.dict(os.environ, {'GITHUB_ENV': str(Path(tmp, 'env'))}), \
                 patch.object(s.time, 'time', return_value=1000):
                delay, _ = s.rate_limit_pause(hint, 120, remaining=remaining)
                self.assertEqual(delay, expected)
                self.assertEqual(Path(tmp, 'env').read_text().strip(), f'COVERAGE_API_RETRY_AT={1000 + cleanup}')

    def test_interrupted_client_backoff_still_allows_worker_cleanup(self):
        now, sleeps = [1000], []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.joinpath('reservation.json').write_text(json.dumps(dict(
                ticket=self.t, child=51, pool='cs', nonce='test-nonce')))
            env = dict(RUNNER_TEMP=tmp, GITHUB_ENV=str(root / 'env'), GITHUB_RUN_ID='42',
                       GITHUB_RUN_ATTEMPT='1', GROUP='0', PR='32922', HEAD=self.sha, SOURCE=self.src, CHILD='')

            def sleep(seconds):
                sleeps.append(seconds)
                if len(sleeps) == 6:
                    raise SystemExit('selector cancelled during backoff')
                now[0] += seconds

            def throttled():
                raise urllib.error.HTTPError('/actions', 429, 'limited', {'Retry-After': '5'}, None)

            with patch.dict(os.environ, env), patch.object(s.time, 'time', side_effect=lambda: now[0]), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), patch.object(s.time, 'sleep', side_effect=sleep), \
                 patch.object(s, 'reconcile_child_meta', return_value={'status': 'queued'}), \
                 patch.object(s, 'request_cancellation', return_value=True) as cancel:
                with self.assertRaises(SystemExit):
                    s.read_worker('selected worker', throttled, deadline=2000)
                self.assertEqual(sleeps, [5, 10, 20, 40, 80, 120])
                # The Actions runner applies GITHUB_ENV after the interrupted step.
                os.environ.update(line.split('=', 1) for line in root.joinpath('env').read_text().splitlines())
                s.revoke()
            self.assertEqual(sleeps[-1], 5)
            cancel.assert_called_once()

    def test_endpoint_throttle_limits_liveness_poll_frequency(self):
        for limit, stopped_at, expected in ((130, None, [5, 35, 102.5]),
                                             (119, 96, [5, 35, 97])):
            now, selectors, parents = 0, [], []

            def sleep(seconds):
                nonlocal now
                now += seconds

            def identity(*_, **__):
                raise urllib.error.HTTPError('/actions/runs/51', 429, 'limited', {'Retry-After': '5'}, None)

            def selector(*_, **__):
                selectors.append(now)
                return (self.selector(status='completed', conclusion='failure')
                        if stopped_at is not None and now >= stopped_at else self.selector())

            def parent(_):
                parents.append(now)
                return self.p

            with self.subTest(limit=limit), patch.object(s, 'WORKER_ADMISSION_SECONDS', limit), \
                 patch.object(s, 'run', side_effect=parent), patch.object(s, 'reconcile_child_meta', side_effect=identity), \
                 patch.object(s, 'selector_job', side_effect=selector), patch.object(s, 'admission_artifact') as grant, \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                failure = s.AdmissionDeadlineExceeded if stopped_at is None else ValueError
                with self.assertRaisesRegex(failure, 'no PR code executed'):
                    s.wait_for_grant(self.t, 51, 'cs')
            self.assertEqual(selectors, expected)
            self.assertEqual(parents, [0, *(selectors if stopped_at is None else selectors[:-1])])
            grant.assert_not_called()

    def test_parent_probe_requires_the_right_run_and_never_rejects_a_stale_attempt(self):
        for parent in (dict(self.p, run_attempt=2, head_sha='c'*40),
                       dict(self.p, run_attempt=0, status='completed', conclusion='failure'),
                       dict(self.p, run_attempt=None, status='completed', conclusion='failure'),
                       dict(self.p, run_attempt=1, status='completed', conclusion='failure')):
            ticket = dict(self.t, attempt=2) if parent['run_attempt'] == 1 else self.t
            with self.subTest(parent=parent), patch.object(s, 'run', return_value=parent):
                self.assertEqual(s.check_parent_stopped(ticket), (s.GRANT_SELECTOR_POLL_SECONDS, False))

    def test_liveness_probe_throttle_does_not_starve_the_required_read(self):
        for code, hint, pause in ((429, 5, 10), (503, 60, 60), (404, 60, 60), (403, None, 60)):
            now = 0
            reads = []

            def sleep(seconds):
                nonlocal now
                now += seconds

            def identity(*_, **__):
                reads.append(('identity', now))
                if now == 0:
                    raise urllib.error.HTTPError('/actions/runs/51', 429, 'limited', {'Retry-After': '5'}, None)

            def selector(*_, **__):
                reads.append(('selector', now))
                if now == 5:
                    headers = {'Retry-After': str(hint)} if hint is not None else {}
                    raise urllib.error.HTTPError('/jobs', code, 'unavailable', headers, None)
                return None

            with self.subTest(code=code), patch.object(s, 'parent_meta'), \
                 patch.object(s, 'reconcile_child_meta', side_effect=identity), \
                 patch.object(s, 'selector_job', side_effect=selector), \
                 patch.object(s, 'admission_artifact', return_value=self.grant), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                s.wait_for_grant(self.t, 51, 'cs')
            self.assertEqual(reads, [('identity', 0), ('selector', 5), ('identity', 5 + pause)])

    def test_persistent_global_throttle_stays_within_deadline_and_cooldowns(self):
        now = 0
        reads = []

        def sleep(seconds):
            nonlocal now
            now += seconds

        def throttled(*_, **__):
            reads.append(now)
            raise urllib.error.HTTPError('/actions', 429, 'limited', {'Retry-After': '5'}, None)

        with patch.object(s, 'WORKER_ADMISSION_SECONDS', 25), patch.object(s, 'run', side_effect=throttled), \
             patch.object(s, 'selector_job', side_effect=throttled), patch.object(s, 'admission_artifact') as artifact, \
             patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
            with self.assertRaisesRegex(s.AdmissionDeadlineExceeded, 'no PR code executed'):
                s.wait_for_grant(self.t, 51, 'cs')
        self.assertEqual(reads, [0, 5, 15, 20])
        artifact.assert_not_called()

    def test_admission_backoff_grows_until_read_succeeds(self):
        env = dict(TICKET=json.dumps(self.t), GROUP='0', HEAD=self.sha, SOURCE=self.src, POOL='cs',
                   GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_ID='51')
        proof = dict(schema=2, allowed='true', verified_membership_http_status=204, pr_number='32922',
                     author='dev', head_repository=self.src, head_sha=self.sha, base_ref='main')
        pr = dict(number=32922, user={'login': 'dev'}, state='open', draft=False,
                  head={'repo': {'full_name': self.src, 'archived': False}, 'sha': self.sha},
                  base={'repo': {'full_name': s.REPO}, 'ref': 'main'}, labels=[])
        for permission_error in (False, True):
            now = 0
            parent_reads, selector_reads, sleeps = [], [], []
            throttled = 'You have exceeded a secondary rate limit.'

            def error(path, message):
                return urllib.error.HTTPError(path, 403, 'Forbidden', {'X-RateLimit-Remaining': '4999'},
                                              BytesIO(json.dumps({'message': message}).encode()))

            def sleep(seconds):
                nonlocal now
                sleeps.append(seconds)
                now += seconds

            def run(run_id):
                if run_id == 51:
                    return self.worker
                self.assertEqual(run_id, 42)
                parent_reads.append(now)
                if 0 < now < 75:
                    raise error('/actions/runs/42', 'Resource not accessible by integration' if permission_error else throttled)
                return self.p

            def one(path):
                if path == '/pulls/32922':
                    if now < 240:
                        raise urllib.error.HTTPError(path, 429, 'throttled', {'Retry-After': '60'}, None)
                    return pr
                self.assertEqual(path, '/actions/runs/42/attempts/1/jobs?per_page=100&page=1')
                selector_reads.append(now)
                if now < 75:
                    raise error(path, throttled)
                return {'jobs': [self.selector()]}

            def artifact(parent, name, filename):
                self.assertEqual(parent, 42)
                if name == 'coverage-admit-51':
                    return self.grant if now >= 75 else None
                self.assertEqual((name, filename), (s.proof_name(self.t), 'real-pr-authorization.json'))
                return proof

            with self.subTest(permission_error=permission_error), patch.dict(os.environ, env), \
                 patch.object(s, 'run', side_effect=run), patch.object(s, 'one', side_effect=one), \
                 patch.object(s, 'artifact', side_effect=artifact), \
                 patch.object(s, 'WORKER_ADMISSION_SECONDS', 300), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                if permission_error:
                    with self.assertRaisesRegex(urllib.error.HTTPError, '403: Forbidden') as denied:
                        s.admit()
                    denied.exception.close()
                    self.assertEqual(now, 60)
                    self.assertEqual(parent_reads, [0, 0, 60])
                    self.assertEqual(selector_reads, [0])
                    self.assertEqual(sleeps, [60])
                else:
                    s.admit()
                    self.assertEqual(now, 240)
                    self.assertEqual(parent_reads[:3], [0, 0, 60])
                    self.assertIn(180, parent_reads)
                    self.assertEqual(parent_reads[-1], 240)
                    self.assertEqual(selector_reads, [0, 120, 180, 240])
                    self.assertEqual(sleeps, [60, 60, 60, 60])

    def test_admission_deadline_bounds_parent_and_selector_io_during_artifact_retry(self):
        parent_path = '/actions/runs/42'
        selector_path = '/actions/runs/42/attempts/1/jobs?per_page=100&page=1'
        for slow in ('parent', 'selector'):
            now = 0
            late_reads, artifact_reads = [], []

            def sleep(seconds):
                nonlocal now
                now = 1130 if now == 0 else now + seconds

            def open_request(req, timeout):
                nonlocal now
                path = req.full_url.removeprefix(s.API)
                self.assertIn(path, (parent_path, selector_path))
                if now >= 1135:
                    late_reads.append((path, now, timeout))
                    if len(late_reads) == 1:
                        now += 25 if slow == 'parent' else 2
                    else:
                        now += 25
                payload = (dict(self.p, status='queued') if now >= 1135 else self.p) if path == parent_path else {
                    'jobs': [self.selector()]}
                response = BytesIO(json.dumps(payload).encode())
                response.headers = {'Date': 'Thu, 01 Jan 1970 00:00:00 GMT'}
                return response

            def artifact(parent, name, filename):
                artifact_reads.append(now)
                if now == 1130:
                    raise urllib.error.HTTPError('https://api.github.com', 503, 'unavailable', None, None)
                return None

            with self.subTest(slow=slow), patch.dict(os.environ, {'ACTIONS_TOKEN': 'test-token'}), \
                 patch.object(s, 'reconcile_child_meta'), patch.object(s, 'artifact', side_effect=artifact), \
                 patch.object(s.urllib.request, 'build_opener') as opener, \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                opener.return_value.open.side_effect = open_request
                with self.assertRaisesRegex((ValueError, RuntimeError), 'admission deadline exceeded.*no PR code executed'):
                    s.wait_for_grant(self.t, 51, 'cs')
                expected = [(parent_path, 1135, 5)]
                if slow == 'selector':
                    expected.append((selector_path, 1137, 3))
                self.assertEqual(late_reads, expected)
                self.assertEqual(artifact_reads, [0, 1130])

    def test_admission_deadline_interrupts_trickling_http_response(self):
        # Exercise the real urllib read in an isolated client. The server keeps
        # the connection active until the deadline closes it.
        code = '''
import os, signal, time, urllib.error, urllib.request
from unittest.mock import patch
from scripts import coverage_standby as s
endpoint = os.environ['CI_TEST_ENDPOINT']
s.API = endpoint
previous_handler = signal.getsignal(signal.SIGALRM)
try:
    target = os.environ['CI_TEST_TARGET']
    deadline = time.monotonic() + 2
    if target == 'worker':
        s.read_worker('worker', s.one, '/slow', deadline=deadline)
    elif target.startswith('dispatch'):
        with patch.object(s, 'parent_meta'):
            s.dispatch({}, lambda _retry: (s.capacity.LABEL, time.monotonic() + 10), 'a' * 40,
                       deadline, remember=lambda *_args: None)
    else:
        with s.admission_window(deadline=deadline):
            if target == 'api':
                s.find_dispatched_worker({}, 'cs', '2026-01-01T00:00:00Z',
                                         dict(candidates=None, retry_until={}, identities={}, deferred=set(),
                                              consecutive_5xx=0))
            elif target == 'error':
                s.required_admission_read(s.one, '/slow')
            else:
                listing = {'artifacts': [{'id': 7, 'name': 'grant', 'expired': False, 'size_in_bytes': 1}]}
                redirect = urllib.error.HTTPError('/artifacts/7/zip', 302, 'redirect',
                                                  {'Location': 'https://example.invalid/signed'}, None)
                open_local = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
                with patch.object(s, 'one', return_value=listing), patch.object(s, 'api', side_effect=redirect), \\
                     patch.object(s.urllib.request, 'urlopen', side_effect=lambda _url, timeout: open_local(endpoint + '/signed', timeout=timeout)):
                    s.artifact(42, 'grant', 'grant.json')
except (s.AdmissionDeadlineExceeded, TimeoutError) as error:
    assert isinstance(error, TimeoutError if target == 'worker' else s.AdmissionDeadlineExceeded)
    assert signal.getsignal(signal.SIGALRM) == previous_handler
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
    print('deadline exceeded')
else:
    raise SystemExit('slow response unexpectedly completed')
'''
        for target in ('api', 'error', 'artifact', 'worker', 'dispatch-error', 'dispatch-response'):
            with self.subTest(target=target):
                started, stopped, disconnected = threading.Event(), threading.Event(), threading.Event()
                requests = []

                class Fixture(BaseHTTPRequestHandler):
                    def log_message(self, *args):
                        pass

                    def do_GET(self):
                        requests.append(self.command)
                        self.send_response(403 if target in ('error', 'dispatch-error') else 200)
                        self.send_header('Content-Length', '1000000')
                        self.end_headers()
                        started.set()
                        try:
                            while not stopped.wait(0.05):
                                self.wfile.write(b' ')
                                self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            disconnected.set()

                    do_POST = do_GET

                server = ThreadingHTTPServer(('127.0.0.1', 0), Fixture)
                server.daemon_threads = True
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                env = dict(os.environ, ACTIONS_TOKEN='test-only', CI_TEST_TARGET=target,
                           CI_TEST_ENDPOINT=f'http://127.0.0.1:{server.server_port}',
                           NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost')
                process = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=True, env=env)
                try:
                    self.assertTrue(started.wait(10), 'client did not reach the response body')
                    output, error = process.communicate(timeout=8)
                    self.assertEqual(process.returncode, 0, error)
                    self.assertIn('deadline exceeded', output)
                    self.assertTrue(disconnected.wait(5), 'deadline must release the connection')
                    if target.startswith('dispatch'):
                        self.assertEqual(requests, ['POST'], 'an ambiguous dispatch must not be repeated')
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.communicate()
                    stopped.set()
                    server.shutdown()
                    server.server_close()
                    thread.join()

    def test_http_deadline_does_not_overwrite_an_existing_timer(self):
        code = '''
import signal
from scripts import coverage_standby as s
def existing(_signum, _frame):
    pass
signal.signal(signal.SIGALRM, existing)
signal.setitimer(signal.ITIMER_REAL, 30)
try:
    try:
        with s.http_deadline():
            raise AssertionError('an existing timer was overwritten')
    except RuntimeError as error:
        assert 'another SIGALRM timer is active' in str(error)
    assert signal.getsignal(signal.SIGALRM) is existing
    assert signal.getitimer(signal.ITIMER_REAL)[0] > 0
finally:
    signal.setitimer(signal.ITIMER_REAL, 0)
'''
        subprocess.run([sys.executable, '-c', code], check=True, timeout=5)

    def test_nested_admission_window_restores_the_outer_deadline(self):
        with patch.object(s.time, 'monotonic', return_value=10), s.admission_window(deadline=100, ticket=self.t) as outer:
            outer.backoff = 7
            with self.assertRaisesRegex(ValueError, 'expected'), s.admission_window(deadline=20) as inner:
                self.assertIs(inner, outer)
                self.assertEqual(s.admission_remaining(), 10)
                raise ValueError('expected')
            self.assertEqual(s.admission_remaining(), 90)
            self.assertEqual(outer.backoff, 7)

    def test_worker_read_cannot_sleep_past_an_outer_admission_deadline(self):
        limited = urllib.error.HTTPError('/actions', 429, 'limited', {'Retry-After': '60'}, None)
        with patch.object(s.time, 'monotonic', return_value=0), patch.object(s.time, 'sleep') as sleep, \
             s.admission_window(deadline=10):
            with self.assertRaisesRegex(s.WorkerReadThrottled, 'cooldown .* exceeds'):
                s.read_worker('worker', Mock(side_effect=limited), deadline=100)
        sleep.assert_not_called()

    def test_worker_read_rejects_success_after_its_recovery_deadline(self):
        now, attempts = 0, 0

        def read():
            nonlocal now, attempts
            attempts += 1
            if attempts == 1:
                raise OSError('connection reset')
            now = 91
            return 'too late'

        def sleep(seconds):
            nonlocal now
            now += seconds

        with patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
            with self.assertRaisesRegex(TimeoutError, 'worker: phase deadline exceeded'):
                s.read_worker('worker', read, deadline=1000)
        self.assertEqual(attempts, 2)

    def test_final_parent_validation_rechecks_selector_after_throttle(self):
        now = 0
        selector_reads = []

        def sleep(seconds):
            nonlocal now
            now += seconds

        def run(run_id):
            self.assertEqual(run_id, self.t['parent'])
            if selector_reads == [0] and now == 0:
                raise urllib.error.HTTPError('/actions/runs/42', 429, 'throttled', {'Retry-After': '60'}, None)
            return self.p

        def jobs(path):
            self.assertEqual(path, '/actions/runs/42/attempts/1/jobs?per_page=100&page=1')
            selector_reads.append(now)
            job = self.selector() if now == 0 else self.selector(status='completed', conclusion='failure')
            return {'jobs': [job]}

        with patch.object(s, 'run', side_effect=run), patch.object(s, 'one', side_effect=jobs), \
             patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep), \
             s.admission_window():
            with self.assertRaisesRegex(ValueError, 'still not active'):
                s.parent_meta(self.t, require_selector=True)
            self.assertEqual(selector_reads[:2], [0, 60])

    def test_late_artifact_redirect_cannot_start_a_signed_download(self):
        now = 0
        name = 'coverage-admit-51'

        def zip_redirect(path):
            nonlocal now
            self.assertEqual(path, '/actions/artifacts/7/zip')
            now = 10
            raise urllib.error.HTTPError(path, 302, 'Found', {'Location': 'https://example.invalid/signed'}, None)

        listing = {'artifacts': [{'id': 7, 'name': name, 'expired': False, 'size_in_bytes': 512}]}
        with patch.object(s, 'WORKER_ADMISSION_SECONDS', 10), patch.object(s.time, 'monotonic', side_effect=lambda: now), \
             patch.object(s, 'one', return_value=listing), patch.object(s, 'api', side_effect=zip_redirect), \
             patch.object(s.urllib.request, 'urlopen') as download, s.admission_window():
            with self.assertRaisesRegex(s.AdmissionDeadlineExceeded, 'no PR code executed'):
                s.artifact(42, name, 'grant.json')
            download.assert_not_called()

    def test_grant_does_not_reset_the_deadline_for_final_authorization(self):
        env = dict(TICKET=json.dumps(self.t), GROUP='0', HEAD=self.sha, SOURCE=self.src, POOL='cs',
                   GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_ID='51')
        now = 0

        def grant(*_args):
            nonlocal now
            now = 9

        def proof(*_args):
            nonlocal now
            self.assertEqual(now, 9)
            now = 11
            return {'schema': 2, 'allowed': 'true'}

        with patch.dict(os.environ, env), patch.object(s, 'WORKER_ADMISSION_SECONDS', 10), \
             patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s, 'wait_for_grant', side_effect=grant), \
             patch.object(s, 'artifact', side_effect=proof) as read, patch.object(s, 'one') as live_pr, \
             patch.object(s, 'parent_meta') as final_selector:
            with self.assertRaisesRegex(s.AdmissionDeadlineExceeded, 'no PR code executed'):
                s.admit()
            read.assert_called_once_with(42, s.proof_name(self.t), 'real-pr-authorization.json')
            live_pr.assert_not_called()
            final_selector.assert_not_called()

    def test_admission_artifact_retries_transient_reads_and_checks_parent(self):
        for code in (404, 408, 503):
            with self.subTest(code=code), patch.object(s, 'parent_meta') as parent, \
                 patch.object(s.time, 'sleep') as sleep, patch.object(s, 'artifact', side_effect=[
                    urllib.error.HTTPError('https://api.github.com', code, 'temporary', None, None),
                    self.grant,
                 ]) as read:
                self.assertEqual(s.admission_artifact(self.t, 'coverage-admit-51', 'grant.json'), self.grant)
                parent.assert_called_once_with(self.t)
                sleep.assert_called_once_with(s.PARENT_POLL_SECONDS)
                self.assertEqual([call.args for call in read.call_args_list], [(42, 'coverage-admit-51', 'grant.json')] * 2)

    def test_admission_artifact_read_is_bounded_and_does_not_retry_invalid_payload(self):
        for error, reads, pattern in (
            (urllib.error.HTTPError('https://api.github.com', 404, 'absent', None, None),
             s.ADMISSION_ARTIFACT_POLLS, 'no PR code executed'),
            (urllib.error.HTTPError('https://api.github.com', 429, 'rate limit', {'Retry-After': '60'}, None),
             1, 'no PR code executed'),
            (urllib.error.HTTPError('https://api.github.com', 403, 'forbidden', None, None), 1, '403'),
            (ValueError('invalid control artifact payload'), 1, 'invalid control artifact payload'),
        ):
            with self.subTest(error=error), patch.object(s, 'parent_meta') as parent, \
                 patch.object(s.time, 'sleep') as sleep, patch.object(s, 'artifact', side_effect=error) as read:
                with self.assertRaisesRegex((ValueError, urllib.error.HTTPError), pattern):
                    s.admission_artifact(self.t, 'coverage-admit-51', 'grant.json')
                self.assertEqual(read.call_count, reads)
                self.assertEqual(parent.call_count, reads - 1)
                self.assertEqual(sleep.call_count, reads - 1)

    def test_revoke_only_the_worker_owned_by_the_selector(self):
        for scenario in ('active', 'completed', 'wrong_child', 'wrong_attempt', 'wrong_revision', 'wrong_nonce',
                         'wrong_worker', 'unexpected_status'):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                local_grant = json.loads(json.dumps(self.grant))
                metadata = dict(self.worker)
                if scenario == 'completed':
                    metadata['status'] = 'completed'
                elif scenario == 'wrong_child':
                    local_grant['child'] = 52
                elif scenario == 'wrong_attempt':
                    local_grant['ticket']['attempt'] = 2
                elif scenario == 'wrong_revision':
                    metadata['head_sha'] = 'c'*40
                elif scenario == 'wrong_nonce':
                    local_grant['nonce'] = 'wrong'
                elif scenario == 'wrong_worker':
                    metadata['display_title'] = 'unrelated worker'
                elif scenario == 'unexpected_status':
                    metadata['status'] = 'unknown'
                Path(tmp, 'grant.json').write_text(json.dumps(local_grant))
                with patch.dict(os.environ, {**self.selector_env, 'RUNNER_TEMP':tmp}), \
                     patch.object(s, 'run', return_value=metadata), patch.object(s, 'api') as api:
                    if scenario in ('active', 'completed'):
                        s.revoke()
                        if scenario == 'active':
                            api.assert_called_once_with('/actions/runs/51/cancel', {})
                        else:
                            api.assert_not_called()
                    else:
                        with self.assertRaises(ValueError):
                            s.revoke()
                        api.assert_not_called()

    def test_admitted_worker_is_cancelled_when_selector_fails(self):
        proof = dict(allowed='true', verified_membership_http_status=204, pr_number='32922',
                     author='dev', head_repository=self.src, head_sha=self.sha)
        pr = dict(number=32922, user={'login':'dev'}, state='open', draft=False,
                  head={'repo':{'full_name':self.src, 'archived':False}, 'sha':self.sha},
                  base={'repo':{'full_name':s.REPO}, 'ref':'main'}, labels=[{'name':'kind/test-ci'}])
        common = dict(GITHUB_RUN_ATTEMPT='1', GROUP='0', PR='32922', HEAD=self.sha, SOURCE=self.src)
        worker_env = dict(common, GITHUB_RUN_ID='51', TICKET=json.dumps(self.t), POOL='cs')

        def read_run(run_id):
            return self.p if run_id == 42 else self.worker

        def read_metadata(path):
            return pr if path.startswith('/pulls/') else {'jobs':[self.selector()]}

        with tempfile.TemporaryDirectory() as tmp, patch.object(s, 'run', side_effect=read_run), \
             patch.object(s, 'one', side_effect=read_metadata), \
             patch.object(s, 'artifact', side_effect=[self.grant,proof]), patch.object(s, 'api') as api:
            Path(tmp, 'grant.json').write_text(json.dumps(self.grant))
            with patch.dict(os.environ, worker_env):
                s.admit()
            with patch.dict(os.environ, {**self.selector_env, 'RUNNER_TEMP':tmp}):
                s.revoke()
            api.assert_called_once_with('/actions/runs/51/cancel', {})

    def test_revoke_retries_transient_errors_and_handles_completion_race(self):
        for status in (500, 409):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                Path(tmp, 'grant.json').write_text(json.dumps(self.grant))
                error = urllib.error.HTTPError('https://api.github.com', status, 'injected', None, None)
                metadata = [self.worker, dict(self.worker, status='completed')] if status == 409 else [self.worker] * 2
                responses = [error] if status == 409 else [error, ({}, 0)]
                with patch.dict(os.environ, {**self.selector_env, 'RUNNER_TEMP':tmp}), \
                     patch.object(s, 'run', side_effect=metadata), patch.object(s, 'api', side_effect=responses) as api, \
                     patch.object(s.time, 'sleep') as sleep:
                    s.revoke()
                    self.assertEqual(api.call_count, len(responses))
                    sleep.assert_called_once_with(2)

    def test_revoke_waits_for_cooldown_and_revalidates_before_retry(self):
        for scenario, code, cooldown, after, failure in (
            ('active', 429, 25, self.worker, None),
            ('completed', 403, 25, dict(self.worker, status='completed'), None),
            ('rerun', 429, 25, dict(self.worker, run_attempt=2), (ValueError, 'dedicated worker identity mismatch')),
            ('outside budget', 429, 91, self.worker, (urllib.error.HTTPError, '429')),
        ):
            now = 0
            reads, posts = [], []
            headers = {'Retry-After': str(cooldown)} if code == 429 else {
                'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(1000 + cooldown),
            }

            def run(run_id):
                reads.append((run_id, now))
                return self.worker if now == 0 else after

            def cancel(path, data):
                self.assertEqual((path, data), ('/actions/runs/51/cancel', {}))
                posts.append(now)
                if now == 0:
                    raise urllib.error.HTTPError(path, code, 'throttled', headers, None)
                return {}, now

            def sleep(seconds):
                nonlocal now
                now += seconds

            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp, \
                 patch.dict(os.environ, {**self.selector_env, 'RUNNER_TEMP': tmp}), \
                 patch.object(s, 'run', side_effect=run), patch.object(s, 'api', side_effect=cancel), \
                 patch.object(s.time, 'time', side_effect=lambda: 1000 + now), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                Path(tmp, 'grant.json').write_text(json.dumps(self.grant))
                if failure is None:
                    s.revoke()
                else:
                    with self.assertRaisesRegex(*failure):
                        s.revoke()
            expected_reads = [0] if scenario == 'outside budget' else [0, 25]
            self.assertEqual(reads, [(51, t) for t in expected_reads])
            self.assertEqual(posts, [0, 25] if scenario == 'active' else [0])
            self.assertEqual(now, expected_reads[-1])

    def test_revoke_retries_lookup_and_surfaces_cancellation_failure(self):
        for scenario in ('lookup_transient', 'cancel_denied', 'cancel_exhausted'):
            error_code = 403 if scenario == 'cancel_denied' else 500
            error = urllib.error.HTTPError('https://api.github.com', error_code, 'injected', None, None)
            metadata = [error, self.worker] if scenario == 'lookup_transient' else [self.worker] * 4
            response = None if scenario == 'lookup_transient' else error
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                Path(tmp, 'grant.json').write_text(json.dumps(self.grant))
                with patch.dict(os.environ, {**self.selector_env, 'RUNNER_TEMP':tmp}), \
                     patch.object(s, 'run', side_effect=metadata), patch.object(s, 'api', side_effect=response) as api, \
                     patch.object(s.time, 'sleep') as sleep:
                    if scenario == 'lookup_transient':
                        s.revoke()
                        api.assert_called_once_with('/actions/runs/51/cancel', {})
                        sleep.assert_called_once_with(s.PARENT_POLL_SECONDS)
                    else:
                        with self.assertRaises(urllib.error.HTTPError):
                            s.revoke()
                        self.assertEqual(api.call_count, 1 if scenario == 'cancel_denied' else 3)
                        self.assertEqual(sleep.call_count, 0 if scenario == 'cancel_denied' else 3)


    def test_receipt_base_is_pinned_for_both_pools_and_retry(self):
        self.assertEqual(s.RECEIPT_BASE_REFS, {"main", RELEASE_BASE})
        for attempt, pool, site in ((1, "cs", None), (2, "cs", "ruh"), (2, "idc", None)):
            t = dict(self.t, attempt=attempt, group=attempt-1, title_version=2)
            if site:
                t["site"] = site
            grant = dict(child=51, ticket=t, pool=pool, nonce="test-nonce")
            child = dict(id=51, repository={"full_name": s.REPO}, run_attempt=1,
                         path=".github/workflows/"+s.WORKER, event="workflow_dispatch",
                         head_branch=s.WORKER_REF, head_sha=t["revision"], display_title=s.short_title(t))
            marker = dict(run_id=51, run_attempt=1, status="completed", conclusion="skipped",
                          name=s.title(t, pool)+s.IDENTITY_SUFFIX)
            env = dict(TICKET=json.dumps(t), GROUP=str(t["group"]), HEAD=self.sha, SOURCE=self.src,
                       POOL=pool, GITHUB_RUN_ATTEMPT="1", GITHUB_RUN_ID="51")
            if site:
                env["RUNNER_NAME"] = f"cs-{site}-nc-n0-pr-v1-abc-runner-def"
            for schema, authorized, live, member, labels, draft, expected in (
                    (2, RELEASE_BASE, RELEASE_BASE, 204, ["kind/refactor"], False, True),
                    (2, RELEASE_BASE, RELEASE_BASE, 204, [], True, True),
                    (2, RELEASE_BASE, RELEASE_BASE, 404, ["kind/test-ci"], False, False),
                    (2, "main", "main", 204, [], False, True),
                    (2, "main", "main", 204, [], True, True),
                    (2, "main", "main", 404, ["kind/test-ci"], True, False),
                    (2, "4.2-dev", "main", 204, [], True, False),
                    (2, "main", "4.2-dev", 204, [], True, False),
                    (2, "4.1-dev", "4.1-dev", 204, [], True, False),
                    (2, None, "main", 204, [], True, False),
                    (1, None, "main", 204, ["kind/test-ci"], False, True),
                    (1, None, "main", 204, ["kind/test-ci"], True, False),
                    (1, None, "main", 204, [], False, False),
                    (1, None, RELEASE_BASE, 204, ["kind/test-ci"], False, False),
                    (1, RELEASE_BASE, RELEASE_BASE, 204, ["kind/test-ci"], False, False)):
                proof = dict(schema=schema, allowed="true", verified_membership_http_status=member, pr_number="32922",
                             author="dev", head_repository=self.src, head_sha=self.sha)
                if authorized is not None:
                    proof["base_ref"] = authorized
                pr = dict(number=32922, user={"login": "dev"},
                          head={"repo": {"full_name": self.src, "archived": False}, "sha": self.sha},
                          state="open", draft=draft, base={"repo": {"full_name": s.REPO}, "ref": live},
                          labels=[{"name": label} for label in labels])
                def read_run(run_id):
                    return {42: dict(self.p, run_attempt=attempt, status="queued"), 51: child}[run_id]
                def read(path):
                    selector = self.selector(group=t["group"], run_attempt=attempt,
                                             name=f"Matrixone UT Coverage execution / Route Coverage group {t['group']} / {s.short_title(t)}")
                    return {f"/actions/runs/42/attempts/{attempt}/jobs?per_page=100&page=1": {"jobs": [selector]},
                            "/actions/runs/51/attempts/1/jobs?per_page=100": {"total_count": 1, "jobs": [marker]},
                            "/pulls/32922": pr}[path]
                with self.subTest(attempt=attempt, pool=pool, site=site, schema=schema, authorized=authorized,
                                  live=live, member=member, labels=labels, draft=draft), \
                     patch.dict(os.environ, env), patch.object(s, "run", side_effect=read_run), \
                     patch.object(s, "one", side_effect=read), \
                     patch.object(s, "artifact", side_effect=[grant, proof]) as artifact:
                    if expected:
                        s.admit()
                    else:
                        with self.assertRaisesRegex(ValueError, "PR no longer matches authorization"):
                            s.admit()
                    self.assertEqual(artifact.call_args.args[1], s.proof_name(t))


class Queue(IsolatedActionsTestCase):
    def setUp(self):
        super().setUp()
        self.active = {"status": "in_progress", "runner_id": 1,
                       "runner_name": "cs-jed-nc-n1-pr-v1-abc-runner-def"}

    def test_moving_ref_reconciles_only_verified_ungranted_child(self):
        for pools in (('cs', 'cs'), ('idc', 'cs'), ('cs', 'idc')):
            routes = iter(pools)
            t = dict(parent=1, attempt=1, group=0, head='a'*40)
            rev1, rev2 = 'b'*40, 'c'*40
            events, dispatched = [], []
            def post(path, data):
                if path.endswith('/cancel'):
                    events.append('cancel')
                    self.assertEqual(path, '/actions/runs/101/cancel')
                    return {}, 0
                self.assertEqual(data["inputs"]["pool"], pools[len(dispatched)])
                dispatched.append(json.loads(data['inputs']['ticket']))
                events.append('dispatch')
                return {'workflow_run_id': 100 + len(dispatched)}, 0
            def metadata(r):
                stopped = 'cancel' in events and r == 101
                if stopped:
                    events.append('confirmed')
                return dict(id=r, repository={'full_name':s.REPO},run_attempt=1,
                    path='.github/workflows/'+s.WORKER,event='workflow_dispatch',
                    head_branch=s.WORKER_REF,head_sha=rev2,
                    display_title=s.title(dispatched[r-101],pools[r-101]),
                    status='completed' if stopped else 'queued')
            with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'RUNNER_TEMP': tmp}), \
                 patch.object(s,'parent_meta'), patch.object(s,'api',side_effect=post), \
                 patch.object(s,'one',side_effect=[{'object':{'sha':x}} for x in (rev1,rev2)]), \
                 patch.object(s,'run',side_effect=metadata), patch.object(s,'observe',return_value=None) as observe:
                r, nonce, actual_pool, job, _ = s.reserve(t, lambda _: (s.POOLS[next(routes)], float("inf")), float("inf"))
                self.assertEqual((actual_pool, t["revision"]), (pools[1], rev2))
            self.assertEqual(events, ['dispatch','cancel','confirmed','dispatch'])
            self.assertEqual((r,s.digest(nonce)),(102,dispatched[1]['key']))
            self.assertNotEqual(dispatched[0]['key'],dispatched[1]['key'])
            observe.assert_called_once_with(102, t, pools[1], jobs=ANY)
            self.assertIsNone(job)

    def test_revision_retry_fails_closed(self):
        t = dict(parent=1, attempt=1, group=0, head='a'*40)
        for error, count in [(ValueError('identity mismatch'),0),
                             (s.DispatchRevisionChanged(101,'c'*40,'idc'),1)]:
            now = [0]
            with patch.object(s,'one',return_value={'object':{'sha':'b'*40}}), \
                 patch.object(s,'parent_meta'), patch.object(s,'dispatch',side_effect=error) as send, \
                 patch.object(s,'child_meta',return_value={'status':'queued'}), \
                 patch.object(s,'api') as post, patch.object(s.time,'monotonic',side_effect=lambda: now[0]), \
                 patch.object(s.time,'sleep',side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                with self.assertRaises(ValueError):
                    s.reserve(t, lambda _: (s.capacity.SHANGHAI, float('inf')), float('inf'))
                self.assertEqual((send.call_count,post.call_count),(1,count))

    def test_first_pool_requires_exact_label_and_assigned_runner_prefix(self):
        pool = "cs-mnl2-nc-n2-pr-v1"
        ticket = {"group": 0, "scale_set": pool}
        name = "Coverage reservation CS group 0"
        row = dict(self.active, labels=[pool], runner_name=pool + "-abc-runner-def",
                   name=name, run_id=12, run_attempt=1)
        with patch.object(s, "api", return_value=({"total_count": 1, "jobs": [row]}, 2)):
            self.assertEqual(s.observe(12, ticket, "cs"), row)
        for wrong in (dict(row, labels=[s.POOLS["cs"]]),
                      dict(row, status="queued", runner_name="cs-mnl2-nc-n0-pr-v1-abc-runner-def"),
                      dict(row, runner_id=True), dict(row, run_attempt=2)):
            with patch.object(s, "api", return_value=({"total_count": 1, "jobs": [wrong]}, 2)):
                with self.assertRaisesRegex(ValueError, "outside requested CS pool|wrong worker label|runner ID|job identity"):
                    s.observe(12, ticket, "cs")
        for invalid in ("ubuntu-latest", [], 5):
            with self.assertRaisesRegex(ValueError, "invalid exact CS pool"):
                s.worker_labels("cs", scale_set=invalid)

    def test_exact_observation_leaves_missing_assignment_fields_to_the_probe(self):
        pool = "cs-mnl2-nc-n2-pr-v1"
        ticket = {"group": 0, "scale_set": pool}
        row = dict(self.active, labels=[pool], runner_name=pool + "-abc-runner-def",
                   name="Coverage reservation CS group 0", run_id=12, run_attempt=1)
        for change in ({"runner_id": 0}, {"runner_name": None}, {"labels": []}):
            with self.subTest(change=change):
                observed = dict(row, **change)
                with patch.object(s, "api", return_value=({"total_count": 1, "jobs": [observed]}, 2)):
                    job = s.observe(12, ticket, "cs")
                self.assertEqual(job, observed if observed["labels"] else None)
                self.assertFalse(job and s.assigned(job, "cs"))

    def test_exact_observation_can_defer_an_unavailable_job_read(self):
        ticket = {"group": 0, "scale_set": "cs-mnl2-nc-n2-pr-v1"}
        path = "/actions/runs/12/attempts/1/jobs?per_page=100"
        for code, headers, can_defer in ((404, {}, True), (503, {}, True),
                                         (403, {}, False), (429, {}, False), (503, {"Retry-After": "60"}, False)):
            error = urllib.error.HTTPError(path, code, "injected", headers, None)
            with self.subTest(code=code, headers=headers), patch.object(s, "api", side_effect=error):
                if can_defer:
                    self.assertIsNone(s.observe(12, ticket, "cs"))
                else:
                    with self.assertRaises(urllib.error.HTTPError):
                        s.observe(12, ticket, "cs")

    def test_withdrawal_waits_for_cancellation_after_a_read_failure(self):
        path = "/actions/runs/111"
        unavailable = urllib.error.HTTPError(path, 503, "not available", None, None)
        snapshots = [unavailable, {"status": "queued"}, {"status": "completed", "conclusion": "cancelled"}]
        with patch.object(s, "api") as post, patch.object(s, "child_meta", side_effect=snapshots) as read, \
             patch.object(s.time, "sleep") as sleep:
            s.withdraw(111, {}, "cs", "b"*40, deadline=s.time.monotonic() + 60)
        post.assert_called_once_with(path + "/cancel", {})
        self.assertEqual([call.args[0] for call in read.call_args_list], [111] * 3)
        self.assertEqual(sleep.call_count, 2)

    def test_targeted_placement_requires_both_labels_and_the_matching_site(self):
        ticket = {"group": 0, "site": "ruh"}
        row = dict(self.active, name="cs / Coverage reservation CS group 0", run_id=12, run_attempt=1,
                   labels=["cs-ruh-node-cache-all", s.POOLS["cs"]])
        for changes, match in (
                (dict(runner_name="cs-ruh-nc-n0-pr-v1-abc-runner-def"), True),
                ({}, False),
                (dict(labels=[s.POOLS["cs"]]), False)):
            worker = dict(row, **changes)
            with self.subTest(changes=changes), patch.object(s, "api", return_value=(
                    {"total_count": 1, "jobs": [worker]}, 2)):
                if match:
                    self.assertEqual(s.observe(12, ticket, "cs"), worker)
                else:
                    with self.assertRaisesRegex(ValueError, "outside requested CS site|wrong worker label"):
                        s.observe(12, ticket, "cs")
        with self.assertRaisesRegex(ValueError, "invalid CS site"):
            s.worker_labels("cs", "other")

    def test_empty_dispatch_response_reconciles_on_same_worker_ref_without_second_post(self):
        t = dict(parent=1, attempt=1, group=1, head='a'*40, key='b'*64)
        remember = Mock()
        with patch.object(s, 'WORKER_REF', 'staging'), patch.object(s, 'parent_meta'), \
             patch.object(s, 'child_meta'), patch.object(s, 'api', return_value=({},0)) as post, \
             patch.object(s, 'observe', return_value=None), \
             patch.object(s, 'one', return_value={'workflow_runs':[{'id':123,'display_title':s.title(t,'cs')}]}) as get:
            selected = s.dispatch(t, lambda _: (s.capacity.LABEL, float('inf')), 'c'*40, float('inf'), remember=remember)
            self.assertEqual(selected, (123, "cs", None, ANY))
            remember.assert_called_once_with(123, "cs")
            self.assertEqual(post.call_count,1)
            self.assertEqual(post.call_args.args[1]['ref'],'staging')
            self.assertIn('branch=staging',get.call_args.args[0])

    def test_proof_is_specific_to_retry_group_and_attempt(self):
        t = dict(parent=42, group=1, attempt=1)
        self.assertEqual(s.proof_name(t), "real-pr-snapshot-42-attempt-1")
        self.assertEqual(s.proof_name(dict(t,attempt=2)), "real-pr-retry-42-attempt-2-group-1")

    def test_live_old_grant_blocks_only_its_group(self):
        t = dict(parent=42,group=0,attempt=2,head='a'*40)
        old = dict(id=81, run_attempt=1, display_title=s.title(dict(t,attempt=1,key='a'*64), 'cs'),
                   path='.github/workflows/'+s.WORKER, event='workflow_dispatch',
                   repository={'full_name':s.REPO},head_branch=s.WORKER_REF,status='in_progress')
        def read(path):
            if path == '/actions/runs/81/attempts/1':
                return old
            self.assertEqual(path, '/actions/runs/42/artifacts?per_page=100&page=1')
            return {'artifacts': [{'name': 'coverage-admit-81'}]}

        with patch.object(s, 'one', side_effect=read), \
             patch.object(s, 'run', return_value=dict(old, run_attempt=2, status='completed')) as latest:
            with self.assertRaisesRegex(ValueError,'still active'):
                s.require_previous_grants_terminal(t)
            s.require_previous_grants_terminal(dict(t,group=1))
            old['status'] = 'completed'
            s.require_previous_grants_terminal(t)
            latest.assert_not_called()

            old['run_attempt'] = 2
            with self.assertRaisesRegex(ValueError, 'unrecognized previous grant'):
                s.require_previous_grants_terminal(t)

    def test_previous_short_title_grant_retries_transient_metadata(self):
        t = dict(parent=42, group=0, attempt=2, head='a'*40)
        title = s.title(dict(t, attempt=1, key='a'*64), 'cs')
        old = dict(id=81, run_attempt=1, display_title='GROUP0', path='.github/workflows/'+s.WORKER,
                   event='workflow_dispatch', repository={'full_name':s.REPO}, head_branch=s.WORKER_REF,
                   status='completed')
        marker = dict(name=title+s.IDENTITY_SUFFIX, run_id=81, run_attempt=1,
                      status='completed', conclusion='skipped')
        jobs = '/actions/runs/81/attempts/1/jobs?per_page=100'

        def http(code):
            return urllib.error.HTTPError(jobs, code, 'unavailable', None, None)

        for name, recovery, failure, polls, expected_error in (
            ('404 recovers at 40s', 40, '404', s.PARENT_POLLS, None),
            ('identity indexes at 60s', 60, 'unindexed', s.PARENT_POLLS, None),
            ('503 then ready', 5, '503', 2, None),
            ('persistent 404', None, '404', 2, (TimeoutError, 'previous grant.*retry budget')),
            ('permission denied', None, '403', 2, (urllib.error.HTTPError, '403')),
            ('wrong attempt', None, 'wrong attempt', 2, (ValueError, 'invalid worker identity marker')),
        ):
            now = 0
            reads = []

            def sleep_for(seconds):
                nonlocal now
                now += seconds

            def one(path):
                if '/artifacts?' in path:
                    return {'artifacts': [{'name': 'coverage-admit-81'}]}
                if path == '/actions/runs/81/attempts/1':
                    return old
                self.assertEqual(path, jobs)
                reads.append(now)
                if recovery is not None and now >= recovery:
                    result = [marker]
                elif failure == 'unindexed':
                    result = []
                elif failure == 'wrong attempt':
                    result = [dict(marker, run_attempt=2)]
                else:
                    raise http(int(failure))
                return {'jobs': result, 'total_count': len(result)}

            with self.subTest(name=name), patch.object(s, 'one', side_effect=one) as read, \
                 patch.object(s, 'run', return_value=dict(old, run_attempt=2)), patch.object(s, 'PARENT_POLLS', polls), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), \
                 patch.object(s.time, 'sleep', side_effect=sleep_for) as sleep:
                if expected_error is None:
                    s.require_previous_grants_terminal(t)
                else:
                    with self.assertRaisesRegex(*expected_error):
                        s.require_previous_grants_terminal(t)
                self.assertEqual([c.args[0] for c in read.call_args_list], [
                    '/actions/runs/42/artifacts?per_page=100&page=1',
                    *['/actions/runs/81/attempts/1', jobs] * len(reads),
                ])
                self.assertEqual(len(sleep.call_args_list), len(reads) - 1)
                if recovery is not None:
                    self.assertGreaterEqual(reads[-1], recovery)
                    self.assertLess(reads[-1], polls * s.PARENT_POLL_SECONDS)

    def test_failed_only_job_boundary(self):
        from pathlib import Path
        workflows = Path(__file__).resolve().parents[1] / '.github/workflows'
        selector = (workflows / 'coverage-queue-handoff.yaml').read_text()
        collector = (workflows / 'coverage-merge.yaml').read_text()
        for name in (s.RESERVE_STEP, s.GRANT_STEP, s.WAIT_STEP, s.REVOKE_STEP):
            self.assertEqual(selector.count(f'name: {name}\n'), 1)
        self.assertLess(selector.index('scripts.coverage_standby choose'), selector.index('scripts.coverage_standby wait'))
        revoke = selector.split(f'name: {s.REVOKE_STEP}\n')[1]
        self.assertIn("always() && steps.wait.outcome != 'success'", revoke)
        self.assertIn("steps.select.outputs.child != '' || steps.select.outcome == 'failure'", revoke)
        self.assertIn('timeout-minutes: 2', revoke)
        self.assertIn('scripts.coverage_standby revoke', revoke)
        self.assertIn('real-pr-retry-', selector)
        self.assertNotIn('scripts.coverage_standby wait', collector)
        for group in (0, 1):
            child = '${{ steps.ut_workers.outputs.group%d }}' % group
            for artifact in (f'ut-coverage-skips-group-{group}-', f'ut-coverage-group-{group}-generation-'):
                self.assertIn(f'run-id: {child}\n          name: {artifact}{child}-1', collector)
        self.assertLess(s.CAPACITY_RECHECK_SECONDS, s.SELECTOR_RESERVATION_SECONDS)




class QueueRecovery(IsolatedActionsTestCase):
    primary = "cs-mty-nc-n1-pr-v1"
    alternate = "cs-ruh-nc-n0-pr-v1"

    def run_case(self, initial, *, offers=(), assignments=(), snapshot_delay=0, retry_after=None, job_state=None,
                 cancel_errors=(), cancel_delay=0, dispatch_error=None, winner=52, error=None, cleanup=False,
                 group=1, sibling_steps=(), placement_time="1000", attempt=1, ref_cooldown=0, parent_ends_at=None,
                 parent_cooldowns=()):
        now = 1000
        next_request = 0
        parent_cooldown = 0
        parent_cooldowns = iter(parent_cooldowns)
        rejected_payload = None
        events, children, cancellations = [], {}, {}
        offers = iter(offers)
        cancel_errors = iter(cancel_errors)
        sibling_steps = iter(sibling_steps)
        assignments = dict(assignments)
        parent = dict(id=42, run_attempt=attempt, repository={"full_name": s.REPO}, path=s.ENTRY,
                      event="pull_request_target", head_repository={"full_name": "fork/matrixone"},
                      head_sha="a" * 40, status="in_progress", conclusion=None)

        def sleep(seconds):
            nonlocal now
            now += seconds

        def request(path, data=None, cache=None):
            nonlocal next_request, rejected_payload, ref_cooldown, parent_cooldown
            self.assertGreaterEqual(now, next_request, "request during GitHub cooldown")
            if path == "/git/ref/heads/main":
                if ref_cooldown:
                    delay, ref_cooldown = ref_cooldown, 0
                    next_request = now + delay
                    raise urllib.error.HTTPError(path, 429, "throttled", {"Retry-After": str(delay)}, None)
                return {"object": {"sha": "b" * 40}}, now
            if path == "/actions/runs/42":
                if parent_cooldown:
                    delay, parent_cooldown = parent_cooldown, 0
                    next_request = now + delay
                    raise urllib.error.HTTPError(path, 429, "throttled", {"Retry-After": str(delay)}, None)
                if parent_ends_at is not None and now >= 1000 + parent_ends_at:
                    return dict(parent, status="completed", conclusion="cancelled"), now
                return parent, now
            if path == "/actions/runs/42/artifacts?per_page=100&page=1":
                events.append(("previous grants",))
                return {"artifacts": []}, now
            if path == f"/actions/runs/42/attempts/{attempt}/jobs?per_page=100&page=1":
                events.append(("sibling",))
                outcome = next(sibling_steps)
                if isinstance(outcome, urllib.error.HTTPError):
                    next_request = now + int((outcome.headers or {}).get("Retry-After", 0))
                    raise outcome
                if outcome == "reserving":
                    steps = [dict(name=s.RESERVE_STEP, status="in_progress", conclusion=None)]
                elif outcome == "reserved":
                    steps = [dict(name=s.RESERVE_STEP, status="completed", conclusion="success")]
                else:
                    steps = [dict(name=s.GRANT_STEP, conclusion=None if outcome == "pending" else outcome)]
                jobs = [] if outcome is None else [dict(name=f"Route Coverage group {1-group} / GROUP{1-group}",
                    run_id=42, run_attempt=attempt, status="in_progress", conclusion=None,
                    steps=steps)]
                return {"jobs": jobs}, now
            if path == f"/actions/workflows/{s.WORKER}/dispatches":
                child = 51 + len(children)
                if child == 52 and dispatch_error is not None and ("dispatch error", child) not in events:
                    events.append(("dispatch error", child))
                    rejected_payload = json.loads(data["inputs"]["ticket"])
                    if isinstance(dispatch_error, urllib.error.HTTPError):
                        next_request = now + int((dispatch_error.headers or {}).get("Retry-After", 0))
                    raise dispatch_error
                ticket = json.loads(data["inputs"]["ticket"])
                if child == 52 and rejected_payload is not None:
                    self.assertEqual({k: v for k, v in ticket.items() if k != "scale_set"},
                                     {k: v for k, v in rejected_payload.items() if k != "scale_set"})
                pool = data["inputs"]["pool"]
                label, = s.worker_labels(pool, scale_set=ticket.get("scale_set"))
                events.append(("dispatch", child, label))
                children[child] = (ticket, pool, label, now)
                return {"workflow_run_id": child}, now
            child = int(path.split("/")[3])
            ticket, pool, label, dispatched_at = children[child]
            if path.endswith("/cancel"):
                if failure := next(cancel_errors, None):
                    code, delay = failure
                    events.append(("rejected", child))
                    next_request = now + delay
                    raise urllib.error.HTTPError(path, code, "injected", {"Retry-After": str(delay)} if delay else {}, None)
                events.append(("cancel", child))
                cancellations[child] = now
                return {}, now
            cancelled = child in cancellations and now - cancellations[child] >= cancel_delay
            elapsed = now - dispatched_at
            assigned = elapsed >= assignments.get(child, float("inf"))
            fields = job_state(child, elapsed) if job_state else {}
            status = (fields or {}).get("status", "in_progress" if assigned else "queued")
            if "/jobs?" in path:
                if retry_after is not None and child == 51:
                    start, cooldown = retry_after
                    if elapsed == start:
                        events.append(("429", child))
                        next_request = now + cooldown
                        raise urllib.error.HTTPError(path, 429, "Too Many Requests", {"Retry-After": str(cooldown)}, None)
                runner = label if label != s.capacity.LABEL else self.alternate
                job = dict(id=child * 10, name=f"Coverage reservation {pool.upper()} group {group}",
                           run_id=child, run_attempt=1, labels=[label], conclusion=None,
                           status="completed" if cancelled else status,
                           runner_id=child if assigned else 0, runner_name=f"{runner}-abc-runner-def" if assigned else "")
                rows = [{**job, **fields}] if fields is not None else []
                return {"jobs": rows, "total_count": len(rows)}, now
            if cancelled or status == "completed":
                events.append(("terminal", child))
            return dict(id=child, repository={"full_name": s.REPO}, run_attempt=1,
                        path=f".github/workflows/{s.WORKER}", event="workflow_dispatch", head_branch="main",
                        head_sha="b" * 40, display_title=s.title(ticket, pool),
                        status="completed" if cancelled else status), now

        def refresh(config, **options):
            nonlocal parent_cooldown
            parent_cooldown = next(parent_cooldowns, 0)
            events.append(("refresh",))
            latest = max(children, default=None)
            held = (children[latest][2],) if latest is not None and ("terminal", latest) not in events else ()
            self.assertEqual(options, {"placement": True, "exclude": held})
            sleep(snapshot_delay)
            return {"pools": [{"pool": label, "slots": 0, "pending": 0, **(offer if isinstance(offer, dict) else {"slots": offer})}
                              for label, offer in next(offers, [])]}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT=str(attempt), GROUP=str(group), HEAD="a" * 40,
                       SOURCE="fork/matrixone", PR="33174", COVERAGE_INITIAL_LABEL=initial,
                       COVERAGE_PLACEMENT_CAPTURED_AT=placement_time, RUNNER_TEMP=tmp, GITHUB_OUTPUT=str(root / "outputs"),
                       GITHUB_ENV=str(root / "env"), COVERAGE_API_RETRY_AT="0")
            with patch.dict(os.environ, env), patch.object(s, "api", side_effect=request), \
                 patch.object(s.time, "time", side_effect=lambda: now), \
                 patch.object(s.time, "monotonic", side_effect=lambda: now), patch.object(s.time, "sleep", side_effect=sleep), \
                 patch.object(s.capacity, "snapshot", side_effect=refresh):
                if error is not None:
                    with self.assertRaisesRegex(*error):
                        s.choose()
                    self.assertFalse((root / "grant.json").exists())
                    self.assertFalse((root / "outputs").exists())
                    if cleanup:
                        if (root / "env").exists():
                            os.environ.update(line.split("=", 1) for line in (root / "env").read_text().splitlines())
                        s.revoke()
                else:
                    s.choose()
                    grant = json.loads((root / "grant.json").read_text())
                    self.assertEqual(grant["child"], winner)
                    self.assertEqual(grant["ticket"], children[winner][0])
                    self.assertEqual(grant["pool"], children[winner][1])
                    self.assertEqual(json.loads((root / "reservation.json").read_text()), grant)
                    self.assertEqual(s.digest(grant["nonce"]), grant["ticket"]["key"])
        return events

    def test_waiting_group_moves_only_after_its_first_reservation_is_terminal(self):
        for primary, offers, replacement in (
            (self.primary, [(self.primary, 0), (self.alternate, 1)], self.alternate),
            (s.capacity.SHANGHAI, [(self.primary, 2)], self.primary),
            ("", [(self.alternate, 1)], self.alternate),
        ):
            with self.subTest(primary=primary, replacement=replacement):
                self.assertEqual(self.run_case(primary, offers=[offers], assignments=[(52, 0)]), [
                    ("dispatch", 51, primary or s.capacity.LABEL), ("refresh",), ("cancel", 51),
                    ("terminal", 51), ("dispatch", 52, replacement),
                ])

    def test_assignment_before_withdrawal_wins(self):
        checkpoint = s.POOL_WAIT_SECONDS
        for assigned_at, pending_at, refresh in (
                (checkpoint, checkpoint, []),
                (checkpoint + 5, checkpoint + 5, [("refresh",)]),
                (checkpoint + 24, checkpoint + 4, [("refresh",)])):
            with self.subTest(assigned_at=assigned_at):
                self.assertEqual(self.run_case(
                    self.primary, offers=[[(self.alternate, 1)]], snapshot_delay=5,
                    job_state=lambda child, t: {"runner_id": child} if pending_at <= t < assigned_at else {},
                    assignments=[(51, assigned_at)], winner=51,
                ), [("dispatch", 51, self.primary), *refresh])

    def test_replacement_waits_for_delayed_cancellation_confirmation(self):
        first = [("dispatch", 51, self.primary), ("refresh",), ("cancel", 51)]
        third = "cs-jed-nc-n1-pr-v1"
        for delay, available, target in (
                (75, [(third, 1)], third),
                (75, [(self.primary, {"idle": 1}), (third, 1)], self.primary),
                (75, [(self.primary, 1)], self.primary),
                (s.CANCEL_CONFIRM_SECONDS, [], s.capacity.LABEL),
                (s.CANCEL_CONFIRM_SECONDS + 1, [], None)):
            expected_error = None if target else (ValueError, "termination not confirmed")
            with self.subTest(delay=delay):
                events = self.run_case(self.primary, group=0, offers=[[(self.alternate, 1)], available],
                                       cancel_delay=delay, assignments={52: 0}, error=expected_error)
                expected = [("terminal", 51), ("refresh",), ("dispatch", 52, target)] if target else []
                self.assertEqual(events, first + expected)

    def test_recovered_pools_remain_eligible_within_the_reservation_limit(self):
        pools = [self.primary, self.alternate, self.primary, self.alternate]
        offers = [[(pool, {"idle": 1})] for pool in pools[1:]]
        expected = []
        for child, pool in enumerate(pools, 51):
            expected.append(("dispatch", child, pool))
            if child < 54:
                expected.extend([("refresh",), ("cancel", child), ("terminal", child)])
        # A fifth offer must not withdraw the fourth worker while it provisions.
        self.assertEqual(self.run_case(self.primary, offers=offers + [[(self.primary, 1)]],
                                      assignments=[(54, 35 * 60)], winner=54), expected)

    def test_two_cold_pools_keep_separate_reservations_and_split_a_shared_pool(self):
        both = [(self.primary, 1), (self.alternate, 1)]
        receipt = {"pools": [{"pool": pool, "slots": n, "pending": 0} for pool, n in both]}
        targets = s.capacity.placement_labels(receipt, 42)
        self.assertCountEqual(targets, [self.primary, self.alternate])
        for group, target in enumerate(targets):
            for initial in (self.primary, self.alternate):
                with self.subTest(group=group, initial=initial):
                    expected = [("dispatch", 51, initial), ("refresh",)]
                    if initial != target:
                        expected += [("cancel", 51), ("terminal", 51), ("dispatch", 52, target), ("refresh",)]
                    events = self.run_case(initial, offers=[both, both], assignments={51: 240, 52: 240},
                                           group=group, sibling_steps=["pending"] * 2,
                                           winner=51 if initial == target else 52)
                    self.assertEqual(events, expected)

    def test_cold_start_has_time_to_register_and_a_stalled_start_can_move(self):
        from scripts.test_coverage_cs_capacity import site_reader

        for bound, free, desired, starts_in, next_start, winner in (
                (1, 0, 1, 240, None, 51), (0, 80, 1, 240, None, 51), (1, 0, 2, 240, None, 51),
                (0, 0, 1, None, 0, 52), (1, 0, 2, None, 0, 52), (0, 80, 1, None, 1320, 52)):
            with self.subTest(bound=bound, free=free, desired=desired, starts_in=starts_in, next_start=next_start):
                rows = s.capacity.collect_site("mty", site_reader("mty", [free], limit=desired, replicas=desired,
                    runner_bound=bound, runner_states=[{"phase": "Pending", "ready": False}]))
                first = [(self.primary, rows[0]), (self.alternate, 1)]
                # A third cold site also has room. Starting over there would time out the 22-minute worker.
                later = [(self.alternate, {"pending": 1, "slots": 1, "provisioning": True}),
                         (self.primary, 1), ("cs-jed-nc-n1-pr-v1", 1)]
                assignments = {51: starts_in} if starts_in else {52: next_start}
                events = self.run_case(self.primary, offers=[first, first] + [later] * 5,
                                       assignments=assignments, winner=winner)
                moves = [e for e in events if e[0] in ("cancel", "dispatch")]
                self.assertEqual(moves, [("dispatch", 51, self.primary)] + (
                    [("cancel", 51), ("dispatch", 52, self.alternate)] if winner == 52 else []))
                first_cancel = events.index(("cancel", 51)) if winner == 52 else len(events)
                self.assertEqual(events[:first_cancel].count(("refresh",)), 2 if winner == 52 and (bound or free) else 1)

    def test_blocked_target_can_return_to_a_recovered_cold_pool(self):
        from scripts.test_coverage_cs_capacity import site_reader

        backoff = {"phase": "Pending", "containerStatuses": [{"state": {"waiting": {"reason": "ImagePullBackOff"}}}]}
        for free in (0, 80):
            with self.subTest(free=free):
                failed, = s.capacity.collect_site("ruh", site_reader("ruh", [free], node_id=0, replicas=1,
                                                                     pod_statuses=[backoff]))
                self.assertEqual(failed["slots"], free // 80)
                offers = [[(self.primary, 0), (self.alternate, 1)], [(self.primary, 1), (self.alternate, failed)]]
                events = self.run_case(self.primary, offers=offers, assignments=[(53, 0)], winner=53)
                self.assertEqual([e[-1] for e in events if e[0] == "dispatch"], [self.primary, self.alternate, self.primary])

    def test_overbooked_replacement_can_finish_registering_or_return_to_a_recovered_pool(self):
        from scripts.test_coverage_cs_capacity import site_reader

        row, = s.capacity.collect_site("ruh", site_reader("ruh", [0], node_id=0, replicas=2, limit=2,
                                       runner_bound=1, runner_states=[{"phase": "Pending", "ready": False}]))
        pressure = [(self.primary, 1), (self.alternate, row)]
        for assignment, winner, routes in (
                (240, 52, [self.primary, self.alternate]), (None, 53, [self.primary, self.alternate, self.primary])):
            with self.subTest(assignment=assignment):
                events = self.run_case(self.primary, offers=[[(self.alternate, 1)], pressure, pressure],
                                       assignments={winner: assignment or 0}, winner=winner)
                self.assertEqual([e[-1] for e in events if e[0] == "dispatch"], routes)
                self.assertEqual(events.count(("refresh",)), 2 if assignment else 3)

    def test_unregistered_replacement_can_finish_or_yield_to_another_cold_pool(self):
        from scripts.test_coverage_cs_capacity import site_reader

        creating = {"phase": "Pending", "containerStatuses": [
            {"name": "runner", "state": {"waiting": {"reason": "ContainerCreating"}}}]}
        held, = s.capacity.collect_site("ruh", site_reader("ruh", [0], node_id=0, replicas=1, pod_statuses=[creating]))
        third = "cs-mnl2-nc-n1-pr-v1"
        for winner, delay in ((52, 22 * 60), (53, 0)):
            with self.subTest(winner=winner):
                offers = chain([[(self.alternate, 1)]], repeat([(self.alternate, held), (third, 1)]))
                events = self.run_case(self.primary, offers=offers, assignments={winner: delay}, winner=winner)
                self.assertEqual([e[-1] for e in events if e[0] == "dispatch"],
                                 [self.primary, self.alternate] + ([third] if winner == 53 else []))

    def test_two_groups_split_cold_offers_after_shared_or_exact_reservations(self):
        offers = [(self.primary, 1), (self.alternate, 1)]
        for held in (s.capacity.LABEL, "cs-jed-nc-n1-pr-v1"):
            with self.subTest(held=held):
                targets = []
                for group in (0, 1):
                    events = self.run_case(held, offers=[offers], assignments={52: 0}, group=group)
                    self.assertNotIn(("sibling",), events)
                    targets.append(events[-1][-1])
                self.assertCountEqual(targets, [self.primary, self.alternate])

    def test_one_idle_runner_is_used_by_the_waiting_group(self):
        for idle, peer, target in ((1, ("pending",), self.alternate), (1, ("success",), self.primary),
                                   (1, (None,), self.primary), (2, (), self.primary)):
            with self.subTest(idle=idle, peer=peer):
                mixed = [(self.primary, {"idle": idle}), (self.alternate, 1)]
                events = self.run_case(s.capacity.LABEL, offers=[mixed], assignments={52: 0}, sibling_steps=peer)
                self.assertEqual(events[-1], ("dispatch", 52, target))
                self.assertEqual(events.count(("sibling",)), len(peer))

    def test_stalled_group_takes_spare_capacity_while_its_peer_is_registering(self):
        spare = "cs-mnl2-nc-n2-pr-v1"
        first = [(p, {self.primary: 2, self.alternate: 1}.get(p, 0)) for p in s.capacity.POOLS]
        for remaining in (0, 1):
            with self.subTest(stalled_pool_slots=remaining):
                offers = {self.primary: {"provisioning": True}, self.alternate: remaining, spare: 1}
                later = [(p, offers.get(p, 0)) for p in s.capacity.POOLS]
                events = self.run_case(self.alternate, offers=[first] + [later] * 6, assignments={52: 180},
                                       sibling_steps=["pending"] * 6)
                self.assertEqual(events, [("dispatch", 51, self.alternate), ("refresh",), ("refresh",),
                                          ("cancel", 51), ("terminal", 51), ("dispatch", 52, spare)])

    def test_bound_runner_can_register_during_node_maintenance(self):
        from scripts.test_coverage_cs_capacity import site_reader

        for node, keep in (({"cordoned": True}, True), ({"taints": [{"key": "drain", "effect": "NoSchedule"}]}, True),
                           ({"taints": [{"key": "evict", "effect": "NoExecute"}]}, False),
                           ({"cordoned": True, "ready": False}, False)):
            with self.subTest(node=node):
                row, = s.capacity.collect_site("mty", site_reader("mty", [160], replicas=1, runner_bound=1, **node))
                self.assertEqual(s.capacity.net_slots(row), 0)
                events = self.run_case(self.primary, offers=[[(self.primary, row), (self.alternate, 1)]],
                                       assignments={51: 240, 52: 0}, winner=51 if keep else 52)
                self.assertEqual([e[-1] for e in events if e[0] == "dispatch"],
                                 [self.primary] if keep else [self.primary, self.alternate])

    def test_queued_group_can_use_capacity_that_returns_after_multiple_checks(self):
        for initial in (self.primary, s.capacity.LABEL):
            with self.subTest(initial=initial):
                self.assertEqual(self.run_case(initial, offers=[[], [], [(self.alternate, 1)]], assignments=[(52, 0)]), [
                    ("dispatch", 51, initial), ("refresh",), ("refresh",), ("refresh",),
                    ("cancel", 51), ("terminal", 51), ("dispatch", 52, self.alternate),
                ])

    def test_only_an_ended_reservation_falls_back_to_an_unverified_shared_queue(self):
        self.assertEqual(self.run_case(self.primary, assignments=[(52, 0)],
                                      job_state=lambda child, t: {"status": "completed"} if child == 51 and t >= 30 else {}), [
            ("dispatch", 51, self.primary), ("terminal", 51), ("refresh",), ("dispatch", 52, s.capacity.LABEL),
        ])

    def test_terminal_worker_can_retry_its_pool_when_other_capacity_is_spent(self):
        shared = s.capacity.LABEL
        for group, peer, spare, expected in (
                (0, (), [], self.primary),
                (0, (), [(self.alternate, 1)], self.alternate),
                (1, ("pending",), [(self.alternate, 1)], self.primary),
                (1, ("success",), [(self.alternate, 1)], self.alternate)):
            with self.subTest(group=group, peer=peer, spare=spare):
                events = self.run_case(shared, group=group, sibling_steps=peer, winner=53,
                                       offers=[[(self.primary, 2)], [(self.primary, {"idle": 1}), *spare]],
                                       job_state=lambda child, t: {"status": "completed"} if child == 52 and t >= 30 else {},
                                       assignments={53: 15})
                self.assertEqual([event for event in events if event[0] in ("dispatch", "cancel", "terminal")], [
                    ("dispatch", 51, shared), ("cancel", 51), ("terminal", 51), ("dispatch", 52, self.primary),
                    ("terminal", 52), ("dispatch", 53, expected),
                ])

    def test_shared_reservation_stays_queued_while_capacity_is_unknown(self):
        shared = s.capacity.LABEL
        # Two production waits, plus an assignment during the last polling interval.
        for delay in (25 * 60 + 11, 58 * 60 + 9, s.SELECTOR_RESERVATION_SECONDS - 13):
            with self.subTest(delay=delay):
                events = self.run_case(shared, assignments={51: delay}, winner=51)
                self.assertEqual([e for e in events if e[0] != "refresh"], [("dispatch", 51, shared)])
        with patch.object(s.capacity, "placement_configs", return_value={}) as prepare:
            events = self.run_case(shared, error=(TimeoutError, "within its queue budget"), cleanup=True)
            prepare.assert_called_once_with()
        self.assertEqual([e for e in events if e[0] != "refresh"], [("dispatch", 51, shared), ("cancel", 51)])
        self.assertLessEqual(events.count(("refresh",)), s.SELECTOR_RESERVATION_SECONDS // s.CAPACITY_RECHECK_SECONDS)

    def test_long_queue_can_take_a_cold_slot_before_its_original_runner_starts(self):
        offers = chain(repeat([], 6), [[(self.alternate, 1)]])
        events = self.run_case(s.capacity.LABEL, offers=offers, assignments={51: 42 * 60, 52: 0})
        self.assertEqual([e[-1] for e in events if e[0] == "dispatch"], [s.capacity.LABEL, self.alternate])

    def test_failed_group_retry_dispatches_directly_to_current_capacity(self):
        events = self.run_case(s.capacity.LABEL, attempt=2, offers=[[(self.alternate, 2)]],
                               assignments={51: 0}, winner=51)
        self.assertEqual(events, [("previous grants",), ("refresh",), ("dispatch", 51, self.alternate)])

    def test_shared_preflight_expires_before_dispatch(self):
        shared = s.capacity.LABEL
        for age, expected in (
                (s.FIRST_POOL_MAX_AGE, [("dispatch", 51, shared)]),
                (s.FIRST_POOL_MAX_AGE + 1, [("refresh",), ("dispatch", 51, self.alternate)]),
                (-1, [("refresh",), ("dispatch", 51, self.alternate)])):
            with self.subTest(age=age), patch.object(s.capacity, "placement_configs", return_value={}) as prepare:
                self.assertEqual(self.run_case(shared, placement_time=str(1000 - age), group=0,
                                               offers=[[(self.alternate, 1)]], assignments={51: 0}, winner=51),
                                 expected)
                self.assertEqual(prepare.call_count, int(("refresh",) in expected))

    def test_preflight_expires_while_reading_worker_revision(self):
        for delay, age in ((240, 0), (2, s.FIRST_POOL_MAX_AGE - 1)):
            with self.subTest(delay=delay):
                self.assertEqual(self.run_case(self.primary, group=0, placement_time=str(1000 - age),
                                               ref_cooldown=delay, offers=[[(self.alternate, 1)]],
                                               assignments={51: 0}, winner=51),
                                 [("refresh",), ("dispatch", 51, self.alternate)])

    def test_parent_cooldown_cannot_dispatch_an_expired_offer(self):
        for delays, target, scans in (((2,), self.primary, 1), ((60,), self.alternate, 2),
                                      ((60, 60), s.capacity.LABEL, 2)):
            with self.subTest(delays=delays):
                events = self.run_case(s.capacity.LABEL, placement_time="0", parent_cooldowns=delays,
                                       offers=[[(self.primary, 2)], [(self.alternate, 2)]],
                                       assignments={51: 0}, winner=51)
                self.assertEqual(events, [("refresh",)] * scans + [("dispatch", 51, target)])

    def test_stopped_parent_cannot_dispatch_after_placement_reads(self):
        one = [(p, int(p == self.primary)) for p in s.capacity.POOLS]
        for offers, scan_seconds, stop_at in (([[(self.primary, 2)]], 11, 3), ([one, one], 0, 30),
                                             ([one, one], 11, 75)):
            with self.subTest(scan_seconds=scan_seconds, stop_at=stop_at):
                throttle = urllib.error.HTTPError("/jobs", 429, "throttled", {"Retry-After": "60"}, None)
                events = self.run_case(self.alternate, placement_time="0", offers=offers, snapshot_delay=scan_seconds,
                                       sibling_steps=[throttle, "success"], parent_ends_at=stop_at,
                                       assignments={51: 0}, error=(ValueError, "not active"))
                self.assertFalse(any(event[0] == "dispatch" for event in events))

    def test_shanghai_keeps_its_place_while_cs_is_full(self):
        full = [(label, 0) for label in s.capacity.POOLS]
        self.assertEqual(self.run_case(s.capacity.SHANGHAI, offers=[full], assignments=[(51, 240)], winner=51),
                         [("dispatch", 51, s.capacity.SHANGHAI), ("refresh",)])

    def test_complete_shortage_routes_only_the_overflow_group(self):
        one = [(p, int(p == self.primary)) for p in s.capacity.POOLS]
        zero = [(p, 0) for p in s.capacity.POOLS]
        same_pool = [(p, {"slots": 2, "pending": 1, "provisioning": True} if p == self.primary else 0)
                     for p in s.capacity.POOLS]
        shanghai = s.capacity.SHANGHAI
        for group, offers, peer, target in (
                (0, one, (), self.primary), (1, one, ("pending",), shanghai),
                (1, one, ("reserving",), shanghai), (1, one, ("reserved",), self.primary),
                (1, same_pool, ("pending",), shanghai),
                (1, one, ("success",), self.primary), (1, one, (None,), self.primary),
                (0, zero, ("pending",), None), (0, zero, (None,), None), (0, zero, ("success",), shanghai)):
            with self.subTest(group=group, peer=peer, target=target):
                events = self.run_case(s.capacity.LABEL, offers=[offers], group=group, sibling_steps=peer,
                                       assignments={52: 0} if target else {51: 360}, winner=52 if target else 51)
                self.assertEqual([e[-1] for e in events if e[0] == "dispatch"],
                                 [s.capacity.LABEL, target] if target else [s.capacity.LABEL])
                self.assertEqual(events.count(("sibling",)), len(peer))
        events = self.run_case(shanghai, offers=[one, zero], sibling_steps=["success"], assignments={53: 0}, winner=53)
        self.assertEqual([e[-1] for e in events if e[0] == "dispatch"], [shanghai, self.primary, shanghai])
        events = self.run_case(shanghai, offers=[one], sibling_steps=["success"], placement_time="0",
                               assignments={51: 0}, winner=51)
        self.assertEqual(events, [("refresh",), ("sibling",), ("dispatch", 51, self.primary)])
        # Leaving our own overbooked startup does not free a second CS runner for the sibling.
        outgoing = [(p, {"provisioning": True, "pending": 1} if p == self.alternate else offer) for p, offer in one]
        events = self.run_case(self.alternate, offers=[outgoing, outgoing], sibling_steps=["pending"], assignments={52: 0})
        self.assertEqual([e[-1] for e in events if e[0] == "dispatch"], [self.alternate, shanghai])
        # An unrelated startup can also be present when both groups lose a pool they shared.
        unrelated = [(p, {"provisioning": True} if p == self.alternate else offer) for p, offer in one]
        blocked = "cs-jed-nc-n1-pr-v1"
        previously_viable = [(p, 2 if p == blocked else 0) for p in s.capacity.POOLS]
        for offers in ([unrelated], [previously_viable, unrelated]):
            for group, expected in enumerate((self.primary, shanghai)):
                events = self.run_case(blocked, offers=offers, group=group, sibling_steps=["pending"], assignments={52: 0})
                self.assertEqual([e[-1] for e in events if e[0] == "dispatch"], [blocked, expected])

    def test_sibling_cooldown_refreshes_capacity_before_withdrawal(self):
        one = [(p, int(p == self.primary)) for p in s.capacity.POOLS]
        throttle = urllib.error.HTTPError("/jobs", 429, "injected", {"Retry-After": "90"}, None)
        events = self.run_case(s.capacity.LABEL, offers=[one, [(self.alternate, 2)]], sibling_steps=[throttle, "pending"],
                               assignments={52: 0})
        self.assertEqual(events[:6], [("dispatch", 51, s.capacity.LABEL), ("refresh",), ("sibling",),
                                     ("sibling",), ("refresh",), ("cancel", 51)])
        self.assertEqual(events[-1], ("dispatch", 52, self.alternate))

    def test_indexing_lag_never_withdraws_a_possible_assignment(self):
        for partial in ({"runner_name": self.primary + "-abc-runner-def", "runner_id": 51},
                        {"runner_id": 51}, {"runner_name": self.primary + "-abc-runner-def"}, None):
            with self.subTest(partial=partial):
                self.assertEqual(self.run_case(self.primary, offers=[[(self.alternate, 1)]], assignments=[(51, 192)],
                                              job_state=lambda child, t: partial if 179 <= t < 192 else {}, winner=51),
                                 [("dispatch", 51, self.primary)])

    def test_assignment_during_github_cooldown_uses_the_existing_reservation(self):
        for start in (0, s.POOL_WAIT_SECONDS - 15):
            for cooldown in (119, 120, 300):
                with self.subTest(start=start, cooldown=cooldown):
                    self.assertEqual(self.run_case(self.primary, retry_after=(start, cooldown),
                                                  assignments=[(51, start + 5)], winner=51),
                                     [("dispatch", 51, self.primary), ("429", 51)])

    def test_unassigned_worker_can_move_after_a_late_first_observation(self):
        # Less than one checkpoint remains when GitHub lets us observe the accepted dispatch.
        cooldown = s.SELECTOR_RESERVATION_SECONDS - 90
        self.assertEqual(self.run_case(self.primary, retry_after=(0, cooldown),
                                      offers=[[(self.alternate, {"idle": 1})]], assignments=[(52, 0)]), [
            ("dispatch", 51, self.primary), ("429", 51), ("refresh",), ("cancel", 51),
            ("terminal", 51), ("dispatch", 52, self.alternate),
        ])

    def test_replacement_dispatch_retries_only_confirmed_throttles(self):
        first = [("dispatch", 51, self.primary), ("refresh",), ("cancel", 51),
                 ("terminal", 51), ("dispatch error", 52)]
        third = "cs-jed-nc-n1-pr-v1"
        full = [(label, 0) for label in s.capacity.POOLS]
        for code, delay, latest, target in (
                (429, 2, [(third, 2)], third), (429, 60, [(self.alternate, 2)], self.alternate),
                (403, 60, full, s.capacity.SHANGHAI), (403, 0, [], None),
                (503, 60, [], None), (None, 0, [], None)):
            headers = {"Retry-After": str(delay)} if delay else {}
            failure = (urllib.error.HTTPError("/dispatches", code, "injected", headers, None)
                       if code else OSError("lost reply"))
            expected_error = None if target else (OSError, "injected|lost reply")
            with self.subTest(code=code, delay=delay, target=target):
                self.assertEqual(self.run_case(self.primary, offers=[[(self.alternate, 1)], latest],
                                               assignments=[(52, 0)], dispatch_error=failure, error=expected_error),
                                 first + ([("refresh",), ("dispatch", 52, target)] if target else []))

        with patch.object(s, "SELECTOR_RESERVATION_SECONDS", s.POOL_WAIT_SECONDS + 45):
            failure = urllib.error.HTTPError("/dispatches", 429, "throttled", {"Retry-After": "60"}, None)
            self.assertEqual(self.run_case(self.primary, offers=[[(self.alternate, 1)]], dispatch_error=failure,
                                          error=(s.WorkerReadThrottled, "dispatch cooldown"), cleanup=True),
                             first + [("terminal", 51)])

    def test_cancellation_retry_uses_the_current_assignment_and_capacity_after_a_definite_rejection(self):
        first = [("dispatch", 51, self.primary), ("refresh",), ("rejected", 51)]
        moved = [("cancel", 51), ("terminal", 51)]
        alternate = [(self.alternate, 1)]
        third = "cs-jed-nc-n1-pr-v1"
        for failure, next_offers, assignments, scan_delay, target, refresh in (
                ((429, 60), [], {51: 192}, 0, None, False),
                ((429, 60), [], {51: 245}, 0, None, True),
                ((429, 2), [], {51: 192}, 0, None, True),
                ((429, 60), alternate, {51: 255}, 10, None, True),
                ((429, 60), alternate, {52: 0}, 0, self.alternate, True),
                ((429, 60), [(third, 1)], {52: 0}, 0, third, True),
                ((500, 0), [], {51: 181, 52: 0}, 0, self.alternate, False)):
            with self.subTest(failure=failure, assignments=assignments, target=target):
                expected = first + ([("refresh",)] if refresh else [])
                if target:
                    expected += moved + [("dispatch", 52, target)]
                self.assertEqual(self.run_case(self.primary, offers=[alternate, next_offers], group=0,
                                               cancel_errors=[failure], snapshot_delay=scan_delay,
                                               assignments=assignments, winner=52 if target else 51), expected)

    def test_repeatedly_rejected_handoff_keeps_the_live_worker(self):
        # Only five seconds remain when GitHub allows the final assignment read.
        with patch.object(s, "SELECTOR_RESERVATION_SECONDS", 365):
            events = self.run_case(self.primary, group=0, offers=[[(self.alternate, 1)]] * 3,
                                   cancel_errors=[(429, 60)] * 3, assignments={51: 350}, winner=51)
        self.assertEqual(events, [("dispatch", 51, self.primary)] + [("refresh",), ("rejected", 51)] * 3)

    def test_cleanup_honors_a_cancellation_cooldown_that_outlasts_selection(self):
        with patch.object(s, "SELECTOR_RESERVATION_SECONDS", s.POOL_WAIT_SECONDS + 45):
            self.assertEqual(self.run_case(self.primary, offers=[[(self.alternate, 1)]], cancel_errors=[(429, 60)],
                                          error=(urllib.error.HTTPError, "429"), cleanup=True),
                             [("dispatch", 51, self.primary), ("refresh",), ("rejected", 51), ("cancel", 51)])
            with self.assertRaisesRegex(s.WorkerReadThrottled, "cooldown exceeds the cleanup budget"):
                self.run_case(self.primary, offers=[[(self.alternate, 1)]], cancel_errors=[(429, 160)],
                              error=(urllib.error.HTTPError, "429"), cleanup=True)


class Progress(IsolatedActionsTestCase):
    @staticmethod
    def run_failure_probe_inline(args, **kwargs):
        # Exercise the same probe and parent parsing with the mocked Actions API.
        run_id, group, pool, part = args[-4:]
        try:
            value = s.failure_probe(int(run_id), int(group), pool, part)
        except Exception as error:
            raise subprocess.CalledProcessError(1, args) from error
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(value))

    def test_wait_recovers_status_on_the_original_attempt(self):
        path = "/actions/runs/123/attempts/1"
        date = "Sat, 28 Nov 2026 00:00:00 GMT"

        def result(status, **extra):
            response = BytesIO(json.dumps(dict(id=123, status=status, run_attempt=1, **extra)).encode())
            response.headers = {"Date": date, "ETag": f'"{status}"'}
            return response

        now = [0]
        opener = Mock()
        opener.open.side_effect = [
            result("in_progress"),
            urllib.error.HTTPError(path, 304, "Not Modified", {"Date": date}, None),
            urllib.error.HTTPError(path, 403, "Forbidden",
                                   {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "2560"}, None),
            urllib.error.HTTPError(path, 403, "Forbidden",
                                   {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "2565"}, None),
            result("completed", conclusion="success"),
        ]
        with patch.dict(os.environ, dict(CHILD="123", GROUP="1", POOL="cs", ACTIONS_TOKEN="test-token")), \
             patch.object(s.urllib.request, "build_opener", return_value=opener), \
             patch.object(s, "worker_progress", return_value=("running", s.run_url(123))), \
             patch.object(s.time, "monotonic", side_effect=lambda: now[0]), \
             patch.object(s.time, "time", side_effect=lambda: 1000 + now[0]), \
             patch.object(s.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)) as sleep:
            s.wait()
        requests = [call.args[0] for call in opener.open.call_args_list]
        self.assertEqual([(req.get_method(), req.full_url, req.get_header("Authorization")) for req in requests],
                         [("GET", s.API + path, "Bearer test-token")] * 5)
        self.assertEqual([req.get_header("If-none-match") for req in requests], [None] + ['"in_progress"'] * 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [30, 30, 1500, 5])

    def test_worker_read_honors_rate_limit_and_phase_deadline(self):
        path = "/actions/runs/123/attempts/1"
        for code, headers, deadline, success, expected_sleep in (
            (429, {"Retry-After": "60"}, 85, True, [60]),
            (429, {"Retry-After": "120"}, 130, True, [120]),
            (429, {"Retry-After": "1800"}, 1800, False, []),
            (429, {"Retry-After": "1800"}, s.SELECTOR_RESERVATION_SECONDS, True, [1800]),
            (429, {"Retry-After": "60"}, 50, False, []),
            (403, {}, 85, False, []),
            (503, {}, 24, False, [5, 10]),
        ):
            now = [0]
            errors = [urllib.error.HTTPError(path, code, "not available", headers, None)
                      for _ in range(1 if success else 3)]
            responses = errors + ([{"status": "completed"}] if success else [])
            with self.subTest(code=code, deadline=deadline), patch.object(s.time, "monotonic", side_effect=lambda: now[0]), \
                 patch.object(s.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)) as sleep, \
                 patch.object(s, "one", side_effect=responses) as read:
                if success:
                    self.assertEqual(s.read_worker("worker result", s.one, path, deadline=deadline),
                                     {"status": "completed"})
                else:
                    expected_error = urllib.error.HTTPError if code == 403 else TimeoutError
                    with self.assertRaises(expected_error):
                        s.read_worker("worker result", s.one, path, deadline=deadline)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], expected_sleep)
                self.assertEqual([call.args for call in read.call_args_list], [(path,)] * (len(expected_sleep) + 1))

    def test_worker_read_rejects_response_after_handoff_deadline(self):
        now = [0]

        def response(_path):
            now[0] = 11
            return {"status": "completed"}

        with patch.object(s.time, "monotonic", side_effect=lambda: now[0]), \
             patch.object(s, "one", side_effect=response) as read, \
             patch.object(s.time, "sleep") as sleep:
            with self.assertRaisesRegex(TimeoutError, "handoff: phase deadline exceeded"):
                s.read_worker("handoff", s.one, "/runs/123", deadline=10)
        read.assert_called_once()
        sleep.assert_not_called()

    def test_live_worker_link_and_known_phases(self):
        worker = (Path(__file__).resolve().parents[1] / ".github/workflows/coverage-worker.yaml").read_text()
        step = worker.split("- id: coverage_ut\n", 1)[1].split("name: ", 1)[1].splitlines()[0]
        for pool, runner, site in (
                ("cs", "cs-jed-nc-n1-pr-v1-abc-runner-def", "JED"),
                ("idc", "amd64-mo-shanghai-ut-safe-abc-runner-def", "Shanghai IDC")):
            for status, phase in (("pending", "runner assigned; preparing Coverage UT"),
                                  ("in_progress", "Coverage UT running (setup and tests)"),
                                  ("completed", "UT step finished; collecting results")):
                target = dict(id=312, runner_id=7, runner_name=runner, status="in_progress",
                              steps=[dict(name=step, status=status)])
                with self.subTest(pool=pool, status=status), patch.object(s, "observe", return_value=target) as read:
                    self.assertEqual(s.worker_progress(123, 1, pool),
                                     (f"{site}: {phase}", f"https://github.com/{s.REPO}/actions/runs/123/job/312"))
                    read.assert_called_once_with(123, {"group": 1}, pool, cache=None)

    def test_progress_is_best_effort_and_child_result_is_authoritative(self):
        env = dict(CHILD="123", GROUP="1", POOL="cs")
        for conclusion in ("success", "failure"):
            with self.subTest(conclusion=conclusion), patch.dict(os.environ, dict(env, GITHUB_STEP_SUMMARY="")), \
                 patch.object(s, "worker_attempt", side_effect=[dict(id=123, run_attempt=1, status="in_progress"),
                     dict(id=123, status="completed", run_attempt=1, conclusion=conclusion)]), \
                 patch.object(s, "worker_progress", side_effect=OSError("do not print API details")), \
                 patch.object(s, "artifact", return_value=None), patch.object(s, "observe", return_value=None), \
                 patch.object(s.subprocess, "run", side_effect=self.run_failure_probe_inline), \
                 patch.object(s.time, "sleep"), patch("builtins.print") as out:
                if conclusion == "success":
                    s.wait()
                else:
                    with self.assertRaisesRegex(SystemExit, "1"):
                        s.wait()
                self.assertIn("worker details temporarily unavailable", str(out.call_args_list))
                self.assertNotIn("do not print API details", str(out.call_args_list))

    def test_terminal_failure_reports_sanitized_phase_and_exact_worker(self):
        scale_set = "cs-ruh-nc-n0-pr-v1"
        env = dict(CHILD="123", GROUP="1", POOL="cs", COVERAGE_CS_SCALE_SET=scale_set)
        status = {"result": "failed", "phase_failure": [
            "phase=cs_s3_smoke status=1",
            "smoke_failed_test=TestS3FSFromSpecs/cs-s3/streaming_write",
            "smoke_location=file_service_test.go:943",
            "smoke_signal=deadline_exceeded",
            "key=credential-marker",
        ]}
        target = dict(id=312, run_id=123, run_attempt=1, status="completed", runner_id=9,
                      name="cs / Coverage reservation CS group 1", labels=[scale_set],
                      runner_name=scale_set + "-abc-runner-def")
        archive = BytesIO()
        member = "ut-coverage-status.json"
        filename = "ut-coverage-status-group-1-attempt-1"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as writer:
            writer.writestr(member, json.dumps(status))
        valid = archive.getvalue()
        # Keep the ZIP metadata intact and set an invalid DEFLATE block type.
        payload_offset = 30 + len(member)  # Local file header and filename, without extra fields.
        corrupted = valid[:payload_offset] + b"\x07" + valid[payload_offset + 1:]
        for body, details in (
            (valid, ("Coverage UT did not start", "streaming_write", "file_service_test.go:943")),
            (corrupted, ("worker did not pass",)),
        ):
            with self.subTest(corrupted=body == corrupted), tempfile.TemporaryDirectory() as directory:
                summary = Path(directory) / "summary"
                artifact = dict(id=71, name=filename, expired=False, size_in_bytes=len(body))
                redirect = urllib.error.HTTPError("", 302, "", {"Location": "https://example.com/credential-marker"}, None)
                with patch.dict(os.environ, dict(env, GITHUB_STEP_SUMMARY=str(summary))), \
                     patch.object(s, "worker_attempt", return_value=dict(
                         id=123, run_attempt=1, status="completed", conclusion="failure")), \
                     patch.object(s, "api", side_effect=[(dict(jobs=[target], total_count=1), 0),
                                                         (dict(artifacts=[artifact]), 0), redirect]) as api, \
                     patch.object(s.urllib.request, "urlopen", return_value=BytesIO(body)) as download, \
                     patch.object(s.subprocess, "run", side_effect=self.run_failure_probe_inline), \
                     patch("builtins.print") as output:
                    with self.assertRaisesRegex(SystemExit, "1"):
                        s.wait()
                self.assertEqual([call.args[0] for call in api.call_args_list], [
                    "/actions/runs/123/attempts/1/jobs?per_page=100",
                    f"/actions/runs/123/artifacts?name={filename}&per_page=2", "/actions/artifacts/71/zip",
                ])
                self.assertGreater(download.call_args.kwargs["timeout"], 0)
                self.assertLessEqual(download.call_args.kwargs["timeout"], 10)
                for content in (summary.read_text(), str(output.call_args_list)):
                    for expected in ("RUH n0", "runs/123/job/312", *details):
                        self.assertIn(expected, content)
                    self.assertNotIn("credential-marker", content)

    def test_missing_or_unreadable_failure_status_keeps_the_exact_link(self):
        target = dict(id=312, runner_name="amd64-mo-shanghai-ut-safe-abc-runner-def")
        for status, error, expected in (
            (None, None, "worker did not pass"),
            (None, zipfile.BadZipFile("credential-marker"), "worker did not pass"),
            ({"result": "passed"}, None, "worker did not pass"),
            ({"result": "failed", "reason": "runner_build_dependencies_failure"},
             None, "Runner dependency setup failed before UT started"),
        ):
            with patch.dict(os.environ, dict(COVERAGE_CS_SCALE_SET="", GITHUB_STEP_SUMMARY="")), \
                 patch.object(s, "observe", return_value=target) as observe, \
                 patch.object(s, "artifact", return_value=status,
                              side_effect=error), \
                 patch.object(s.subprocess, "run", side_effect=self.run_failure_probe_inline), \
                 patch("builtins.print") as output:
                s.report_worker_failure(123, 0, "idc")
            observe.assert_called_once_with(123, dict(group=0, scale_set=None), "idc")
            line = str(output.call_args_list)
            self.assertIn("Shanghai IDC", line)
            self.assertIn(expected, line)
            self.assertIn("runs/123/job/312", line)
            self.assertNotIn("credential-marker", line)

    def test_failure_probes_share_one_deadline(self):
        target = {"id": 312, "runner_name": "cs-ruh-nc-n0-pr-v1-abc-runner-def"}
        for first in (target, subprocess.CalledProcessError(1, [])):
            responses = [first if isinstance(first, Exception) else subprocess.CompletedProcess([], 0, stdout=json.dumps(first)),
                         subprocess.CompletedProcess([], 0, stdout=json.dumps("Coverage setup failed"))]
            with self.subTest(first=first), patch.object(s.time, "monotonic", side_effect=[0, 0, 7]), \
                 patch.object(s.subprocess, "run", side_effect=responses) as run, \
                 patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}), patch("builtins.print") as output:
                s.report_worker_failure(123, 1, "cs")
            self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list], [10, 3])
            self.assertIn("Coverage setup failed", str(output.call_args_list))
            if first is target:
                self.assertIn("runs/123/job/312", str(output.call_args_list))

    def test_failure_diagnostic_cli_and_slow_responses(self):
        # Only the HTTP transport is redirected. The production python -m
        # entrypoint, JSON parsing, artifact validation and subprocess run.
        sitecustomize = '''
import os, time, urllib.error, urllib.parse, urllib.request
time.sleep(float(os.environ.get("CI_TEST_CHILD_START_DELAY", "0")))
base = os.environ["CI_TEST_ENDPOINT"]
open_local = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
class GitHub:
    def open(self, request, timeout=None):
        parsed = urllib.parse.urlsplit(request.full_url)
        if parsed.path.endswith("/actions/artifacts/71/zip"):
            raise urllib.error.HTTPError(request.full_url, 302, "", {"Location": "https://example.invalid/credential-marker"}, None)
        path = parsed.path + ("?" + parsed.query if parsed.query else "")
        local = urllib.request.Request(base + path, headers=dict(request.header_items()))
        return open_local(local, timeout=timeout)
urllib.request.build_opener = lambda *args, **kwargs: GitHub()
def open_download(url, timeout=None):
    headers = dict(url.header_items()) if isinstance(url, urllib.request.Request) else {}
    local = urllib.request.Request(base + "/download", headers=headers)
    return open_local(local, timeout=timeout)
urllib.request.urlopen = open_download
'''
        scale_set = "cs-ruh-nc-n0-pr-v1"
        target = dict(id=312, run_id=123, run_attempt=1, status="completed", runner_id=9,
                      name="cs / Coverage reservation CS group 1", labels=[scale_set],
                      runner_name=scale_set + "-abc-runner-def")
        archive = BytesIO()
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as writer:
            writer.writestr("ut-coverage-status.json", json.dumps({"result": "failed", "phase_failure": [
                "phase=cs_s3_smoke status=1",
                "smoke_failed_test=TestS3FSFromSpecs/cs-s3/streaming_write",
                "smoke_signal=deadline_exceeded",
            ]}))
        original_probe, original_popen = s.run_failure_probe, subprocess.Popen
        for scenario in (None, "location", "status", "startup", 404, 503, 401, 403, 429, "retry_after"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                started, stopped, disconnect = threading.Event(), threading.Event(), threading.Event()
                started_at, requests = [], []

                class Fixture(BaseHTTPRequestHandler):
                    def do_GET(self):
                        path = self.path.split("?", 1)[0]
                        requests.append((path, self.headers.get("Authorization")))
                        is_jobs = path.endswith("/attempts/1/jobs")
                        is_download = path == "/download"
                        if is_jobs:
                            if scenario == "retry_after":
                                self.send_response(503)
                                self.send_header("Retry-After", "120")
                                self.end_headers()
                                return
                            if isinstance(scenario, int):
                                self.send_error(scenario)
                                return
                            data = json.dumps({"jobs": [target], "total_count": 1}).encode()
                        elif path.endswith("/runs/123/artifacts"):
                            name = "ut-coverage-status-group-1-attempt-1"
                            data = json.dumps({"artifacts": [{"id": 71, "name": name, "expired": False,
                                                              "size_in_bytes": len(archive.getvalue())}]}).encode()
                        elif is_download:
                            data = archive.getvalue()
                        else:
                            self.send_error(404)
                            return
                        slow = (scenario == "location" and is_jobs) or (scenario == "status" and is_download)
                        self.send_response(200)
                        self.send_header("Content-Length", "400" if slow else str(len(data)))
                        self.end_headers()
                        try:
                            if not slow:
                                self.wfile.write(data)
                                return
                            started_at.append(time.monotonic())
                            started.set()
                            for _ in range(400):
                                if stopped.wait(0.05):
                                    break
                                self.wfile.write(b"x")
                                self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            disconnect.set()

                    def log_message(self, *args):
                        pass

                server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
                server.daemon_threads = True
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                Path(directory, "sitecustomize.py").write_text(sitecustomize)
                summary = Path(directory) / "summary"
                env = {"GITHUB_STEP_SUMMARY": str(summary), "GITHUB_REPOSITORY": s.REPO,
                       "ACTIONS_TOKEN": "test-only", "COVERAGE_CS_SCALE_SET": scale_set,
                       "CI_TEST_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
                       "PYTHONPATH": directory, "http_proxy": "http://127.0.0.1:1", "no_proxy": ""}
                if isinstance(scenario, int) or scenario == "retry_after":
                    env["COVERAGE_CS_SCALE_SET"] = ""
                if scenario == "startup":
                    env["CI_TEST_CHILD_START_DELAY"] = "3"

                def spawn_ready(*args, **kwargs):
                    process = original_popen(*args, **kwargs)
                    # Isolate stalled reads from startup; the separate startup
                    # case exercises the real deadline without this handshake.
                    if scenario in ("location", "status") and args[0][-1] == scenario:
                        deadline = time.monotonic() + 30
                        while not started.wait(0.05):
                            if process.poll() is not None or time.monotonic() >= deadline:
                                process.kill()
                                process.communicate()
                                raise AssertionError("the diagnostic subprocess did not reach the server")
                    return process

                def probe(r, group, pool, part, deadline):
                    if scenario == "status" and part == "location":
                        return {"id": target["id"], "runner_name": target["runner_name"]}
                    return original_probe(r, group, pool, part, deadline)

                try:
                    with patch.dict(os.environ, env), \
                         patch.object(s, "FAILURE_DIAGNOSTIC_SECONDS", 1 if scenario == "startup" else 2 if scenario in ("location", "status") else 30), \
                         patch.object(s, "run_failure_probe", side_effect=probe), \
                         patch.object(s.subprocess, "Popen", side_effect=spawn_ready), \
                         patch("builtins.print") as output:
                        started_report = time.monotonic()
                        s.report_worker_failure(123, 1, "cs")
                        completed_at = time.monotonic()
                    if scenario == "startup":
                        self.assertFalse(requests, "startup timeout must not require an HTTP response")
                        self.assertLess(completed_at - started_report, 8)
                    elif scenario in ("location", "status"):
                        self.assertTrue(started.is_set())
                        self.assertLess(completed_at - started_at[0], 8)
                        self.assertTrue(disconnect.wait(3), "the timed-out child must release the connection")
                        if scenario == "location":
                            self.assertEqual(len(requests), 1, "the expired deadline must prevent another API call")
                    elif scenario in (None, 404, 503):
                        self.assertTrue(any(path.endswith("/attempts/1/jobs") and auth == "Bearer test-only"
                                            for path, auth in requests))
                        self.assertIn(("/download", None), requests)
                    else:
                        self.assertEqual(len(requests), 1, "denied requests must not cause another API call")
                    expected_url = s.run_url(123) + ("/job/312" if scenario in (None, "status") else "")
                    for content in (summary.read_text(), str(output.call_args_list)):
                        self.assertIn("streaming_write" if scenario in (None, 404, 503) else "worker did not pass", content)
                        self.assertIn(expected_url, content)
                        self.assertNotIn("credential-marker", content)
                    self.assertEqual(output.call_count, 1)
                finally:
                    stopped.set()
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=2)

    def test_job_details_are_rate_limited_but_child_result_is_polled_each_time(self):
        now = 0

        def advance(seconds):
            nonlocal now
            now += seconds

        finish = dict(id=123, status="completed", run_attempt=1, conclusion="success")
        with patch.dict(os.environ, dict(CHILD="123", GROUP="1", POOL="cs")), patch.object(s, "PROGRESS_INTERVAL", 60), \
             patch.object(s, "worker_attempt", side_effect=[
                 dict(id=123, run_attempt=1, status="in_progress")] * 4 + [finish]) as runs, \
             patch.object(s.time, "monotonic", side_effect=lambda: now), patch.object(s.time, "sleep", side_effect=advance), \
             patch.object(s, "worker_progress", return_value=("running", s.run_url(123))) as details, \
             patch("builtins.print"):
            s.wait()
        self.assertEqual(runs.call_count, 5)
        self.assertEqual(details.call_count, 2)


class ShortWorkerTitle(IsolatedActionsTestCase):
    def setUp(self):
        super().setUp()
        self.ticket = dict(pr=33174, parent=42, attempt=1, group=0, head="a"*40,
                           key="c"*64, title_version=2)
        self.meta = dict(id=51, repository={"full_name": s.REPO}, run_attempt=1,
                         path=".github/workflows/"+s.WORKER, event="workflow_dispatch",
                         head_branch=s.WORKER_REF, head_sha="b"*40,
                         display_title="GROUP0")
        self.marker = dict(run_id=51, run_attempt=1, status="completed", conclusion="skipped",
                           name=s.title(self.ticket, "cs")+s.IDENTITY_SUFFIX)
        # These tests isolate identity reconciliation; the selector test above
        # exercises the real first attempt-jobs read and passes its snapshot onward.
        self.first_observation = {"status": "queued"}
        self.real_observe = s.observe
        observation = patch.object(s, 'observe', return_value=self.first_observation)
        self.addCleanup(observation.stop)
        observation.start()
        self.remember = Mock()

    def dispatch(self, deadline=float("inf")):
        return s.dispatch(self.ticket, lambda _: (s.capacity.LABEL, deadline), "b"*40, deadline, remember=self.remember)

    def test_exact_identity_still_required(self):
        self.assertEqual(s.short_title(self.ticket), "GROUP0")
        self.assertEqual(s.short_title(dict(self.ticket, group=1)), "GROUP1")
        for marker, match in ((self.marker, True),
                              (dict(self.marker, run_id=52), False),
                              (dict(self.marker, conclusion="success"), False),
                              (dict(self.marker, name=s.title(dict(self.ticket, group=1), "cs")+s.IDENTITY_SUFFIX), False),
                              (dict(self.marker, name=self.marker["name"].replace("c"*64, "e"*64)), False)):
            with self.subTest(marker=marker), patch.object(s, "run", return_value=self.meta), \
                 patch.object(s, "one", return_value=dict(total_count=1, jobs=[marker])):
                if match:
                    self.assertEqual(s.child_meta(51, self.ticket, "cs", "b"*40), self.meta)
                else:
                    with self.assertRaisesRegex(ValueError, "identity"):
                        s.child_meta(51, self.ticket, "cs", "b"*40)
        legacy = dict(self.meta, display_title=s.title(self.ticket, "cs"))
        with patch.object(s, "run", return_value=legacy), patch.object(s, "one") as lookup:
            self.assertEqual(s.child_meta(51, self.ticket, "cs", "b"*40), legacy)
            lookup.assert_not_called()

    def test_dispatch_reconciles_two_identical_human_titles(self):
        other = dict(self.meta, id=52)
        wrong_marker = dict(self.marker, run_id=52, name=s.title(dict(self.ticket, parent=43), "cs")+s.IDENTITY_SUFFIX)
        def read(path):
            if "/actions/workflows/" in path:
                return {"workflow_runs": [other, self.meta]}
            return {"total_count": 1, "jobs": [wrong_marker if "/52/" in path else self.marker]}
        with patch.object(s, "parent_meta"), patch.object(s, "api", return_value=({}, 0)) as post, \
             patch.object(s, "one", side_effect=read), patch.object(s, "run", return_value=self.meta):
            self.assertEqual(self.dispatch(), (51, "cs", self.first_observation, ANY))
            post.assert_called_once()

    def test_dispatch_requests_run_id_and_checks_the_returned_worker(self):
        with patch.object(s, "parent_meta"), patch.object(s, "api", return_value=({"workflow_run_id": 51}, 0)) as post, \
             patch.object(s, "one", return_value={"total_count": 1, "jobs": [self.marker]}) as lookup, \
             patch.object(s, "run", return_value=self.meta):
            self.assertEqual(self.dispatch(), (51, "cs", self.first_observation, ANY))
            post.assert_called_once()
            self.assertIs(post.call_args.args[1]["return_run_details"], True)
            lookup.assert_called_once_with("/actions/runs/51/attempts/1/jobs?per_page=100")

    def test_dispatch_rechecks_deadline_after_parent_validation(self):
        with patch.object(s, "parent_meta") as parent, patch.object(s.time, "monotonic", return_value=10), \
             patch.object(s, "api") as post:
            with self.assertRaisesRegex(ValueError, "deadline exceeded before dispatch"):
                self.dispatch(deadline=10)
        parent.assert_called_once_with(self.ticket, deadline=10)
        post.assert_not_called()
        self.remember.assert_not_called()

    def test_late_dispatch_response_does_not_restart_selection_budget(self):
        with patch.object(s, "parent_meta"), patch.object(s.time, "monotonic", side_effect=[9, 11, 11]), \
             patch.object(s, "api", return_value=({"workflow_run_id": 51}, 0)) as post, \
             patch.object(s, "reconcile_child_meta") as lookup:
            with self.assertRaisesRegex(ValueError, "dispatch metadata window elapsed"):
                self.dispatch(deadline=10)
        post.assert_called_once()
        lookup.assert_not_called()
        self.remember.assert_called_once_with(51, "cs")

    def test_dispatch_rechecks_a_parent_that_stopped_during_cooldown(self):
        throttle = urllib.error.HTTPError("/dispatches", 429, "rate limited", {"Retry-After": "60"}, None)
        with patch.object(s, "parent_meta", side_effect=[None, ValueError("parent ended")]), \
             patch.object(s, "api", side_effect=throttle) as post, patch.object(s.time, "sleep") as sleep:
            with self.assertRaisesRegex(ValueError, "parent ended"):
                self.dispatch()
        sleep.assert_called_once_with(60)
        post.assert_called_once()
        self.remember.assert_not_called()

    def test_dispatch_waits_through_run_404_and_unready_titles_on_the_same_id(self):
        ready = dict(self.meta, display_title=s.title(self.ticket, "cs"))
        pending = dict(ready, display_title="Coverage standby single-group worker")
        untitled = {key: value for key, value in ready.items() if key != "display_title"}
        lookup_error = urllib.error.HTTPError("/actions/runs/51", 404, "not found", None, None)
        with patch.object(s, "parent_meta"), patch.object(s, "api", return_value=({"workflow_run_id": 51}, 0)) as post, \
             patch.object(s, "one", side_effect=[lookup_error, untitled, pending, ready]) as get, \
             patch.object(s.time, "sleep") as sleep, patch("builtins.print") as log:
            self.assertEqual(self.dispatch(), (51, "cs", self.first_observation, ANY))
        self.assertEqual([call.args[0] for call in get.call_args_list], ["/actions/runs/51"] * 4)
        post.assert_called_once()
        self.assertEqual(sleep.call_count, 3)
        self.assertTrue(any("HTTP 404" in call.args[0] for call in log.call_args_list))
        self.assertFalse(any(pending["display_title"] in call.args[0] for call in log.call_args_list))

    def test_dispatch_retries_transient_attempt_jobs_reads_on_returned_id(self):
        path = "/actions/runs/51/attempts/1/jobs?per_page=100"
        errors = [urllib.error.HTTPError(path, code, "not available", None, None) for code in (404, 503)]
        ready = {"total_count": 1, "jobs": [self.marker]}
        with patch.object(s, "parent_meta"), patch.object(s, "api", return_value=({"workflow_run_id": 51}, 0)) as post, \
             patch.object(s, "run", return_value=self.meta) as run, patch.object(s, "one", side_effect=[*errors, ready]) as get, \
             patch.object(s.time, "sleep") as sleep:
            self.assertEqual(self.dispatch(), (51, "cs", self.first_observation, ANY))
        self.assertEqual([call.args[0] for call in get.call_args_list], [path] * 3)
        self.assertEqual([call.args[0] for call in run.call_args_list], [51] * 3)
        post.assert_called_once()
        self.assertEqual([call.args for call in sleep.call_args_list], [(5,)] * 2)

    def test_incomplete_jobs_recover_before_identity_or_observation_is_used(self):
        reservation = dict(run_id=51, run_attempt=1, name='cs / Coverage reservation CS group 0',
                           status='in_progress', conclusion=None, labels=[s.capacity.LABEL],
                           runner_id=3, runner_name='cs-jed-nc-n1-pr-v1-abc-runner-def')
        complete = {'total_count': 2, 'jobs': [self.marker, reservation]}
        for partial in ([self.marker], [reservation]):
            post, reads = [], []

            def one(path):
                reads.append(path)
                return {'total_count': 2, 'jobs': partial} if len(reads) == 1 else complete

            def api(path, payload=None):
                self.assertIsNotNone(payload)
                post.append(path)
                return {'workflow_run_id': 51}, 0

            with self.subTest(partial=partial), patch.object(s, 'parent_meta'), patch.object(s, 'api', side_effect=api), \
                 patch.object(s, 'one', side_effect=one), patch.object(s, 'run', return_value=self.meta), \
                 patch.object(s, 'observe', side_effect=self.real_observe), patch.object(s.time, 'sleep') as sleep:
                self.assertEqual(self.dispatch(), (51, 'cs', reservation, ANY))
            self.assertEqual(len(post), 1)
            self.assertEqual(len(reads), 2)
            sleep.assert_called_once_with(5)

    def test_incomplete_or_invalid_jobs_never_establish_identity(self):
        for jobs, count in (([self.marker], 2), ([self.marker], 0), ([], 1)):
            with self.subTest(jobs=jobs, count=count), patch.object(s, 'one', return_value={
                    'jobs': jobs, 'total_count': count}):
                with self.assertRaisesRegex(s.WorkerIdentityPending, 'incomplete worker jobs response'):
                    s.identity_title(51, self.meta)
        for jobs, count in (([self.marker], 101), ([self.marker], -1), ([self.marker], True), ('bad', 1)):
            with self.subTest(jobs=jobs, count=count), patch.object(s, 'one', return_value={
                    'jobs': jobs, 'total_count': count}):
                with self.assertRaisesRegex(ValueError, 'invalid or oversized') as raised:
                    s.identity_title(51, self.meta)
                self.assertNotIsInstance(raised.exception, s.WorkerIdentityPending)

    def test_retry_backoff_respects_server_delay_and_parent_cancellation(self):
        partial = {'total_count': 2, 'jobs': [self.marker]}
        complete = {'total_count': 1, 'jobs': [self.marker]}
        path = '/actions/runs/51/attempts/1/jobs?per_page=100'
        unavailable = urllib.error.HTTPError(path, 503, 'unavailable', {'Retry-After': '40'}, None)
        now = 0
        sleeps = []

        def sleep(seconds):
            nonlocal now
            sleeps.append(seconds)
            now += seconds

        with patch.object(s, 'parent_meta'), patch.object(s, 'api', return_value=({'workflow_run_id': 51}, 0)) as post, \
             patch.object(s, 'one', side_effect=[partial] * 4 + [unavailable, complete]), \
             patch.object(s, 'run', return_value=self.meta), patch.object(s.secrets, 'randbelow', return_value=0), \
             patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
            self.assertEqual(self.dispatch(), (51, 'cs', self.first_observation, ANY))
        self.assertEqual(sleeps, [5, 5, 5, 10, 30, 10])
        post.assert_called_once()

        with patch.object(s, 'parent_meta', side_effect=[None, ValueError('parent ended')]), \
             patch.object(s, 'api', return_value=({'workflow_run_id': 51}, 0)) as post, \
             patch.object(s, 'one', return_value=partial), patch.object(s, 'run', return_value=self.meta), \
             patch.object(s.time, 'sleep') as wait:
            with self.assertRaisesRegex(ValueError, 'parent ended'):
                self.dispatch()
        post.assert_called_once()
        wait.assert_called_once_with(5)

    def test_returned_worker_404_respects_retry_after(self):
        path = '/actions/runs/51/attempts/1/jobs?per_page=100'
        for hint in ('40', 'invalid'):
            now = [0]
            missing = urllib.error.HTTPError(path, 404, 'unindexed', {'Retry-After': hint}, None)
            with self.subTest(hint=hint), patch.object(s, 'parent_meta'), \
                 patch.object(s, 'api', return_value=({'workflow_run_id': 51}, 0)) as post, \
                 patch.object(s, 'one', side_effect=[missing, {'total_count': 1, 'jobs': [self.marker]}]), \
                 patch.object(s, 'run', return_value=self.meta), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
                 patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)) as sleep:
                if hint == '40':
                    self.assertEqual(self.dispatch(), (51, 'cs', self.first_observation, ANY))
                    self.assertEqual([call.args for call in sleep.call_args_list], [(30,), (10,)])
                else:
                    with self.assertRaises(urllib.error.HTTPError):
                        self.dispatch()
                    sleep.assert_not_called()
                post.assert_called_once()

    def test_returned_worker_cooldown_preserves_liveness_and_cleanup(self):
        cases = ((404, False, 120, False), (503, False, 120, False), (404, True, 120, False),
                 (503, True, 120, False), (404, False, 900, False), (503, True, 120, True))
        for code, stopped, hint, parent_throttled in cases:
            now, reads, parents, posts = [0], [], [], []
            ticket = dict(self.ticket, source='fork/matrixone')
            meta = dict(self.meta, status='queued', conclusion=None)

            def one(path):
                if path == '/git/ref/heads/main':
                    return {'object': {'sha': 'b' * 40}}
                self.assertIn('/actions/runs/51/attempts/1/jobs', path)
                reads.append(now[0])
                if now[0] < hint:
                    raise urllib.error.HTTPError(path, code, 'unavailable', {'Retry-After': str(hint)}, None)
                marker = dict(self.marker, name=s.title(ticket, 'cs') + s.IDENTITY_SUFFIX)
                return {'total_count': 1, 'jobs': [marker]}

            def api(path, payload=None):
                posts.append(path)
                return ({'workflow_run_id': 51}, 0) if path.endswith('/dispatches') else ({}, 0)

            def parent(*_args, **_kwargs):
                parents.append(now[0])
                if parent_throttled and now[0] == 30:
                    s.rate_limit_pause(5, 0, remaining=270)
                    now[0] += 5
                if stopped and now[0] >= 30:
                    raise ValueError('parent ended')

            with self.subTest(code=code, stopped=stopped, hint=hint, parent_throttled=parent_throttled), \
                 tempfile.TemporaryDirectory() as root:
                env_file = Path(root, 'env')
                env = dict(RUNNER_TEMP=root, GITHUB_ENV=str(env_file), GITHUB_RUN_ID='42', GITHUB_RUN_ATTEMPT='1',
                           GROUP='0', PR='33174', HEAD=ticket['head'], SOURCE=ticket['source'], CHILD='',
                           COVERAGE_API_RETRY_AT='0')
                with patch.dict(os.environ, env), patch.object(s, 'parent_meta', side_effect=parent), \
                     patch.object(s, 'api', side_effect=api), patch.object(s, 'one', side_effect=one), \
                     patch.object(s, 'run', return_value=meta), patch.object(s.secrets, 'randbelow', return_value=0), \
                     patch.object(s.time, 'time', side_effect=lambda: 1000 + now[0]), \
                     patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
                     patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                    if stopped:
                        with self.assertRaisesRegex(ValueError, 'parent ended'):
                            s.reserve(ticket, lambda _: (s.capacity.LABEL, 300), 300)
                        self.assertEqual(now[0], 35 if parent_throttled else 30)
                        self.assertEqual(reads, [0])
                        self.assertTrue(Path(root, 'reservation.json').exists())
                        os.environ['COVERAGE_API_RETRY_AT'] = env_file.read_text().splitlines()[-1].split('=', 1)[1]
                        if not parent_throttled:
                            with self.assertRaises(s.WorkerReadThrottled):
                                s.revoke()
                            self.assertEqual(reads, [0])
                            now[0] = 120
                        s.revoke()
                        self.assertEqual(now[0], 120)
                        self.assertEqual(reads, [0, 120])
                        self.assertTrue(posts[-1].endswith('/51/cancel'))
                    else:
                        deadline = hint + 100
                        result = s.reserve(ticket, lambda _: (s.capacity.LABEL, deadline), deadline)
                        self.assertEqual((result[0], result[2], result[3]), (51, 'cs', self.first_observation))
                        self.assertEqual(reads, [0, hint])
                        self.assertIn(30, parents)
                        self.assertIn(90, parents)
                    self.assertEqual(sum(path.endswith('/dispatches') for path in posts), 1)

    def test_persistent_incomplete_identity_is_bounded_and_cleanup_rechecks_ownership(self):
        now, recovered = 0, False
        reads, posts = [], []
        with tempfile.TemporaryDirectory() as root:
            env = dict(GITHUB_RUN_ID='42', GITHUB_RUN_ATTEMPT='1', GROUP='0', HEAD='a'*40,
                       SOURCE='contributor/matrixone', PR='33174', COVERAGE_INITIAL_LABEL=s.capacity.LABEL,
                       RUNNER_TEMP=root, GITHUB_OUTPUT=str(Path(root, 'outputs')),
                       CHILD='', COVERAGE_API_RETRY_AT='0')

            def sleep(seconds):
                nonlocal now
                now += seconds

            def one(path):
                if path == '/git/ref/heads/main':
                    return {'object': {'sha': 'b'*40}}
                self.assertEqual(path, '/actions/runs/51/attempts/1/jobs?per_page=100')
                reads.append(now)
                if not recovered:
                    return {'total_count': 2, 'jobs': [self.marker]}
                receipt = json.loads(Path(root, 'reservation.json').read_text())
                marker = dict(self.marker, name=s.title(receipt['ticket'], 'cs') + s.IDENTITY_SUFFIX)
                return {'total_count': 1, 'jobs': [marker]}

            def api(path, payload=None):
                posts.append(path)
                return ({'workflow_run_id': 51}, now) if path.endswith('/dispatches') else ({}, now)

            with patch.dict(os.environ, env, clear=False), patch.object(s, 'parent_meta'), \
                 patch.object(s, 'one', side_effect=one), patch.object(s, 'api', side_effect=api), \
                 patch.object(s, 'run', return_value=dict(self.meta, status='queued')), \
                 patch.object(s.secrets, 'randbelow', return_value=0), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                with self.assertRaisesRegex(ValueError, 'incomplete worker jobs response.*no worker granted'):
                    s.choose()
                self.assertLessEqual(len(reads), 9)
                self.assertGreaterEqual(now, 110)
                self.assertFalse(Path(root, 'grant.json').exists())
                self.assertFalse(Path(root, 'outputs').exists())
                self.assertTrue(Path(root, 'reservation.json').exists())
                with self.assertRaisesRegex(TimeoutError, 'worker metadata did not recover'):
                    s.revoke()
                self.assertEqual(len(posts), 1)
                self.assertLessEqual(len(reads), 17)
                recovered = True
                s.revoke()
            self.assertTrue(posts[0].endswith('/dispatches'))
            self.assertEqual(posts[1:], ['/actions/runs/51/cancel'])

    def test_204_discovery_retries_the_same_incomplete_worker_without_redispatch(self):
        jobs_read = []

        def one(path):
            if '/actions/workflows/' in path:
                return {'workflow_runs': [self.meta]}
            jobs_read.append(path)
            return {'total_count': 2 if len(jobs_read) == 1 else 1, 'jobs': [self.marker]}

        with patch.object(s, 'parent_meta'), patch.object(s, 'api', return_value=({}, 0)) as post, \
             patch.object(s, 'one', side_effect=one), patch.object(s, 'run', return_value=self.meta), \
             patch.object(s.time, 'sleep') as sleep:
            self.assertEqual(self.dispatch(), (51, 'cs', self.first_observation, ANY))
        post.assert_called_once()
        self.remember.assert_called_once_with(51, 'cs')
        self.assertEqual(len(jobs_read), 3)
        sleep.assert_called_once_with(5)

    def test_reservation_storage_failure_never_grants_or_redispatches(self):
        for returned_id, operation in ((False, 'write'), (False, 'replace'), (True, 'write'), (True, 'replace')):
            ticket = dict(self.ticket)
            original_write, original_replace = Path.write_text, Path.replace

            def one(path):
                if path == '/git/ref/heads/main':
                    return {'object': {'sha': 'b' * 40}}
                if '/actions/workflows/' in path:
                    return {'workflow_runs': [self.meta]}
                marker = dict(self.marker, name=s.title(ticket, 'cs') + s.IDENTITY_SUFFIX)
                return {'total_count': 1, 'jobs': [marker]}

            def write(path, *args, **kwargs):
                if operation == 'write' and path.name == 'reservation.tmp':
                    raise OSError('injected disk failure')
                return original_write(path, *args, **kwargs)

            def replace(path, *args, **kwargs):
                if operation == 'replace' and path.name == 'reservation.tmp':
                    raise OSError('injected disk failure')
                return original_replace(path, *args, **kwargs)

            response = {'workflow_run_id': 51} if returned_id else {}
            with self.subTest(returned_id=returned_id, operation=operation), tempfile.TemporaryDirectory() as root, \
                 patch.dict(os.environ, {'RUNNER_TEMP': root}), patch.object(s, 'parent_meta'), \
                 patch.object(s, 'api', return_value=(response, 0)) as post, patch.object(s, 'one', side_effect=one), \
                 patch.object(Path, 'write_text', new=write), patch.object(Path, 'replace', new=replace):
                with self.assertRaisesRegex(RuntimeError, 'persist worker reservation; no worker granted') as error:
                    s.reserve(ticket, lambda _: (s.capacity.LABEL, float('inf')), float('inf'))
                self.assertIsInstance(error.exception.__cause__, OSError)
                self.assertFalse(Path(root, 'reservation.json').exists())
                self.assertFalse(Path(root, 'grant.json').exists())
            post.assert_called_once()

    def test_204_unindexed_candidate_does_not_block_other_workers(self):
        other = dict(self.meta, id=52)
        for code, hint, persistent in ((404, '40', False), (404, '40', True),
                (404, 'invalid', True), (408, '40', True), (503, '40', False), (503, '40', True)):
            requests = []
            self.remember.reset_mock()

            def one(path):
                requests.append(path)
                if '/actions/workflows/' in path:
                    return {'workflow_runs': [other, self.meta]}
                if '/52/' in path:
                    if persistent or requests.count(path) == 1:
                        raise urllib.error.HTTPError(path, code, 'unavailable', {'Retry-After': hint}, None)
                    return {'total_count': 0, 'jobs': []}
                return {'total_count': 1, 'jobs': [self.marker]}

            with self.subTest(code=code, hint=hint, persistent=persistent), patch.object(s, 'parent_meta'), \
                 patch.object(s, 'api', return_value=({}, 0)) as post, patch.object(s, 'one', side_effect=one), \
                 patch.object(s, 'run', return_value=self.meta), patch.object(s.time, 'sleep') as sleep:
                self.assertEqual(self.dispatch(), (51, 'cs', self.first_observation, ANY))
            post.assert_called_once()
            self.remember.assert_called_once_with(51, 'cs')
            sleep.assert_not_called()
            self.assertEqual(sum('/52/' in path for path in requests), 1)

    def test_204_narrow_quota_preserves_scan_progress_and_revalidates_the_worker(self):
        reservation = dict(run_id=51, run_attempt=1, name='cs / Coverage reservation CS group 0',
                           status='queued', conclusion=None, labels=[s.capacity.LABEL], runner_id=0, runner_name='')
        for quota, target_first, outcome in ((2, False, 'success'), (2, True, 'success'),
                (3, False, 'success'), (2, True, 'duplicate'), (2, False, 'parent stopped')):
            now, counts, reads = [0], {}, []
            other = dict(self.meta, id=52)
            other_ticket = self.ticket if outcome == 'duplicate' else dict(self.ticket, parent=43)
            other_marker = dict(self.marker, run_id=52, name=s.title(other_ticket, 'cs') + s.IDENTITY_SUFFIX)
            candidates = [self.meta, other] if target_first else [other, self.meta]
            self.remember.reset_mock()

            def request(kind):
                period = int(now[0] // 5)
                counts[period] = counts.get(period, 0) + 1
                status = 200 if counts[period] <= quota else 429
                reads.append((now[0], kind, status))
                if status == 429:
                    raise urllib.error.HTTPError('/actions', 429, 'limited', {'Retry-After': '5'}, None)

            def one(path):
                if '/actions/workflows/' in path:
                    request('list')
                    return {'workflow_runs': candidates}
                if '/52/' in path:
                    request('other jobs')
                    return {'total_count': 1, 'jobs': [other_marker]}
                request('selected jobs')
                return {'total_count': 2, 'jobs': [self.marker, reservation]}

            def parent(*_args, **_kwargs):
                request('parent')
                if outcome == 'parent stopped' and now[0] >= 10:
                    raise ValueError('parent stopped')

            def run(_):
                request('selected run')
                return self.meta

            def sleep(seconds):
                now[0] += seconds

            with self.subTest(quota=quota, target_first=target_first, outcome=outcome), \
                 patch.object(s, 'parent_meta', side_effect=parent), patch.object(s, 'api', return_value=({}, 0)) as post, \
                 patch.object(s, 'one', side_effect=one), patch.object(s, 'run', side_effect=run), \
                 patch.object(s, 'observe', side_effect=self.real_observe), patch.object(s.secrets, 'randbelow', return_value=0), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), patch.object(s.time, 'sleep', side_effect=sleep):
                if outcome == 'success':
                    self.assertEqual(self.dispatch(deadline=1000), (51, 'cs', reservation, ANY))
                    self.remember.assert_called_once_with(51, 'cs')
                    # Discovery and final revalidation use distinct snapshots;
                    # identity and observation share the latter.
                    self.assertEqual(sum(kind == 'selected jobs' and status == 200 for _, kind, status in reads), 2)
                    self.assertLessEqual(now[0], 60)
                else:
                    with self.assertRaisesRegex(ValueError, 'duplicate dispatch' if outcome == 'duplicate' else outcome):
                        self.dispatch(deadline=1000)
                    if outcome == 'duplicate':
                        self.remember.assert_not_called()
                    else:
                        # The discovered worker remains owned by cleanup;
                        # dispatch never returns it for admission.
                        self.remember.assert_called_once_with(51, 'cs')
            post.assert_called_once()
            self.assertLess(now[0], 1000)
            for (at, _, status), (next_at, _, _) in zip(reads, reads[1:]):
                if status == 429:
                    self.assertGreaterEqual(next_at - at, 5, reads)

    def test_204_refreshes_the_page_after_a_throttled_scan_completes(self):
        now, listings = [0], []
        other = dict(self.meta, id=52)
        marker = dict(self.marker, run_id=52, name=s.title(dict(self.ticket, parent=43), 'cs') + s.IDENTITY_SUFFIX)

        def one(path):
            if '/actions/workflows/' in path:
                listings.append(now[0])
                return {'workflow_runs': [other] + ([self.meta] if now[0] >= 5 else [])}
            if '/52/' in path:
                if now[0] == 0:
                    raise urllib.error.HTTPError(path, 429, 'limited', {'Retry-After': '5'}, None)
                return {'total_count': 1, 'jobs': [marker]}
            return {'total_count': 1, 'jobs': [self.marker]}

        with patch.object(s, 'parent_meta'), patch.object(s, 'api', return_value=({}, 0)) as post, \
             patch.object(s, 'one', side_effect=one), patch.object(s, 'run', return_value=self.meta), \
             patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
            self.assertEqual(self.dispatch(deadline=100), (51, 'cs', self.first_observation, ANY))
        self.assertEqual(listings, [0, 10])
        self.remember.assert_called_once_with(51, 'cs')
        post.assert_called_once()

    def test_204_advances_past_unready_candidates_with_a_narrow_quota(self):
        for state in ('empty', 'incomplete', 'pending marker', '404'):
            now, counts, reads = [0], {}, []
            other_ids = range(52, 64) if state == 'empty' else (52, 53)
            others = [dict(self.meta, id=n) for n in other_ids]
            self.remember.reset_mock()

            def request(name):
                period = int(now[0] // 5)
                counts[period] = counts.get(period, 0) + 1
                if counts[period] > 2:
                    raise urllib.error.HTTPError('/actions', 429, 'limited', {'Retry-After': '5'}, None)
                reads.append(name)

            def one(path):
                if '/actions/workflows/' in path:
                    request('list')
                    return {'workflow_runs': others + [self.meta]}
                candidate = int(path.split('/')[3])
                request(candidate)
                if candidate == 51:
                    return {'total_count': 1, 'jobs': [self.marker]}
                if state == '404':
                    raise urllib.error.HTTPError(path, 404, 'not yet indexed', None, None)
                if state == 'empty':
                    return {'total_count': 0, 'jobs': []}
                if state == 'incomplete':
                    return {'total_count': 1, 'jobs': []}
                marker = dict(self.marker, run_id=candidate, status='queued', conclusion=None)
                return {'total_count': 1, 'jobs': [marker]}

            def parent(*_args, **_kwargs):
                request('parent')

            def run(_candidate):
                request('worker')
                return self.meta

            with self.subTest(state=state), patch.object(s, 'parent_meta', side_effect=parent), \
                 patch.object(s, 'api', return_value=({}, 0)) as post, patch.object(s, 'one', side_effect=one), \
                 patch.object(s, 'run', side_effect=run), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
                 patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                self.assertEqual(self.dispatch(deadline=100), (51, 'cs', self.first_observation, ANY))
            self.assertTrue(all(reads.count(n) == 1 for n in other_ids))
            self.assertEqual(reads.count(51), 2)
            self.remember.assert_called_once_with(51, 'cs')
            post.assert_called_once()

    def test_204_scans_many_candidates_with_a_narrow_quota(self):
        now, counts, reads = [0], {}, []
        others = [dict(self.meta, id=n) for n in range(52, 64)]

        def request(kind):
            period = int(now[0] // 5)
            counts[period] = counts.get(period, 0) + 1
            status = 200 if counts[period] <= 2 else 429
            reads.append((now[0], kind, status))
            if status == 429:
                raise urllib.error.HTTPError('/actions', 429, 'limited', {'Retry-After': '5'}, None)

        def one(path):
            if '/actions/workflows/' in path:
                request('list')
                return {'workflow_runs': others + [self.meta]}
            run_id = int(path.split('/')[3])
            request(f'jobs {run_id}')
            ticket = self.ticket if run_id == 51 else dict(self.ticket, parent=run_id)
            marker = dict(self.marker, run_id=run_id, name=s.title(ticket, 'cs') + s.IDENTITY_SUFFIX)
            return {'total_count': 1, 'jobs': [marker]}

        def parent(*_args, **_kwargs):
            request('parent')

        def run(_):
            request('worker')
            return self.meta

        with patch.object(s, 'parent_meta', side_effect=parent), patch.object(s, 'api', return_value=({}, 0)) as post, \
             patch.object(s, 'one', side_effect=one), patch.object(s, 'run', side_effect=run), \
             patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
            self.assertEqual(self.dispatch(deadline=600), (51, 'cs', self.first_observation, ANY))
        self.assertLess(now[0], 120)
        self.assertEqual(sum(kind == 'list' and status == 200 for _, kind, status in reads), 1)
        self.assertEqual(sum(kind.startswith('jobs ') and kind != 'jobs 51' and status == 200
                             for _, kind, status in reads), 12)
        self.remember.assert_called_once_with(51, 'cs')
        post.assert_called_once()

    def test_204_keeps_candidate_cooldown_through_a_global_throttle(self):
        others = [dict(self.meta, id=52), dict(self.meta, id=53)]
        now, reads = 0, []

        def sleep(seconds):
            nonlocal now
            now += seconds

        def one(path):
            reads.append((now, path))
            if '/actions/workflows/' in path:
                return {'workflow_runs': others + [self.meta]}
            if '/52/' in path:
                raise urllib.error.HTTPError(path, 404, 'unavailable', {'Retry-After': '40'}, None)
            if '/53/' in path:
                if now == 0:
                    raise urllib.error.HTTPError(path, 429, 'limited', {'Retry-After': '5'}, None)
                return {'total_count': 0, 'jobs': []}
            return {'total_count': 1, 'jobs': [self.marker]}

        with patch.object(s, 'parent_meta'), patch.object(s, 'api', return_value=({}, 0)) as post, \
             patch.object(s, 'one', side_effect=one), patch.object(s, 'run', return_value=self.meta), \
             patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
            self.assertEqual(self.dispatch(), (51, 'cs', self.first_observation, ANY))
        self.assertEqual([at for at, path in reads if '/52/' in path], [0])
        self.assertEqual([at for at, path in reads if '/53/' in path], [0, 5])
        self.assertEqual(now, 5)
        post.assert_called_once()

    def test_204_keeps_candidate_cooldown_if_the_run_disappears_and_reappears(self):
        now, reads, pages = [0], [], []
        other = dict(self.meta, id=52)

        def one(path):
            if '/actions/workflows/' in path:
                pages.append(now[0])
                return {'workflow_runs': [other] if now[0] != 5 else []}
            reads.append(now[0])
            if now[0] < 40:
                raise urllib.error.HTTPError(path, 404, 'unavailable', {'Retry-After': '40'}, None)
            marker = dict(self.marker, run_id=52)
            return {'total_count': 1, 'jobs': [marker]}

        scan = {'candidates': None, 'retry_until': {}, 'identities': {}, 'deferred': set(), 'consecutive_5xx': 0}
        with patch.object(s, 'one', side_effect=one), patch.object(s.time, 'monotonic', side_effect=lambda: now[0]):
            for now[0] in (0, 5, 10):
                self.assertIsNone(s.find_dispatched_worker(self.ticket, 'cs', 'recent', scan)[0])
            self.assertEqual(scan['retry_until'], {52: 40})
            now[0] = 40
            self.assertEqual(s.find_dispatched_worker(self.ticket, 'cs', 'recent', scan)[0], 52)
        self.assertEqual(pages, [0, 5, 10, 40])
        self.assertEqual(reads, [0, 40])

    def test_204_candidate_cooldown_capacity_fails_closed(self):
        scan = {'candidates': [dict(self.meta, id=52)], 'retry_until': {53: 40, 54: 40},
                'identities': {}, 'deferred': set(), 'consecutive_5xx': 0}
        error = urllib.error.HTTPError('/jobs', 404, 'unavailable', {'Retry-After': '40'}, None)
        with patch.object(s, 'MAX_DISCOVERY_RECORDS', 2), patch.object(s, 'one', side_effect=error), \
             patch.object(s.time, 'monotonic', return_value=0):
            with self.assertRaisesRegex(ValueError, 'too many active candidate cooldowns; no worker granted'):
                s.find_dispatched_worker(self.ticket, 'cs', 'recent', scan)
        self.assertEqual(scan['retry_until'], {53: 40, 54: 40})

        scan = {'candidates': [dict(self.meta, id=52)], 'retry_until': {}, 'identities': {53: 'a', 54: 'b'},
                'deferred': set(), 'consecutive_5xx': 0}
        marker = dict(self.marker, run_id=52)
        with patch.object(s, 'MAX_DISCOVERY_RECORDS', 2), \
             patch.object(s, 'one', return_value={'total_count': 1, 'jobs': [marker]}):
            with self.assertRaisesRegex(ValueError, 'too many verified candidate identities; no worker granted'):
                s.find_dispatched_worker(self.ticket, 'cs', 'recent', scan)
        self.assertEqual(scan['identities'], {53: 'a', 54: 'b'})

    def test_204_unrelated_or_unknown_cooldown_has_bounded_discovery(self):
        for verified_other in (False, True):
            now, reads = [0], []
            other = dict(self.meta, id=52)
            other_ticket = dict(self.ticket, parent=43)
            marker = dict(self.marker, run_id=52, name=s.title(other_ticket, 'cs') + s.IDENTITY_SUFFIX)
            self.remember.reset_mock()

            def one(path):
                if '/actions/workflows/' in path:
                    if verified_other and 0 < now[0] < 10:
                        return {'workflow_runs': []}
                    return {'workflow_runs': [other]}
                reads.append(now[0])
                if verified_other and now[0] == 0:
                    return {'total_count': 1, 'jobs': [marker]}
                raise urllib.error.HTTPError(path, 503, 'unavailable', {'Retry-After': '1800'}, None)

            with self.subTest(verified_other=verified_other):
                with patch.object(s, 'parent_meta'), patch.object(s, 'api', return_value=({}, 0)) as post, \
                     patch.object(s, 'one', side_effect=one), patch.object(s.secrets, 'randbelow', return_value=0), \
                     patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
                     patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                    with self.assertRaisesRegex(ValueError, 'no worker granted|dispatch not reconciled'):
                        self.dispatch(deadline=5040)
                self.assertLessEqual(now[0], 120 if verified_other else 240)
                self.assertEqual(reads, [0])
                self.remember.assert_not_called()
                post.assert_called_once()

    def test_204_multiple_service_errors_pause_probes_and_check_parent(self):
        others = [dict(self.meta, id=n) for n in (52, 53)]
        cases = ((('40', '60'), 0, 5, False), (('40', '60'), 0, 5, True),
                 ((None, None), 0, 5, False), (('invalid', None), 0, 5, False),
                 (('60', '10'), 20, 25, False))
        for hints, second_latency, ready_at, stopped in cases:
            now, reads = [0], []
            self.remember.reset_mock()

            def one(path):
                if '/actions/workflows/' in path:
                    return {'workflow_runs': others + [self.meta]}
                candidate = int(path.split('/')[3])
                reads.append((now[0], candidate))
                if candidate in (52, 53):
                    if candidate == 53:
                        now[0] += second_latency
                    hint = hints[candidate - 52]
                    raise urllib.error.HTTPError(path, 503, 'unavailable',
                                                 {'Retry-After': hint} if hint else None, None)
                return {'total_count': 1, 'jobs': [self.marker]}

            def parent(*_args, **_kwargs):
                if stopped and now[0] > 0:
                    raise ValueError('parent stopped')

            with self.subTest(hints=hints, latency=second_latency, stopped=stopped), \
                 patch.object(s, 'parent_meta', side_effect=parent), \
                 patch.object(s, 'api', return_value=({}, 0)) as post, patch.object(s, 'one', side_effect=one), \
                 patch.object(s, 'run', return_value=self.meta), patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
                 patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                if stopped:
                    with self.assertRaisesRegex(ValueError, 'parent stopped'):
                        self.dispatch(deadline=200)
                    self.remember.assert_not_called()
                else:
                    self.assertEqual(self.dispatch(deadline=200), (51, 'cs', self.first_observation, ANY))
                    self.remember.assert_called_once_with(51, 'cs')
            self.assertEqual(reads[:2], [(0, 52), (0, 53)])
            self.assertTrue(all(at >= ready_at for at, candidate in reads if candidate == 51))
            self.assertEqual(now[0], ready_at)
            post.assert_called_once()

    def test_204_scans_past_multiple_failed_candidates_with_bounded_probes(self):
        for count, hint, maximum in ((2, '120', 10), (4, '60', 30), (20, '60', 350)):
            now, reads = [0], []
            self.remember.reset_mock()
            others = [dict(self.meta, id=n) for n in range(52, 52 + count)]

            def one(path):
                if '/actions/workflows/' in path:
                    return {'workflow_runs': others + [self.meta]}
                candidate = int(path.split('/')[3])
                reads.append((now[0], candidate))
                if candidate != 51:
                    raise urllib.error.HTTPError(path, 503, 'unavailable', {'Retry-After': hint}, None)
                return {'total_count': 1, 'jobs': [self.marker]}

            with self.subTest(count=count, hint=hint):
                with patch.object(s, 'parent_meta'), patch.object(s, 'api', return_value=({}, 0)) as post, \
                     patch.object(s, 'one', side_effect=one), patch.object(s, 'run', return_value=self.meta), \
                     patch.object(s.secrets, 'randbelow', return_value=0), \
                     patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
                     patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                    self.assertEqual(self.dispatch(deadline=1000), (51, 'cs', self.first_observation, ANY))
                self.assertLessEqual(now[0], maximum)
                self.assertEqual([candidate for _, candidate in reads], list(range(52, 52 + count)) + [51, 51])
                self.assertTrue(all(sum(at == second for at, candidate in reads if candidate != 51) <= 2
                                    for second, candidate in reads if candidate != 51))
                self.remember.assert_called_once_with(51, 'cs')
                post.assert_called_once()

    def test_204_retries_a_candidate_after_its_long_server_cooldown(self):
        cases = ((404, 120, False, 0), (503, 120, False, 0), (404, 900, False, 0),
                 (404, 900, True, 0), (404, 120, True, 10), (404, 900, True, 10))
        for code, hint, disappears, reappear_delay in cases:
            now, reads, pages = [0], [], []
            self.remember.reset_mock()

            def one(path):
                if '/actions/workflows/' in path:
                    pages.append(now[0])
                    if disappears and 0 < now[0] < hint + reappear_delay:
                        return {'workflow_runs': []}
                    return {'workflow_runs': [self.meta]}
                reads.append(now[0])
                if now[0] < hint:
                    raise urllib.error.HTTPError(path, code, 'unavailable', {'Retry-After': str(hint)}, None)
                return {'total_count': 1, 'jobs': [self.marker]}

            with self.subTest(code=code, hint=hint, disappears=disappears, reappear_delay=reappear_delay):
                with patch.object(s, 'parent_meta'), patch.object(s, 'api', return_value=({}, 0)) as post, \
                     patch.object(s, 'one', side_effect=one), patch.object(s, 'run', return_value=self.meta), \
                     patch.object(s.secrets, 'randbelow', return_value=0), \
                     patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
                     patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                    if hint > 120:
                        with self.assertRaisesRegex(ValueError, 'no worker granted'):
                            self.dispatch(deadline=1000)
                    else:
                        self.assertEqual(self.dispatch(deadline=1000), (51, 'cs', self.first_observation, ANY))
                if hint > 120:
                    self.assertEqual(reads, [0])
                    self.assertLessEqual(now[0], 240)
                    self.assertLessEqual(len(pages), 20)
                    self.remember.assert_not_called()
                else:
                    self.assertEqual(reads[0], 0)
                    self.assertGreaterEqual(reads[1], hint + reappear_delay)
                    self.assertLessEqual(reads[1], hint + reappear_delay + 30)
                    self.assertEqual(reads[1:], [reads[1], reads[1]])
                    self.remember.assert_called_once_with(51, 'cs')
                post.assert_called_once()

    def test_204_repeated_short_cooldown_does_not_extend_discovery_without_bound(self):
        now, reads = [0], []

        def one(path):
            if '/actions/workflows/' in path:
                return {'workflow_runs': [self.meta]}
            reads.append(now[0])
            raise urllib.error.HTTPError(path, 404, 'unavailable', {'Retry-After': '5'}, None)

        with patch.object(s, 'parent_meta'), patch.object(s, 'api', return_value=({}, 0)) as post, \
             patch.object(s, 'one', side_effect=one), patch.object(s.secrets, 'randbelow', return_value=0), \
             patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
            with self.assertRaisesRegex(ValueError, 'no worker granted'):
                self.dispatch(deadline=1000)
        self.assertGreaterEqual(len(reads), s.DISPATCH_METADATA_POLLS)
        self.assertLessEqual(len(reads), s.DISPATCH_METADATA_POLLS + 1)
        self.assertLess(now[0], 150)
        self.remember.assert_not_called()
        post.assert_called_once()

    def test_204_unrelated_short_cooldowns_do_not_exhaust_the_target_budget(self):
        for hint, incomplete, max_other_reads in ((120, False, 12), (120, True, 12)):
            now, reads = [0], []
            other = dict(self.meta, id=52)
            self.remember.reset_mock()

            def one(path):
                if '/actions/workflows/' in path:
                    return {'workflow_runs': [self.meta, other]}
                candidate = int(path.split('/')[3])
                reads.append((now[0], candidate))
                if candidate == 52:
                    raise urllib.error.HTTPError(path, 404, 'unavailable', {'Retry-After': '5'}, None)
                if now[0] < hint:
                    raise urllib.error.HTTPError(path, 404, 'unavailable', {'Retry-After': str(hint)}, None)
                if incomplete and len([at for at, ident in reads if ident == 51 and at >= hint]) == 2:
                    return {'total_count': 2, 'jobs': [self.marker]}
                return {'total_count': 1, 'jobs': [self.marker]}

            with self.subTest(hint=hint, incomplete=incomplete):
                with patch.object(s, 'parent_meta'), patch.object(s, 'api', return_value=({}, 0)) as post, \
                     patch.object(s, 'one', side_effect=one), patch.object(s, 'run', return_value=self.meta), \
                     patch.object(s.secrets, 'randbelow', return_value=0), \
                     patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
                     patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                    self.assertEqual(self.dispatch(deadline=1000), (51, 'cs', self.first_observation, ANY))
                expected = [0, hint, hint] + ([hint + 5] if incomplete else [])
                self.assertEqual([at for at, candidate in reads if candidate == 51], expected)
                self.assertLessEqual(sum(candidate == 52 for _, candidate in reads), max_other_reads)
                self.remember.assert_called_once_with(51, 'cs')
                post.assert_called_once()

    def test_204_probe_pacing_still_honors_a_confirmed_global_throttle(self):
        now, reads = [0], []
        others = [dict(self.meta, id=n) for n in (52, 53, 54)]

        def one(path):
            if '/actions/workflows/' in path:
                return {'workflow_runs': others + [self.meta]}
            candidate = int(path.split('/')[3])
            reads.append((now[0], candidate))
            if candidate in (52, 53):
                raise urllib.error.HTTPError(path, 503, 'unavailable', {'Retry-After': '60'}, None)
            if candidate == 54 and now[0] < 45:
                raise urllib.error.HTTPError(path, 429, 'limited', {'Retry-After': '40'}, None)
            return {'total_count': 1, 'jobs': [self.marker]} if candidate == 51 else {'total_count': 0, 'jobs': []}

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'GITHUB_ENV': str(Path(tmp, 'env'))}), \
             patch.object(s, 'parent_meta'), patch.object(s, 'api', return_value=({}, 0)) as post, \
             patch.object(s, 'one', side_effect=one), patch.object(s, 'run', return_value=self.meta), \
             patch.object(s.time, 'time', side_effect=lambda: 1000 + now[0]), \
             patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
            self.assertEqual(self.dispatch(deadline=200), (51, 'cs', self.first_observation, ANY))
            self.assertEqual(float(Path(tmp, 'env').read_text().strip().split('=', 1)[1]), 1045)
        self.assertEqual(reads, [(0, 52), (0, 53), (5, 54), (45, 54), (45, 51), (45, 51)])
        self.remember.assert_called_once_with(51, 'cs')
        post.assert_called_once()

    def test_204_paced_scan_still_rejects_a_duplicate_worker(self):
        now, reads = [0], []
        others = [dict(self.meta, id=n) for n in (52, 53, 54, 55)]
        duplicate = dict(self.meta, id=60)
        duplicate_marker = dict(self.marker, run_id=60)

        def one(path):
            if '/actions/workflows/' in path:
                return {'workflow_runs': [self.meta] + others + [duplicate]}
            candidate = int(path.split('/')[3])
            reads.append(candidate)
            if candidate in (52, 53, 54, 55):
                raise urllib.error.HTTPError(path, 503, 'unavailable', {'Retry-After': '60'}, None)
            return {'total_count': 1, 'jobs': [duplicate_marker if candidate == 60 else self.marker]}

        with patch.object(s, 'parent_meta'), patch.object(s, 'api', return_value=({}, 0)) as post, \
             patch.object(s, 'one', side_effect=one), patch.object(s.secrets, 'randbelow', return_value=0), \
             patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
            with self.assertRaisesRegex(ValueError, 'duplicate dispatch'):
                self.dispatch(deadline=200)
        self.assertEqual(reads, [51, 52, 53, 54, 55, 60])
        self.remember.assert_not_called()
        post.assert_called_once()

    def test_204_successful_probe_prevents_unnecessary_service_pause(self):
        others = [dict(self.meta, id=n) for n in (52, 53, 54)]
        reads = []

        def one(path):
            if '/actions/workflows/' in path:
                return {'workflow_runs': others + [self.meta]}
            candidate = int(path.split('/')[3])
            reads.append(candidate)
            if candidate in (52, 54):
                raise urllib.error.HTTPError(path, 503, 'unavailable', {'Retry-After': '60'}, None)
            return {'total_count': 1, 'jobs': [self.marker]} if candidate == 51 else {'total_count': 0, 'jobs': []}

        with patch.object(s, 'parent_meta'), patch.object(s, 'api', return_value=({}, 0)) as post, \
             patch.object(s, 'one', side_effect=one), patch.object(s, 'run', return_value=self.meta), \
             patch.object(s.time, 'sleep') as sleep:
            self.assertEqual(self.dispatch(), (51, 'cs', self.first_observation, ANY))
        self.assertEqual(reads, [52, 53, 54, 51, 51])
        self.remember.assert_called_once_with(51, 'cs')
        post.assert_called_once()
        sleep.assert_not_called()

    def test_204_treats_exhausted_quota_on_a_404_as_global(self):
        other = dict(self.meta, id=52)
        for headers, delay in (({'Retry-After': '40', 'X-RateLimit-Remaining': '0'}, 40),
                               ({'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': '1040'}, 40),
                               ({'Retry-After': '5', 'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': '1040'}, 40),
                               ({'Retry-After': 'invalid', 'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': '1040'}, 60),
                               ({'Retry-After': '40', 'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': 'invalid'}, 60)):
            now, reads = 0, []

            def sleep(seconds):
                nonlocal now
                now += seconds

            def one(path):
                reads.append((now, path))
                if '/actions/workflows/' in path:
                    return {'workflow_runs': [other, self.meta]}
                if '/52/' in path:
                    if now == 0:
                        raise urllib.error.HTTPError(path, 404, 'unavailable', headers, None)
                    return {'total_count': 0, 'jobs': []}
                return {'total_count': 1, 'jobs': [self.marker]}

            with self.subTest(headers=headers), tempfile.TemporaryDirectory() as tmp, \
                 patch.dict(os.environ, {'GITHUB_ENV': str(Path(tmp, 'env'))}), patch.object(s, 'parent_meta'), \
                 patch.object(s, 'api', return_value=({}, 0)) as post, \
                 patch.object(s, 'one', side_effect=one), patch.object(s, 'run', return_value=self.meta), \
                 patch.object(s.time, 'time', side_effect=lambda: 1000 + now), \
                 patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
                self.assertEqual(self.dispatch(), (51, 'cs', self.first_observation, ANY))
                self.assertEqual(float(Path(tmp, 'env').read_text().strip().split('=', 1)[1]), 1000 + delay)
            self.assertEqual([at for at, path in reads if '/52/' in path], [0, delay])
            self.assertTrue(all(at >= delay for at, path in reads if '/51/' in path))
            post.assert_called_once()

    def test_204_candidate_retry_after_is_relative_to_each_response(self):
        others = [dict(self.meta, id=52), dict(self.meta, id=53)]
        now, reads = 0, []

        def sleep(seconds):
            nonlocal now
            now += seconds

        def one(path):
            nonlocal now
            if '/actions/workflows/' in path:
                return {'workflow_runs': others + ([self.meta] if now >= 130 else [])}
            if '/52/' in path:
                reads.append((now, 52))
                if now == 0:
                    raise urllib.error.HTTPError(path, 404, 'unavailable',
                                                 {'Retry-After': 'Thu, 01 Jan 1970 00:18:40 GMT'}, None)
                return {'total_count': 0, 'jobs': []}
            if '/53/' in path:
                if now == 0:
                    now = 20  # The second HTTP response took 20 seconds.
                reads.append((now, 53))
                if now < 130:
                    raise urllib.error.HTTPError(path, 404, 'unavailable', {'Retry-After': '110'}, None)
                return {'total_count': 0, 'jobs': []}
            return {'total_count': 1, 'jobs': [self.marker]}

        with patch.object(s, 'parent_meta'), patch.object(s, 'api', return_value=({}, 0)), \
             patch.object(s, 'one', side_effect=one), patch.object(s, 'run', return_value=self.meta), \
             patch.object(s, 'DISPATCH_METADATA_POLLS', 40), patch.object(s.secrets, 'randbelow', return_value=0), \
             patch.object(s.time, 'time', side_effect=lambda: 1000 + now), \
             patch.object(s.time, 'monotonic', side_effect=lambda: now), patch.object(s.time, 'sleep', side_effect=sleep):
            self.assertEqual(self.dispatch(deadline=300), (51, 'cs', self.first_observation, ANY))
        first = [at for at, candidate in reads if candidate == 52]
        self.assertEqual(len(first), 3)
        self.assertEqual((first[0], first[-1]), (0, 130))
        self.assertGreaterEqual(first[1], 120)
        self.assertEqual([at for at, candidate in reads if candidate == 53], [20, 130])

    def test_204_candidate_scan_stops_at_the_reconciliation_deadline(self):
        others = [dict(self.meta, id=candidate) for candidate in (52, 53, 54, 55)]
        now, reads = 0, []

        def one(path):
            nonlocal now
            if '/actions/workflows/' in path:
                return {'workflow_runs': others + [self.meta]}
            reads.append((now, path))
            now += 30
            raise urllib.error.HTTPError(path, 404, 'unavailable', {'Retry-After': '40'}, None)

        with patch.object(s, 'parent_meta'), patch.object(s, 'api', return_value=({}, 0)) as post, \
             patch.object(s, 'one', side_effect=one), patch.object(s.time, 'monotonic', side_effect=lambda: now):
            with self.assertRaisesRegex(s.AdmissionDeadlineExceeded, 'deadline exceeded'):
                self.dispatch(deadline=300)
        self.assertEqual(now, 120)
        self.assertFalse(any('/51/' in path for _, path in reads))
        self.remember.assert_not_called()
        post.assert_called_once()

    def test_selector_does_not_publish_a_grant_after_persistent_404_or_wrong_title(self):
        for problem in ("run 404", "wrong long title"):
            now = [0]
            def run_metadata(run_id):
                self.assertEqual(run_id, 51)
                if problem == "run 404":
                    raise urllib.error.HTTPError("/actions/runs/51", 404, "not found", None, None)
                # A canonical-looking title from a different parent cannot grant this worker.
                return dict(self.meta, display_title=s.title(dict(self.ticket, parent=43), "cs"))

            with self.subTest(problem=problem), tempfile.TemporaryDirectory() as root:
                env = dict(GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="1", GROUP="0", HEAD="a"*40,
                           SOURCE="contributor/matrixone", PR="33174", COVERAGE_INITIAL_LABEL=s.capacity.LABEL,
                           RUNNER_TEMP=root, GITHUB_OUTPUT=str(Path(root, "outputs")))
                with patch.dict(os.environ, env), patch.object(s, "parent_meta"), patch.object(s, "observe") as observe, \
                     patch.object(s, "api", return_value=({"workflow_run_id": 51}, 0)) as post, \
                     patch.object(s, "one", return_value={"object": {"sha": "b"*40}}) as branch, \
                     patch.object(s, "run", side_effect=run_metadata) as run, \
                     patch.object(s.secrets, 'randbelow', return_value=0), \
                     patch.object(s.time, 'monotonic', side_effect=lambda: now[0]), \
                     patch.object(s.time, 'sleep', side_effect=lambda delay: now.__setitem__(0, now[0] + delay)) as sleep:
                    with self.assertRaisesRegex(ValueError, r"worker 51 metadata not verified.*no worker granted"):
                        s.choose()
                self.assertGreater(run.call_count, 0)
                self.assertLessEqual(run.call_count, s.DISPATCH_METADATA_POLLS)
                self.assertEqual(sleep.call_count, run.call_count - 1)
                self.assertLessEqual(now[0], s.DISPATCH_METADATA_POLLS * s.WORKER_METADATA_POLL_SECONDS)
                post.assert_called_once()
                self.assertTrue(post.call_args.args[0].endswith("/dispatches"))
                branch.assert_called_once_with("/git/ref/heads/main")
                observe.assert_not_called()
                self.assertFalse(Path(root, "grant.json").exists())
                self.assertFalse(Path(root, "outputs").exists())

    def test_dispatch_does_not_retry_forbidden_or_invalid_identity(self):
        wrong_marker = dict(self.marker, name=s.title(dict(self.ticket, parent=43), "cs") + s.IDENTITY_SUFFIX)
        for reason in ("run 403", "wrong run envelope", "wrong short-title marker", "wrong revision"):
            meta = dict(self.meta)
            if reason == "wrong run envelope":
                meta["head_branch"] = "other"
            if reason == "wrong revision":
                meta.update(head_sha="e"*40, display_title=s.title(self.ticket, "cs"))
            result = urllib.error.HTTPError("/actions/runs/51", 403, "forbidden", None, None) if reason == "run 403" else meta
            with self.subTest(reason=reason), patch.object(s, "parent_meta"), \
                 patch.object(s, "api", return_value=({"workflow_run_id": 51}, 0)) as post, \
                 patch.object(s, "run", side_effect=[result]) as run, patch.object(s, "one", return_value={
                     "jobs": [wrong_marker], "total_count": 1}), patch.object(s.time, "sleep") as sleep:
                if reason == "run 403":
                    with self.assertRaises(urllib.error.HTTPError) as exc:
                        self.dispatch()
                    self.assertEqual(exc.exception.code, 403)
                    exc.exception.close()
                elif reason == "wrong revision":
                    with self.assertRaises(s.DispatchRevisionChanged):
                        self.dispatch()
                else:
                    with self.assertRaisesRegex(ValueError, "dedicated worker identity mismatch"):
                        self.dispatch()
                run.assert_called_once_with(51)
                post.assert_called_once()
                sleep.assert_not_called()

    def test_dispatch_204_honors_discovery_cooldown_before_identifying_the_run(self):
        ready = dict(self.meta, display_title=s.title(self.ticket, "cs"))
        throttle = urllib.error.HTTPError("/runs", 429, "limited", {"Retry-After": "300"}, None)
        with patch.object(s, "parent_meta") as parent, patch.object(s, "api", return_value=({}, 0)) as post, \
             patch.object(s, "one", side_effect=[throttle, {"workflow_runs": [ready]}]), \
             patch.object(s, "run", return_value=ready), patch.object(s.time, "sleep") as sleep:
            self.assertEqual(self.dispatch(), (51, "cs", self.first_observation, ANY))
        post.assert_called_once()
        self.remember.assert_called_once_with(51, "cs")
        self.assertEqual(parent.call_count, 2)
        sleep.assert_called_once_with(300)

    def test_dispatch_204_sticks_with_previously_verified_id_after_404(self):
        ready = dict(self.meta, display_title=s.title(self.ticket, "cs"))
        missing = urllib.error.HTTPError("/actions/runs/51", 404, "not found", None, None)
        with patch.object(s, "parent_meta"), patch.object(s, "api", return_value=({}, 0)) as post, \
             patch.object(s, "one", return_value={"workflow_runs": [ready]}) as find, \
             patch.object(s, "run", side_effect=[missing, ready]) as run, patch.object(s.time, "sleep") as sleep:
            self.assertEqual(self.dispatch(), (51, "cs", self.first_observation, ANY))
        post.assert_called_once()
        find.assert_called_once()
        self.assertEqual([call.args[0] for call in run.call_args_list], [51, 51])
        sleep.assert_called_once_with(5)

    def test_dispatch_retries_a_queued_marker_for_the_returned_id(self):
        queued = dict(self.marker, status="queued", conclusion=None)
        with patch.object(s, "parent_meta"), patch.object(s, "api", return_value=({"workflow_run_id": 51}, 0)) as post, \
             patch.object(s, "one", side_effect=[{"total_count": 1, "jobs": [m]} for m in (queued, self.marker)]), \
             patch.object(s, "run", return_value=self.meta), patch.object(s.time, "sleep") as sleep:
            self.assertEqual(self.dispatch(), (51, "cs", self.first_observation, ANY))
            post.assert_called_once()
            sleep.assert_called_once_with(5)
        for changes in (dict(run_id=90), dict(run_attempt=2), dict(conclusion="success")):
            with self.subTest(changes=changes), patch.object(s, "one", return_value={
                     "total_count": 1, "jobs": [{**queued, **changes}]}):
                with self.assertRaisesRegex(ValueError, "invalid worker identity marker") as err:
                    s.identity_title(51, self.meta)
                self.assertNotIsInstance(err.exception, s.WorkerIdentityPending)

    def test_204_dispatch_ignores_unindexed_same_title_but_rejects_verified_duplicates(self):
        other = dict(self.meta, id=52)
        for state in ("missing", "queued", "vanished", "service unavailable", "forbidden", "duplicate"):
            def read(path):
                if "/actions/workflows/" in path:
                    return {"workflow_runs": [other, self.meta]}
                if "/52/" in path:
                    errors = {"vanished": 404, "service unavailable": 503, "forbidden": 403}
                    if state in errors:
                        raise urllib.error.HTTPError(path, errors[state], state, None, None)
                    if state == "missing":
                        return {"total_count": 0, "jobs": []}
                    marker = dict(self.marker, run_id=52)
                    if state == "queued":
                        marker.update(status="queued", conclusion=None)
                    return {"total_count": 1, "jobs": [marker]}
                return {"total_count": 1, "jobs": [self.marker]}

            with self.subTest(state=state), patch.object(s, "parent_meta"), \
                 patch.object(s, "api", return_value=({}, 0)) as post, patch.object(s, "one", side_effect=read), \
                 patch.object(s, "run", return_value=self.meta) as metadata, patch.object(s.time, "sleep") as sleep:
                if state == "duplicate":
                    with self.assertRaisesRegex(ValueError, "duplicate dispatch"):
                        self.dispatch()
                    metadata.assert_not_called()
                elif state == "forbidden":
                    with self.assertRaisesRegex(urllib.error.HTTPError, "403"):
                        self.dispatch()
                    metadata.assert_not_called()
                else:
                    self.assertEqual(self.dispatch(), (51, "cs", self.first_observation, ANY))
                    metadata.assert_called_once_with(51)
                post.assert_called_once()
                sleep.assert_not_called()
