"""
Tests for the Apple Music download path: the fixed `download` AppleScript,
time-bounded polling/copy, progress messages, the YouTube fallback, and
job persistence across restarts. Music.app and Telegram are mocked; the
generated AppleScript is compiled for real with osacompile when available
(that alone catches the old -2741 "startdownload" syntax error).

Run:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import telegram_bot as tb  # noqa: E402

CHAT = 111


def _done(out='', err='', rc=0):
    return subprocess.CompletedProcess(['osascript'], rc, out, err)


class FakeMusic:
    """Stands in for tb._run_bounded: answers osascript calls by script kind.

    snapshot is Music's player state as the snapshot script reports it;
    nudge_out is what the muted-play script returns; `fetch_after_nudge`
    makes the file appear only once a nudge has run."""

    def __init__(self, trigger, locations, cloud='matched', snapshot=None,
                 nudge_out='ok|||', fetch_after_nudge=False):
        self.trigger = trigger              # stdout of the trigger script
        self.locations = list(locations)    # successive `location` answers ('' = not yet)
        self.cloud = cloud
        self.snapshot = snapshot or {}
        self.nudge_out = nudge_out
        self.fetch_after_nudge = fetch_after_nudge
        self.scripts = []
        self.kinds = []
        self.fetched = False

    def __call__(self, cmd, timeout):
        if cmd[0] != 'osascript':
            raise AssertionError(f'unexpected command {cmd}')
        script = cmd[2]
        self.scripts.append(script)
        if 'download t' in script and 'return "download|||"' in script:
            self.kinds.append('trigger')
            return self.trigger if isinstance(self.trigger, subprocess.CompletedProcess) \
                else _done(self.trigger)
        if 'player snapshot' in script:
            self.kinds.append('snapshot')
            s = {'state': 'stopped', 'mute': 'false', 'pid': '', 'pos': '0', 'airplay': ''}
            s.update(self.snapshot)
            return _done('|||'.join([s['state'], s['mute'], s['pid'], s['pos'], s['airplay']]))
        if 'muted nudge' in script:
            self.kinds.append('nudge')
            if isinstance(self.nudge_out, BaseException):
                raise self.nudge_out
            if isinstance(self.nudge_out, subprocess.CompletedProcess):
                return self.nudge_out
            self.fetched = self.nudge_out == 'ok|||'
            return _done(self.nudge_out)
        if 'restore player' in script:
            self.kinds.append('restore')
            return _done('')
        self.kinds.append('location')
        if self.fetch_after_nudge and not self.fetched:
            return _done(f'{self.cloud}|||')
        loc = self.locations.pop(0) if len(self.locations) > 1 else self.locations[0]
        return _done(f'{self.cloud}|||{loc}')

    def script(self, kind):
        return next(s for s, k in zip(self.scripts, self.kinds) if k == kind)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s


class AmDownloadTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.patches = [mock.patch.object(tb.time, 'monotonic', self.clock.monotonic),
                        mock.patch.object(tb.time, 'sleep', self.clock.sleep),
                        mock.patch.object(tb, '_activity_logger', None),
                        mock.patch.object(tb, '_error_logger', None)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_uses_download_command_and_polls_location(self):
        music = FakeMusic('download|||', ['', '', '', '/Music/Media/Seek and Destroy.m4a'])
        with mock.patch.object(tb, '_run_bounded', music):
            path = tb.am_download('10407', 'Seek and Destroy', 'Metallica')
        self.assertEqual(path, '/Music/Media/Seek and Destroy.m4a')
        self.assertIn('download t', music.scripts[0])
        self.assertNotIn('startdownload', ''.join(music.scripts))
        self.assertIn('whose database id is 10407', music.scripts[0])

    def test_already_local_returns_without_polling(self):
        music = FakeMusic('local|||/Music/Media/x.m4a', [''])
        with mock.patch.object(tb, '_run_bounded', music):
            self.assertEqual(tb.am_download('5'), '/Music/Media/x.m4a')
        self.assertEqual(len(music.scripts), 1)

    def test_progress_every_30s_then_timeout(self):
        notes = []
        music = FakeMusic('download|||', [''])
        with mock.patch.object(tb, '_run_bounded', music):
            with self.assertRaises(tb.AMError) as cm:
                tb.am_download('7', on_progress=notes.append)
        self.assertIn(f'{tb.AM_DOWNLOAD_TIMEOUT // 60} minutes', str(cm.exception))
        self.assertIn('matched', str(cm.exception))
        self.assertEqual(notes[0], '⬇️ Still downloading from Apple Music (30s)…')
        self.assertEqual(notes[1], '🔇 Nudging Music to fetch it (muted)…')
        self.assertTrue(all('Still downloading' in n for n in notes[2:]))
        self.assertEqual(music.kinds.count('nudge'), 1, 'nudge exactly once')

    def test_music_not_answering_fails_fast(self):
        def hang(cmd, timeout):
            raise subprocess.TimeoutExpired(cmd, timeout)
        with mock.patch.object(tb, '_run_bounded', hang):
            with self.assertRaises(tb.AMError) as cm:
                tb.am_download('7')
        self.assertIn("didn't answer", str(cm.exception))

    def test_download_error_nudges_immediately(self):
        music = FakeMusic('error|||-1728 cannot download', ['/Music/Media/y.m4a'],
                          fetch_after_nudge=True)
        with mock.patch.object(tb, '_run_bounded', music):
            self.assertEqual(tb.am_download('9'), '/Music/Media/y.m4a')
        self.assertEqual(music.kinds[:4], ['trigger', 'snapshot', 'nudge', 'restore'])

    def test_download_error_and_nudge_skipped_fails_with_reason(self):
        music = FakeMusic('error|||-1728 x', [''], snapshot={'airplay': 'Living Room TV'})
        with mock.patch.object(tb, '_run_bounded', music):
            with self.assertRaises(tb.AMError) as cm:
                tb.am_download('9')
        self.assertIn('Living Room TV', str(cm.exception))
        self.assertNotIn('nudge', music.kinds)


class NudgeTests(unittest.TestCase):
    """The muted-play nudge after AM_NUDGE_AFTER seconds with no file."""
    setUp = AmDownloadTests.setUp
    tearDown = AmDownloadTests.tearDown

    def run_download(self, **kw):
        notes = []
        music = FakeMusic('download|||', ['/Music/Media/rocky.m4a'], fetch_after_nudge=True, **kw)
        with mock.patch.object(tb, '_run_bounded', music):
            try:
                result = tb.am_download('15247', on_progress=notes.append)
            except tb.AMError as e:
                result = e
        return music, notes, result

    def test_nudges_after_60s_muted_and_file_lands(self):
        music, notes, path = self.run_download()
        self.assertEqual(path, '/Music/Media/rocky.m4a')
        self.assertIn('🔇 Nudging Music to fetch it (muted)…', notes)
        # nudge happens only after ~60s of polling, not before
        polls_before = music.kinds.index('snapshot')
        self.assertGreaterEqual(polls_before * tb.AM_POLL_INTERVAL, tb.AM_NUDGE_AFTER)
        nudge = music.script('nudge')
        self.assertLess(nudge.index('set mute to true'), nudge.index('play t'), 'muted before playing')
        self.assertLess(nudge.index('current AirPlay devices'), nudge.index('play t'))
        self.assertIn('stop', nudge)
        self.assertEqual(music.kinds[music.kinds.index('nudge') + 1], 'restore')

    def test_never_touches_sound_volume(self):
        music, _, _ = self.run_download(snapshot={'state': 'paused', 'pid': 'ABCDEF0123456789'})
        self.assertFalse(any('sound volume' in s for s in music.scripts))

    def test_restores_paused_track_position_and_mute(self):
        music, _, _ = self.run_download(snapshot={'state': 'paused', 'mute': 'false',
                                                  'pid': 'ABCDEF0123456789', 'pos': '83.5'})
        r = music.script('restore')
        self.assertIn('whose persistent ID is "ABCDEF0123456789"', r)
        self.assertIn('pause', r)
        self.assertIn('set player position to 83.5', r)
        self.assertTrue(r.rstrip().endswith('set mute to false\nend tell'), 'mute restored last')

    def test_keeps_music_muted_if_it_was_muted(self):
        music, _, _ = self.run_download(snapshot={'mute': 'true'})
        self.assertIn('set mute to true', music.script('restore'))

    def test_stopped_player_is_not_resumed(self):
        music, _, _ = self.run_download(snapshot={'state': 'stopped', 'pid': 'ABCDEF01'})
        self.assertNotIn('play pt', music.script('restore'))

    def test_bad_persistent_id_is_not_put_in_a_script(self):
        music, _, _ = self.run_download(snapshot={'state': 'paused', 'pid': 'x" & do shell script "y'})
        self.assertNotIn('do shell script', music.script('restore'))

    def test_skips_when_airplaying_to_tv(self):
        music, notes, err = self.run_download(snapshot={'airplay': 'Living Room TV'})
        self.assertIsInstance(err, tb.AMError)
        self.assertNotIn('nudge', music.kinds)
        self.assertNotIn('restore', music.kinds)
        self.assertIn('Living Room TV', str(err))
        self.assertTrue(any('didn\'t nudge' in n and 'Living Room TV' in n for n in notes))
        self.assertIn("I didn't nudge it because Music is sending audio to Living Room TV", str(err))

    def test_skips_when_music_is_playing(self):
        music, _, err = self.run_download(snapshot={'state': 'playing'})
        self.assertIsInstance(err, tb.AMError)
        self.assertNotIn('nudge', music.kinds)
        self.assertIn('already playing', str(err))

    def test_airplay_switched_on_between_snapshot_and_play(self):
        music, _, err = self.run_download(nudge_out='airplay|||Living Room TV')
        self.assertIsInstance(err, tb.AMError)
        self.assertIn('restore', music.kinds, 'restore still runs')
        self.assertIn('Living Room TV', str(err))

    def test_restore_runs_even_if_nudge_hangs(self):
        music, _, err = self.run_download(nudge_out=subprocess.TimeoutExpired('osascript', 20))
        self.assertIn('restore', music.kinds)
        self.assertIsInstance(err, tb.AMError)   # never fetched → times out cleanly

    def test_airplay_check_fails_closed(self):
        for script in (tb._am_player_snapshot.__code__.co_consts, tb._am_nudge.__code__.co_consts):
            src = ''.join(c for c in script if isinstance(c, str))
            self.assertIn("couldn't check", src)

    def test_failed_play_says_it_tried_with_error_code(self):
        music, notes, err = self.run_download(nudge_out=_done(
            '', '319:323: execution error: Music got an error: An error of type 9038 has occurred. (9038)', 1))
        self.assertIsInstance(err, tb.AMError)
        self.assertIn("I tried a muted play to nudge it, but Music wouldn't play the track (error 9038).",
                      str(err))
        self.assertNotIn("didn't nudge", str(err))
        self.assertTrue(any(n.startswith('⬇️ Still waiting — I tried a muted play') for n in notes))

    def test_nudges_only_once(self):
        music = FakeMusic('download|||', [''])
        with mock.patch.object(tb, '_run_bounded', music):
            with self.assertRaises(tb.AMError):
                tb.am_download('1')
        self.assertEqual(music.kinds.count('nudge'), 1)

    def test_invalid_id(self):
        with self.assertRaises(tb.AMError):
            tb.am_download('not-a-number')

    @unittest.skipUnless(shutil.which('osacompile'), 'osacompile not available')
    def test_generated_applescript_compiles(self):
        """Compile (not run) every script against Music's real dictionary.
        The old `startdownload t` fails here with -2741."""
        music = FakeMusic('download|||', ['/p.m4a'], fetch_after_nudge=True,
                          snapshot={'state': 'paused', 'pid': 'ABCDEF01', 'pos': '12.5'})
        with mock.patch.object(tb, '_run_bounded', music):
            tb.am_download('1')
        self.assertEqual({'trigger', 'location', 'snapshot', 'nudge', 'restore'}, set(music.kinds))
        with tempfile.TemporaryDirectory() as d:
            for i, script in enumerate(set(music.scripts)):
                src, out = Path(d) / f'{i}.applescript', Path(d) / f'{i}.scpt'
                src.write_text(script)
                r = subprocess.run(['osacompile', '-o', str(out), str(src)],
                                   capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0, f'{r.stderr}\n---\n{script}')


class BoundedCopyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(tb, 'TEMP_DIR', self.tmp / 'out'),
                        mock.patch.object(tb, '_error_logger', None)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_run_bounded_kills_a_hung_child(self):
        t0 = time.time()
        with self.assertRaises(subprocess.TimeoutExpired):
            tb._run_bounded(['/bin/sleep', '30'], 0.5)
        self.assertLess(time.time() - t0, 5)

    def test_copy_works(self):
        src = self.tmp / 'Seek and Destroy.m4a'
        src.write_bytes(b'audio')
        dest = tb.am_copy_to_temp(str(src), 'Seek and Destroy', 'Metallica')
        self.assertEqual(Path(dest).name, 'Metallica - Seek and Destroy.m4a')
        self.assertEqual(Path(dest).read_bytes(), b'audio')

    def test_copy_blocked_by_privacy_prompt_fails_with_instructions(self):
        def hang(cmd, timeout):
            raise subprocess.TimeoutExpired(cmd, timeout)
        with mock.patch.object(tb, '_run_bounded', hang):
            with self.assertRaises(tb.AMError) as cm:
                tb.am_copy_to_temp('/Music/x.m4a', 'X')
        self.assertIn('timed out', str(cm.exception))
        self.assertIn('Media & Apple Music', str(cm.exception))

    def test_copy_permission_denied(self):
        with mock.patch.object(tb, '_run_bounded', lambda c, t: _done(
                err='cp: /Music/x.m4a: Operation not permitted', rc=1)):
            with self.assertRaises(tb.AMError) as cm:
                tb.am_copy_to_temp('/Music/x.m4a', 'X')
        self.assertIn('Privacy & Security', str(cm.exception))


class _BotHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cwd = os.getcwd()
        os.chdir(self.tmp)
        (self.tmp / 'yoto_token.json').write_text(json.dumps({'access_token': 'x'}))
        self.sent = []
        self.msg_id = 500
        self.patches = [
            mock.patch.object(tb, 'TOKEN_FILE', self.tmp / 'yoto_token.json'),
            mock.patch.object(tb, 'JOBS_FILE', self.tmp / 'bot_jobs.json'),
            mock.patch.object(tb, 'RECENT_PLAYLISTS_FILE', self.tmp / 'recent.json'),
            mock.patch.object(tb, 'PENDING_FILE', self.tmp / 'pending.json'),
            mock.patch.object(tb, '_allowed_send_ids', set()),
            mock.patch.object(tb, '_activity_logger', None),
            mock.patch.object(tb, '_error_logger', None),
            mock.patch.object(tb, 'tg_request', self._tg),
            mock.patch.object(tb, 'backup_track', lambda *a, **k: None),
        ]
        for p in self.patches:
            p.start()
        tb._AM_FALLBACKS.clear()
        tb.pending_matches.clear()
        self._drain()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self._drain()
        tb.pending_matches.clear()
        os.chdir(self.cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _drain(self):
        while not tb._JOB_QUEUE.empty():
            tb._JOB_QUEUE.get_nowait()
            tb._JOB_QUEUE.task_done()

    def _tg(self, token, method, payload=None, timeout=35):
        self.sent.append((method, payload))
        self.msg_id += 1
        return {'ok': True, 'result': {'message_id': self.msg_id}}

    def texts(self):
        return [p['text'] for m, p in self.sent if m in ('sendMessage', 'editMessageText')]


CARD = {'cardId': '5c5Pm', 'title': 'Elijah Rocks'}
SEEK = {'id': '10407', 'title': 'Seek and Destroy', 'artist': 'Metallica', 'cloud_status': 'matched'}
FUEL = {'id': '20001', 'title': 'Fuel', 'artist': 'Metallica', 'cloud_status': 'matched'}


class AmJobTests(_BotHarness):
    def test_success_edits_one_progress_message_through_each_stage(self):
        def download(tid, title='', artist='', on_progress=None):
            on_progress('⬇️ Still downloading from Apple Music (30s)…')
            return '/Music/Media/Seek.m4a'
        with mock.patch.object(tb, 'am_download', download), \
                mock.patch.object(tb, 'am_copy_to_temp', return_value='/tmp/seek.m4a'), \
                mock.patch.object(tb, '_upload_core', return_value=(True, '')) as up, \
                mock.patch.object(tb._ProgressMessage, 'MIN_INTERVAL', 0):
            tb._process_job({'bot_token': 'T', 'chat_id': CHAT, 'card': CARD,
                             'am_pending_tracks': [SEEK]})
        up.assert_called_once()
        self.assertEqual(up.call_args.args[:3], ('/tmp/seek.m4a', 'Seek and Destroy', CARD))
        sends = [p for m, p in self.sent if m == 'sendMessage']
        self.assertEqual(len(sends), 1, 'one progress message, edited in place')
        edits = [p['text'].split('\n', 1)[1] for m, p in self.sent if m == 'editMessageText']
        self.assertEqual(edits, ['⬇️ Downloading from Apple Music…',
                                 '⬇️ Still downloading from Apple Music (30s)…',
                                 '📁 Found the file, copying…',
                                 '⏫ Uploading to Yoto…',
                                 '✅ Added to *Elijah Rocks*'])
        first_id = 501
        self.assertTrue(all(p['message_id'] == first_id for m, p in self.sent if m == 'editMessageText'))

    def test_failure_offers_youtube_and_next_track_still_runs(self):
        def download(tid, title='', artist='', on_progress=None):
            if tid == '10407':
                raise tb.AMError('Copying from the Music library timed out. ' + tb._AM_PERMISSION_HELP)
            return '/Music/Media/Fuel.m4a'
        with mock.patch.object(tb, 'am_download', download), \
                mock.patch.object(tb, 'am_copy_to_temp', return_value='/tmp/fuel.m4a'), \
                mock.patch.object(tb, '_upload_core', return_value=(True, '')) as up:
            tb._process_job({'bot_token': 'T', 'chat_id': CHAT, 'card': CARD,
                             'am_pending_tracks': [SEEK, FUEL]})
        self.assertEqual([c.args[1] for c in up.call_args_list], ['Fuel'])
        texts = self.texts()
        self.assertTrue(any('❌ Copying from the Music library timed out' in t for t in texts))
        offer = next(p for m, p in self.sent if m == 'sendMessage' and 'YouTube instead' in p['text'])
        data = offer['reply_markup']['inline_keyboard'][0][0]['callback_data']
        self.assertTrue(data.startswith('amyt:'))
        self.assertLessEqual(len(data.encode()), 64)

        with mock.patch.object(tb, '_do_youtube_search') as yt:
            tb._handle_am_youtube_fallback('T', CHAT, CHAT, 9, data)
        self.assertEqual(yt.call_args.args[4:6], ('Seek and Destroy Metallica', 'Elijah Rocks'))
        with mock.patch.object(tb, '_do_youtube_search') as yt:
            tb._handle_am_youtube_fallback('T', CHAT, CHAT, 9, data)   # second tap
        yt.assert_not_called()

    def test_fallback_button_routed_from_polling_loop(self):
        tb._AM_FALLBACKS['abc'] = {'query': 'Fuel Metallica', 'playlist': 'Elijah Rocks'}

        class Stop(BaseException):
            pass
        served = []

        def tg(token, method, payload=None, timeout=35):
            if method == 'getUpdates':
                if served:
                    raise Stop()
                served.append(1)
                return {'result': [{'update_id': 1, 'callback_query': {
                    'id': 'q', 'from': {'id': CHAT}, 'data': 'amyt:abc',
                    'message': {'message_id': 3, 'chat': {'id': CHAT}}}}]}
            return {'ok': True, 'result': {}}
        with mock.patch.object(tb, 'tg_request', tg), \
                mock.patch.object(tb, '_do_youtube_search') as yt, \
                mock.patch.object(tb, '_ensure_job_worker', lambda: None), \
                mock.patch.object(tb, 'OFFSET_FILE', self.tmp / 'off.json'), \
                mock.patch.object(tb, 'RESTART_ACK_FILE', self.tmp / 'ack.json'), \
                mock.patch.object(tb, 'ACTIVITY_LOG_FILE', self.tmp / 'a.log'), \
                mock.patch.object(tb, 'ERROR_LOG_FILE', self.tmp / 'e.log'):
            with self.assertRaises(Stop):
                tb.run_telegram_bot({'telegram_bot_token': 'T', 'owner_chat_id': CHAT,
                                     'allowed_user_ids': [CHAT]})
        yt.assert_called_once()


class JobPersistenceTests(_BotHarness):
    def test_queued_job_saved_without_token_and_removed_when_done(self):
        tb._enqueue_job({'bot_token': 'SECRET-BOT-TOKEN', 'chat_id': CHAT, 'card': CARD,
                         'am_pending_tracks': [SEEK]})
        saved = json.loads((self.tmp / 'bot_jobs.json').read_text())
        self.assertEqual(len(saved), 1)
        self.assertNotIn('bot_token', saved[0])
        self.assertNotIn('SECRET-BOT-TOKEN', (self.tmp / 'bot_jobs.json').read_text())
        job = tb._JOB_QUEUE.get_nowait()
        tb._JOB_QUEUE.task_done()
        tb._job_finished(job)
        self.assertEqual(json.loads((self.tmp / 'bot_jobs.json').read_text()), [])

    def test_resume_after_restart_and_drop_after_two_resumes(self):
        (self.tmp / 'bot_jobs.json').write_text(json.dumps([
            {'job_id': 'a1', 'chat_id': CHAT, 'card': CARD, 'am_pending_tracks': [SEEK]},
            {'job_id': 'b2', 'chat_id': CHAT, 'card': CARD, 'am_pending_tracks': [FUEL],
             'resumes': 2},
        ]))
        self.assertEqual(tb._resume_saved_jobs('BOT'), 1)
        job = tb._JOB_QUEUE.get_nowait()
        tb._JOB_QUEUE.task_done()
        self.assertEqual((job['job_id'], job['bot_token'], job['resumes']), ('a1', 'BOT', 1))
        self.assertTrue(tb._JOB_QUEUE.empty())
        self.assertEqual([j['job_id'] for j in json.loads((self.tmp / 'bot_jobs.json').read_text())],
                         ['a1'])
        self.assertTrue(any('Resuming a job' in t for t in self.texts()))

    def test_worker_marks_job_finished_even_if_it_crashes(self):
        tb._enqueue_job({'bot_token': 'T', 'chat_id': CHAT, 'card': CARD, 'am_pending_tracks': []})
        job = tb._JOB_QUEUE.get_nowait()
        tb._JOB_QUEUE.task_done()
        tb._JOB_QUEUE.put(job)
        tb._JOB_QUEUE.put(None)   # second item makes the worker loop crash out below

        def process(j):
            if j is None:
                raise SystemExit
            raise RuntimeError('boom')
        with mock.patch.object(tb, '_process_job', process):
            with self.assertRaises(SystemExit):
                tb._job_worker()
        self.assertEqual(json.loads((self.tmp / 'bot_jobs.json').read_text()), [])


if __name__ == '__main__':
    unittest.main()


class AmSearchAlertTests(unittest.TestCase):
    """The /find alert must match the real failure: a timeout is not a denial."""

    def setUp(self):
        self.p = [mock.patch.object(tb, '_error_logger', None)]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()

    def _search(self, run):
        with mock.patch.object(tb.subprocess, 'run', run):
            self.assertIsNone(tb.am_search('fuel'))
        return tb._am_failure_alert('fuel')

    def test_timeout_is_not_reported_as_denied(self):
        def run(*a, **k):
            raise subprocess.TimeoutExpired('osascript', 15)
        msg = self._search(run)
        self.assertEqual(tb._am_last_failure, 'timeout')
        self.assertIn("didn't respond", msg)
        self.assertNotIn('-1743', msg)
        self.assertIn(tb._TCC_CLIENT_NAME, msg)

    def test_denial_gives_search_based_steps_and_no_terminal_advice(self):
        msg = self._search(lambda *a, **k: subprocess.CompletedProcess(
            a, 1, '', 'execution error: Not authorized to send Apple events to Music. (-1743)'))
        self.assertEqual(tb._am_last_failure, 'denied')
        self.assertIn('type *Automation* in the search field', msg)
        self.assertIn(f'Find *{tb._TCC_CLIENT_NAME}*', msg)
        self.assertNotIn('Terminal first', msg)
        self.assertIn("won't help", msg)

    def test_success_clears_failure(self):
        tb._am_last_failure = 'timeout'
        with mock.patch.object(tb.subprocess, 'run', lambda *a, **k: subprocess.CompletedProcess(
                a, 0, '1|||Fuel|||Metallica|||Reload|||matched\n', '')):
            self.assertEqual(len(tb.am_search('fuel')), 1)
        self.assertEqual(tb._am_last_failure, '')

    def test_client_name_matches_the_running_interpreter(self):
        self.assertEqual(tb._TCC_CLIENT_NAME, f'python{sys.version_info[0]}.{sys.version_info[1]}')
