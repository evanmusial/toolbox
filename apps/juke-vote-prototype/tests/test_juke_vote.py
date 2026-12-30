import asyncio
import base64
import json
import os
import random
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx

from adapters import BrowserAdapter, HttpAdapter, UncertainVote, VoteError, fill_email_prompt, resolve_live_song
from model import ConfigError, Control, load_har_template, read_control, write_control
from juke_vote import TokenProvider, choose_nomination, failure_requires_stop, scoped_storage_state


EVENT_URL = "https://juke.band/example/11-15-2026/song-request"


def fake_token(email: str | None) -> str:
    claims = {"sub": "test-subject", "exp": int(time.time()) + 3600}
    if email:
        claims['email'] = email
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
    return 'header.' + payload + '.signature'


def fake_har(path: Path):
    tip_body = {
        "authId": "test-auth", "amount_subtotal": 0, "amount_total": 0,
        "amount_earned": 0, "artist": "Old Artist", "bandId": "band-1",
        "createdAt": "2026-11-15T12:00:00.000Z", "customerEmail": "test@example.com",
        "customerName": "Tester", "dedication": None, "eventId": "event-1",
        "gigId": "gig-1", "songId": "song-old", "songName": "Old Song",
        "status": "unplayed", "type": "boost", "votes": 1,
        "uniqueSessionId": "session-1", "paymentCollected": True,
        "userId": "user-1", "optIntoEmails": False, "authToken": fake_token(None),
    }
    grouped = {"gigId": "gig-1", "requests": [
        {"name": "Old Song", "artist": "Old Artist", "songId": "song-old", "votes": 4}
    ]}
    entries = [
        {"request": {"method": "GET",
                     "url": "https://jukeremote.com/tips/grouped?gigId=gig-1&initiatedAt=old&authToken=expired-token&sid=session-1"},
         "response": {"content": {"text": json.dumps(grouped)}}},
        {"startedDateTime": "2026-11-15T12:00:00.000Z",
         "request": {"method": "POST", "url": "https://jukeremote.com/tip?sid=session-1",
                     "headers": [{"name": "Referer", "value": "https://juke.band/"}],
                     "postData": {"text": json.dumps(tip_body)}},
         "response": {"status": 200}},
    ]
    path.write_text(json.dumps({"log": {"entries": entries}}))


class ModelTests(unittest.TestCase):
    def test_failure_policy_skips_isolated_attempts_and_stops_on_repeated_errors(self):
        self.assertFalse(failure_requires_stop('browser_submission_unconfirmed', [True, False], 1, True))
        self.assertTrue(failure_requires_stop('browser_submission_unconfirmed', [False] * 5, 5, True))
        self.assertTrue(failure_requires_stop('browser_submission_unconfirmed', [True, False] * 10, 1, True))
        self.assertFalse(failure_requires_stop('browser_submission_unconfirmed', [True] * 11 + [False] * 9, 1, True))
        self.assertTrue(failure_requires_stop('browser_http_429', [True] * 19 + [False], 1, True))
        self.assertTrue(failure_requires_stop('event_closed', [False], 1, True))
        self.assertTrue(failure_requires_stop('browser_submission_unconfirmed', [False], 1, False))

    def test_guest_capture_can_supply_counts_but_not_http_replay(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'guest.har'
            fake_har(path)
            data = json.loads(path.read_text())
            request = data['log']['entries'][-1]['request']
            body = json.loads(request['postData']['text'])
            body.pop('authToken')
            request['postData']['text'] = json.dumps(body)
            request['url'] = 'https://jukeremote.com/tip'
            path.write_text(json.dumps(data))
            with self.assertRaises(ConfigError):
                load_har_template(path, 'Old Song', 'Old Artist', EVENT_URL)
            template = load_har_template(path, 'Old Song', 'Old Artist', EVENT_URL,
                                         allow_guest_count=True)
            self.assertEqual(template.auth_subject, '')
            self.assertEqual(template.gig_id, 'gig-1')
            self.assertNotIn('authToken', template.grouped_query)

    def test_mixed_nominations_choose_only_allowed_songs(self):
        primary = ('Primary', 'Main Artist')
        alternatives = [('Other One', 'Artist One'), ('Other Two', 'Artist Two')]
        rng = random.Random(117)
        self.assertEqual(choose_nomination(*primary, alternatives, 0, rng), primary)
        alternate_choices = [choose_nomination(*primary, alternatives, 1, rng) for _ in range(100)]
        self.assertEqual(set(alternate_choices), set(alternatives))
        choices = [choose_nomination(*primary, alternatives, 0.1, rng) for _ in range(1000)]
        self.assertTrue(set(choices) <= {primary, *alternatives})
        self.assertGreater(choices.count(primary), 850)
        self.assertLess(choices.count(primary), 950)

    def test_auth_state_excludes_google_signin_cookies(self):
        state = {
            'cookies': [{'domain': '.google.com', 'name': 'SID'},
                        {'domain': '.juke.band', 'name': 'juke'}],
            'origins': [{'origin': 'https://accounts.google.com'},
                        {'origin': 'https://juke.band'}],
        }
        scoped = scoped_storage_state(state)
        self.assertEqual([x['name'] for x in scoped['cookies']], ['juke'])
        self.assertEqual([x['origin'] for x in scoped['origins']], ['https://juke.band'])

    def test_token_source_requires_the_expected_account(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'token'
            path.write_text(fake_token('different@example.com'))
            os.chmod(path, 0o600)
            with self.assertRaises(ConfigError):
                TokenProvider(str(path), None, 'carrot@example.com').get()

    def test_har_allows_song_not_seen_in_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "capture.har"
            fake_har(path)
            template = load_har_template(path, "Brand New", "New Artist", EVENT_URL)
            self.assertEqual(template.song_id, "")
            self.assertNotIn("authToken", template.post_body)
            self.assertEqual(template.post_body["amount_total"], 0)

    def test_control_rejects_rate_above_ceiling(self):
        with self.assertRaises(ConfigError):
            Control(1.0, 4, 10, 2.0).validate()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "control.json"
            c = Control(6.0, 3, 12, 1.0)
            write_control(path, c)
            self.assertEqual(read_control(path), c)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_control_can_set_aggregate_rate_and_worker_count(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'control.json'
            write_control(path, Control(6.0, 3, 100, 1.0, target_votes=5000))
            result = subprocess.run([
                sys.executable, str(ROOT / 'juke_vote.py'), 'control',
                '--control-file', str(path), '--votes-per-minute', '30',
                '--voters', '6', '--target-votes', '5500',
            ], capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            updated = read_control(path)
            self.assertEqual(updated.voters, 6)
            self.assertEqual(updated.interval_seconds, 12.0)
            self.assertEqual(updated.target_votes, 5500)


class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_count_lookup_sends_no_auth_and_never_posts(self):
        seen = []
        def handler(request):
            seen.append(request.method)
            self.assertNotIn('authToken', request.url.params)
            return httpx.Response(200, json={'gigId': 'gig-1', 'requests': [
                {'name': 'Brand New', 'artist': 'New Artist', 'songId': 'song-new', 'votes': 1999}
            ]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            current = await resolve_live_song(self.template, None, client)
        self.assertEqual(current.captured_votes, 1999)
        self.assertEqual(seen, ['GET'])

    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        path = Path(self.folder.name) / "capture.har"
        fake_har(path)
        self.template = load_har_template(path, "Brand New", "New Artist", EVENT_URL)

    async def asyncTearDown(self):
        self.folder.cleanup()

    async def test_live_lookup_resolves_new_nomination_then_posts_zero_cost_vote(self):
        seen = []
        token = fake_token(None)

        def handler(request):
            seen.append(request)
            if request.method == "GET":
                return httpx.Response(200, json={"gigId": "gig-1", "requests": [
                    {"name": "Brand New", "artist": "New Artist", "songId": "song-new", "votes": 8}
                ]})
            body = json.loads(request.content)
            self.assertEqual(body["songId"], "song-new")
            self.assertEqual(body["songName"], "Brand New")
            self.assertEqual(body["amount_total"], 0)
            self.assertEqual(body["votes"], 1)
            self.assertEqual(body["authToken"], token)
            self.assertEqual(body["customerEmail"], "carrot@example.com")
            return httpx.Response(200, json={"ID": "new-record", "songName": "Brand New",
                                             "artist": "New Artist", "votes": 1})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            template = await resolve_live_song(self.template, token, client)
            adapter = HttpAdapter(template, EVENT_URL, "carrot@example.com", client)
            result = await adapter.vote(0, token)
        self.assertEqual(result["proof"], "http_200_record")
        self.assertEqual([r.method for r in seen], ["GET", "POST"])

    async def test_http_timeout_is_ambiguous_and_not_retried(self):
        def handler(request):
            raise httpx.ReadTimeout("timeout", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = HttpAdapter(self.template, EVENT_URL, "carrot@example.com", client)
            adapter.template = __import__('dataclasses').replace(self.template, song_id="song-new")
            with self.assertRaises(UncertainVote):
                await adapter.vote(0, fake_token(None))


class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def _check_response_confirmation(self, response_artist):
        html = '''<!doctype html><h4>Current Requests</h4>
        <div disabled="false"><div class="songTableRow"><span>Song</span><span>Artist</span>
        <button id="boost">Boost</button></div></div>
        <div role="dialog" id="modal" hidden><h1>Song</h1><h3>Artist</h3>
        <p>You have a free vote!</p><button id="vote">+1 Vote</button><button>Cancel</button></div>
        <button id="return" hidden>Return</button>
        <script>
        boost.onclick = () => modal.hidden = false;
        vote.onclick = async () => {
          await fetch('https://jukeremote.com/tip', {method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({songName:'Song',artist:'Artist',votes:1,type:'boost',
              amount_total:0,amount_subtotal:0,amount_earned:0})});
          modal.hidden = true; document.getElementById('return').hidden = false;
        };
        document.getElementById('return').onclick = () => document.getElementById('return').hidden = true;
        </script>'''
        adapter = BrowserAdapter('https://juke.band/example/test', 'Song', 'Artist', None)
        posts = []
        await adapter.start()
        async def serve_tip(route):
            headers = {'Access-Control-Allow-Origin': '*', 'Access-Control-Allow-Headers': '*',
                       'Access-Control-Allow-Methods': 'POST, OPTIONS'}
            if route.request.method == 'OPTIONS':
                await route.fulfill(status=204, headers=headers)
                return
            posts.append(route.request.method)
            await route.fulfill(status=200, headers=headers, content_type='application/json',
                                body=json.dumps({'ID': 'confirmed-record', 'songName': 'Song',
                                                 'artist': response_artist, 'votes': 1}))
        try:
            await adapter._context.route('https://juke.band/**', lambda route: route.fulfill(body=html, content_type='text/html'))
            await adapter._context.route('https://jukeremote.com/tip', serve_tip)
            if response_artist == 'Artist':
                result = await adapter.vote(0)
                self.assertEqual(result['proof'], 'browser_http_200_record')
                self.assertTrue(result['record_hash'])
            else:
                with self.assertRaises(UncertainVote):
                    await adapter.vote(0)
            self.assertEqual(posts, ['POST'])
        finally:
            await adapter.close()

    async def test_server_record_confirms_vote_without_success_phrase(self):
        await self._check_response_confirmation('Artist')

    async def test_mismatched_server_record_is_uncertain_without_retry(self):
        await self._check_response_confirmation('Wrong Artist')

    async def test_concurrent_pages_use_their_own_nominations(self):
        html = '''<!doctype html><h4>Current Requests</h4>
        <div disabled="false"><div class="songTableRow">
          <span>Primary</span><span>Main Artist</span><button id="first">Boost</button>
        </div></div>
        <div disabled="false"><div class="songTableRow">
          <span>Other Song</span><span>Other Artist</span><button id="other">Boost</button>
        </div></div>
        <div role="dialog" id="modal" hidden><h1 id="title"></h1><h3 id="artist"></h3>
          <p>You have a free vote!</p><button id="vote">+1 Vote</button>
          <button id="cancel">Cancel</button></div>
        <div role="dialog" id="success" hidden><p>Your song has been requested</p>
          <button id="return">Return</button></div>
        <script>
        window.submissions = [];
        const title = document.getElementById('title');
        const artist = document.getElementById('artist');
        first.onclick = () => { title.textContent = 'Primary'; artist.textContent = 'Main Artist'; modal.hidden = false; };
        other.onclick = () => { title.textContent = 'Other Song'; artist.textContent = 'Other Artist'; modal.hidden = false; };
        cancel.onclick = () => modal.hidden = true;
        vote.onclick = () => { window.submissions.push(title.textContent); modal.hidden = true; success.hidden = false; };
        document.getElementById('return').onclick = () => success.hidden = true;
        </script>'''
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder) / 'mixed.html'
            page.write_text(html)
            adapter = BrowserAdapter(page.as_uri(), 'Primary', 'Main Artist', None)
            try:
                await adapter.start()
                results = await asyncio.gather(
                    adapter.vote(0),
                    adapter.vote(1, song='Other Song', artist='Other Artist'),
                )
                self.assertTrue(all(x['proof'] == 'visible_success_screen' for x in results))
                self.assertEqual(await adapter._pages[0].evaluate('window.submissions'), ['Primary'])
                self.assertEqual(await adapter._pages[1].evaluate('window.submissions'), ['Other Song'])
                self.assertEqual(adapter.song, 'Primary')
            finally:
                await adapter.close()

    async def test_email_prompt_accepts_custom_submit_control(self):
        adapter = BrowserAdapter('file:///unused', 'Song', 'Artist', None,
                                 vote_email='carrot@example.com')
        await adapter.start()
        try:
            page = await adapter._context.new_page()
            await page.set_content('''<div role="dialog"><input type="email">
                <div onclick="window.emailReceived = document.querySelector('input').value">Submit</div>
                </div>''')
            self.assertTrue(await fill_email_prompt(page, 'carrot@example.com'))
            self.assertEqual(await page.evaluate('window.emailReceived'), 'carrot@example.com')
        finally:
            await adapter.close()

    async def test_email_prompt_rejects_account_creation_form(self):
        adapter = BrowserAdapter('file:///unused', 'Song', 'Artist', None,
                                 vote_email='carrot@example.com')
        await adapter.start()
        try:
            page = await adapter._context.new_page()
            await page.set_content('<form><input type="email"><input type="password"><button>Create account</button></form>')
            with self.assertRaises(VoteError):
                await fill_email_prompt(page, 'carrot@example.com')
            self.assertEqual(await page.locator('input[type="email"]').input_value(), '')
        finally:
            await adapter.close()

    async def test_email_only_prompt_uses_nominated_address(self):
        html = '''<!doctype html><meta charset="utf-8"><h4>Current Requests</h4>
        <div class="songCardBorder" disabled="false"><div class="songTableRow">
          <span>Brand New</span><span>New Artist</span><button id="boost">Boost</button>
        </div></div>
        <div role="dialog" id="modal" hidden><h1>Brand New</h1><h3>New Artist</h3>
          <p>You have a free vote!</p><button id="vote">+1 Vote</button><button id="cancel">Cancel</button>
        </div>
        <form id="emailform" hidden><input type="email" required><button>Continue</button></form>
        <div role="dialog" id="success" hidden><p>Your song has been requested</p>
          <button id="return">Return</button></div>
        <script>
        window.emailReceived = null;
        boost.onclick = () => modal.hidden = false;
        cancel.onclick = () => modal.hidden = true;
        vote.onclick = () => { modal.hidden = true; emailform.hidden = false; };
        emailform.onsubmit = e => {
          e.preventDefault(); window.emailReceived = emailform.querySelector('input').value;
          emailform.hidden = true; success.hidden = false;
        };
        document.getElementById('return').onclick = () => success.hidden = true;
        </script>'''
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder) / 'email.html'
            page.write_text(html)
            adapter = BrowserAdapter(page.as_uri(), 'Brand New', 'New Artist', None,
                                     vote_email='carrot@example.com')
            try:
                result = await adapter.vote(0)
                self.assertEqual(result['proof'], 'visible_success_screen')
                self.assertEqual(await adapter._pages[0].evaluate('window.emailReceived'), 'carrot@example.com')
            finally:
                await adapter.close()

    async def test_wrong_song_dialog_is_canceled_before_vote(self):
        html = '''<!doctype html><meta charset="utf-8"><h4>Current Requests</h4>
        <div class="songCardBorder" disabled="false"><div class="songTableRow">
          <span>Brand New</span><span>New Artist</span><button id="boost">Boost</button>
        </div></div>
        <div role="dialog" id="modal" hidden><h1 id="title"></h1><h3 id="artist"></h3>
          <p>You have a free vote!</p><button id="vote">+1 Vote</button><button id="cancel">Cancel</button>
        </div>
        <div role="dialog" id="success" hidden><p>Your song has been requested</p>
          <button id="return">Return</button></div>
        <script>
        let opened = 0; window.submitted = 0;
        boost.onclick = () => {
          opened++;
          document.getElementById('title').textContent = opened === 1 ? 'Dreams' : 'Brand New';
          document.getElementById('artist').textContent = opened === 1 ? 'Fleetwood Mac' : 'New Artist';
          modal.hidden = false;
        };
        cancel.onclick = () => modal.hidden = true;
        vote.onclick = () => { window.submitted++; modal.hidden = true; success.hidden = false; };
        document.getElementById('return').onclick = () => success.hidden = true;
        </script>'''
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder) / "wrong.html"
            page.write_text(html)
            adapter = BrowserAdapter(page.as_uri(), "Brand New", "New Artist", None)
            try:
                result = await adapter.vote(0)
                self.assertEqual(result["proof"], "visible_success_screen")
                self.assertEqual(await adapter._pages[0].evaluate("window.submitted"), 1)
            finally:
                await adapter.close()

    async def test_headless_fallback_confirms_and_returns(self):
        html = '''<!doctype html><meta charset="utf-8">
        <h4>Current Requests</h4>
        <div class="songCardBorder" disabled="false"><div class="songTableRow">
          <span>Brand New</span><span>New Artist</span><button id="boost">Boost</button>
        </div></div>
        <div role="dialog" id="modal" hidden>
          <h1>Brand New</h1><h3>New Artist</h3>
          <p>You have a free vote!</p><button id="vote">+1 Vote</button>
          <button id="cancel">Cancel</button>
        </div>
        <div role="dialog" id="success" hidden>
          <p>Your song has been requested</p><button id="return">Return</button>
        </div>
        <script>
        boost.onclick = () => modal.hidden = false;
        cancel.onclick = () => modal.hidden = true;
        vote.onclick = () => { modal.hidden = true; setTimeout(() => success.hidden = false, 50); };
        document.getElementById('return').onclick = () => success.hidden = true;
        </script>'''
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder) / "vote.html"
            capture = Path(folder) / "capture.har"
            page.write_text(html)
            adapter = BrowserAdapter(page.as_uri(), "Brand New", "New Artist", None, str(capture))
            try:
                result = await adapter.vote(0)
                self.assertEqual(result["proof"], "visible_success_screen")
                second = await adapter.vote(0)
                self.assertEqual(second["proof"], "visible_success_screen")
                self.assertFalse(adapter._needs_return)
            finally:
                await adapter.close()
            self.assertTrue(capture.is_file())
            self.assertIn("log", json.loads(capture.read_text()))


class ClusterTests(unittest.TestCase):
    def test_uncapped_simulator_passes_default_limit_and_stops_on_command(self):
        with tempfile.TemporaryDirectory() as folder:
            control = Path(folder) / 'control.json'
            log_path = Path(folder) / 'votes.jsonl'
            with log_path.open('w') as log:
                process = subprocess.Popen([
                    sys.executable, str(ROOT / 'juke_vote.py'), 'run', '--mode', 'simulate',
                    '--song', 'Example', '--artist', 'Example', '--until-stopped',
                    '--interval', '0.5', '--voters', '4', '--control-file', str(control),
                ], stdout=log, stderr=subprocess.STDOUT)
                try:
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        records = [json.loads(x) for x in log_path.read_text().splitlines()]
                        if sum(x.get('kind') == 'vote' for x in records) > 12:
                            break
                        if process.poll() is not None:
                            self.fail(log_path.read_text())
                        time.sleep(0.05)
                    self.assertIsNone(read_control(control).max_submissions)
                    result = subprocess.run([
                        sys.executable, str(ROOT / 'juke_vote.py'), 'control',
                        '--control-file', str(control), '--stop',
                    ], capture_output=True, text=True, timeout=5)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    process.wait(timeout=5)
                    records = [json.loads(x) for x in log_path.read_text().splitlines()]
                    finished = [x for x in records if x.get('kind') == 'finished'][-1]
                    self.assertGreater(finished['confirmed'], 12)
                    self.assertEqual(finished['pending'], 0)
                    self.assertEqual(finished['reason'], 'stopped')
                finally:
                    if process.poll() is None:
                        process.terminate()
                        process.wait(timeout=5)

    def test_public_target_stops_simulator_without_overshoot(self):
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run([
                sys.executable, str(ROOT / 'juke_vote.py'), 'run', '--mode', 'simulate',
                '--hosts', 'local', '--song', 'Example', '--artist', 'Example',
                '--interval', '0.5', '--voters', '3', '--max-submissions', '20',
                '--target-votes', '4', '--control-file', str(Path(folder) / 'control.json'),
            ], capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            events = [json.loads(x) for x in result.stdout.splitlines()]
            final = events[-1]
            self.assertEqual(final['reason'], 'target_reached')
            self.assertEqual(final['confirmed'], 4)
            self.assertEqual(final['exact_votes'], 4)

    def test_http_run_rejects_har_from_other_vote_email_before_network(self):
        with tempfile.TemporaryDirectory() as folder:
            har = Path(folder) / 'old.har'
            fake_har(har)
            result = subprocess.run([
                sys.executable, str(ROOT / 'juke_vote.py'), 'run', '--mode', 'http',
                '--live', '--hosts', 'local', '--event-url', EVENT_URL,
                '--ends-at', '2099-01-01T00:00:00Z', '--har', str(har),
                '--token-file', str(Path(folder) / 'missing-token'),
                '--vote-email', 'carrot@example.com', '--song', 'Brand New',
                '--artist', 'New Artist', '--max-rate', '1', '--max-submissions', '1',
                '--control-file', str(Path(folder) / 'control.json'),
            ], capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 2)
            self.assertIn('HAR was captured with a different vote email', result.stdout)

    def test_simulator_staggers_and_limits_local_workers(self):
        with tempfile.TemporaryDirectory() as folder:
            control = Path(folder) / "control.json"
            result = subprocess.run([
                sys.executable, str(ROOT / "juke_vote.py"), "run", "--mode", "simulate",
                "--hosts", "local", "--song", "Example", "--artist", "Example",
                "--interval", "0.5", "--voters", "3", "--max-submissions", "6",
                "--control-file", str(control),
            ], capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            events = [json.loads(x) for x in result.stdout.splitlines()]
            votes = [x for x in events if x["kind"] == "vote"]
            self.assertEqual(len(votes), 6)
            self.assertEqual([x["worker"] for x in votes], [0, 1, 2, 0, 1, 2])
            self.assertEqual(events[-1]["confirmed"], 6)

    def test_live_modes_do_not_run_without_explicit_live_flag(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "capture.har"
            result = subprocess.run([
                sys.executable, str(ROOT / "juke_vote.py"), "bootstrap",
                "--event-url", EVENT_URL, "--ends-at", "2099-01-01T00:00:00Z",
                "--song", "The Nights", "--artist", "Avicii",
                "--vote-email", "carrot@example.com",
                "--output-har", str(output),
            ], capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 2)
            self.assertFalse(output.exists())
            self.assertIn("requires --live", result.stdout)


if __name__ == "__main__":
    unittest.main()
