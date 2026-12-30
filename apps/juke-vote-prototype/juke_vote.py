#!/usr/bin/env python3
"""Bounded, distributed Juke vote test prototype.

The default mode is a simulator. HTTP/browser modes require --live and explicit
event and traffic bounds. No account credentials are included in this project.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import os
import random
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from adapters import BrowserAdapter, HttpAdapter, SimAdapter, UncertainVote, VoteError, fill_email_prompt, resolve_live_song
from model import ConfigError, Control, HarTemplate, jwt_claims, jwt_expiry, load_har_template, normalized, parse_utc, read_control, write_control


APP = Path(__file__).resolve().parent
REMOTE_DIR = '~/.local/share/juke-vote-prototype/current'
REMOTE_COMMAND = 'exec "$HOME/.local/share/juke-vote-prototype/venv/bin/python" "$HOME/.local/share/juke-vote-prototype/current/juke_vote.py" node'
HOST_RE = re.compile(r'^[a-zA-Z0-9_.-]+$')


def emit(kind: str, **values) -> None:
    """Structured output deliberately excludes tokens and private HAR fields."""
    print(json.dumps({'kind': kind, 'at': datetime.now(timezone.utc).isoformat(timespec='seconds'), **values}), flush=True)


def choose_nomination(song: str, artist: str, alternatives: list, probability: float,
                      rng=None) -> tuple[str, str]:
    rng = rng or random
    if alternatives and rng.random() < probability:
        return tuple(rng.choice(alternatives))
    return song, artist


def failure_requires_stop(reason: str, recent: list[bool], consecutive: int,
                          continue_isolated: bool) -> bool:
    if not continue_isolated:
        return True
    if reason in {'event_closed', 'event_ended', 'free_vote_unavailable',
                  'song_not_unique_or_missing', 'account_required', 'account_form_not_allowed',
                  'browser_http_401', 'browser_http_403', 'browser_http_429',
                  'http_401', 'http_403', 'http_429'}:
        return True
    return consecutive >= 5 or (len(recent) >= 20 and recent.count(False) >= 10)


def scoped_storage_state(state: dict) -> dict:
    """Keep Juke/Firebase state without exporting Google sign-in cookies."""
    def allowed(host: str | None) -> bool:
        host = (host or '').lstrip('.').lower()
        return (host == 'juke.band' or host.endswith('.juke.band')
                or host == 'jukeremote.com' or host.endswith('.jukeremote.com')
                or (host.endswith('.firebaseapp.com') and host.startswith('juke-')))

    return {
        'cookies': [c for c in state.get('cookies', []) if allowed(c.get('domain'))],
        'origins': [o for o in state.get('origins', []) if allowed(urlsplit(o.get('origin', '')).hostname)],
    }


def save_state(path: Path, state: dict) -> None:
    scoped = scoped_storage_state(state)
    if not scoped['cookies'] and not scoped['origins']:
        raise ConfigError('No Juke browser state was captured')
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, 'w') as file:
            json.dump(scoped, file)
        os.replace(temp, path)
        os.chmod(path, 0o600)
    finally:
        if temp.exists():
            temp.unlink()


class TokenProvider:
    def __init__(self, token_file: str | None, token_command: str | None, token_email: str | None):
        if bool(token_file) == bool(token_command):
            raise ConfigError('Provide exactly one of --token-file or --token-command')
        self.path = Path(token_file).expanduser() if token_file else None
        self.command = shlex.split(token_command) if token_command else None
        self.token_email = token_email.casefold() if token_email else None
        self.cached = None
        self.expires = 0

    def get(self) -> str:
        now = time.time()
        if self.command and self.cached and self.expires - now > 120:
            return self.cached
        if self.path:
            if self.path.stat().st_mode & 0o077:
                raise ConfigError('Token file must be owner-only (mode 600)')
            raw = self.path.read_text().strip()
        else:
            result = subprocess.run(self.command, text=True, capture_output=True, timeout=15, check=False)
            if result.returncode:
                raise ConfigError('Token command failed')
            raw = result.stdout.strip()
        if raw.startswith('{'):
            try:
                raw = json.loads(raw)['id_token']
            except (ValueError, KeyError, TypeError) as exc:
                raise ConfigError('Token command output is invalid') from exc
        if '\n' in raw or not raw:
            raise ConfigError('Token source must return one ID token')
        expires = jwt_expiry(raw)
        if self.token_email and str(jwt_claims(raw).get('email', '')).casefold() != self.token_email:
            raise ConfigError('ID token belongs to a different account')
        if expires - now <= 90:
            raise ConfigError('ID token is expired or too close to expiry')
        self.cached, self.expires = raw, expires
        return raw


class NodeRuntime:
    def __init__(self):
        self.adapter = None
        self.ends_at = None
        self.output_lock = asyncio.Lock()
        self.worker_locks: dict[int, asyncio.Lock] = {}
        self.tasks: set[asyncio.Task] = set()

    async def send(self, message: dict) -> None:
        async with self.output_lock:
            sys.stdout.write(json.dumps(message, separators=(',', ':')) + '\n')
            sys.stdout.flush()

    async def initialize(self, message: dict) -> None:
        self.ends_at = message.get('ends_at')
        mode = message['mode']
        if mode == 'simulate':
            self.adapter = SimAdapter()
        elif mode == 'http':
            self.adapter = HttpAdapter(HarTemplate(**message['template']), message['event_url'], message['vote_email'])
        elif mode == 'browser':
            self.adapter = BrowserAdapter(message['event_url'], message['song'], message['artist'],
                                          message.get('state_path'), token_email=message.get('token_email'),
                                          vote_email=message.get('vote_email'))
            await self.adapter.start()
        else:
            raise ConfigError('Unknown node mode')
        await self.send({'kind': 'ready'})

    async def handle_vote(self, message: dict) -> None:
        worker = int(message['worker'])
        lock = self.worker_locks.setdefault(worker, asyncio.Lock())
        async with lock:
            started = time.perf_counter()
            try:
                if self.ends_at and time.time() >= self.ends_at:
                    raise VoteError('event_ended')
                nomination = ({'song': message.get('song'), 'artist': message.get('artist')}
                              if isinstance(self.adapter, BrowserAdapter) else {})
                result = await self.adapter.vote(worker, message.get('token'),
                                                 float(message.get('min_interval', 0)), **nomination)
                output = {'kind': 'result', 'request_id': message['request_id'], 'worker': worker,
                          'ok': True, **result}
            except UncertainVote as exc:
                output = {'kind': 'result', 'request_id': message['request_id'], 'worker': worker,
                          'ok': False, 'uncertain': True, 'error': str(exc)}
            except VoteError as exc:
                output = {'kind': 'result', 'request_id': message['request_id'], 'worker': worker,
                          'ok': False, 'uncertain': False, 'error': str(exc)}
            except Exception as exc:  # Never emit an exception message containing a secret URL.
                output = {'kind': 'result', 'request_id': message['request_id'], 'worker': worker,
                          'ok': False, 'uncertain': True, 'error': type(exc).__name__}
            if not output['ok'] and isinstance(self.adapter, BrowserAdapter):
                await self.adapter.reset_worker(worker)
            output.update(song=message.get('song'), artist=message.get('artist'))
            output['elapsed_ms'] = round((time.perf_counter() - started) * 1000, 1)
            await self.send(output)

    async def close(self) -> None:
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.adapter:
            await self.adapter.close()


async def node_main() -> None:
    runtime = NodeRuntime()
    try:
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                break
            try:
                message = json.loads(line)
                kind = message['kind']
                if kind == 'init':
                    await runtime.initialize(message)
                elif kind == 'vote':
                    task = asyncio.create_task(runtime.handle_vote(message))
                    runtime.tasks.add(task)
                    task.add_done_callback(runtime.tasks.discard)
                elif kind == 'stop':
                    break
            except Exception as exc:
                await runtime.send({'kind': 'fatal', 'error': type(exc).__name__})
                break
    finally:
        await runtime.close()


class NodeLink:
    def __init__(self, host: str, init: dict):
        self.host = host
        self.init = init
        self.process = None
        self.queue: asyncio.Queue[dict] = asyncio.Queue()
        self.reader = None

    async def start(self) -> None:
        if self.host == 'local':
            command = [sys.executable, str(APP / 'juke_vote.py'), 'node']
        else:
            command = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', self.host, REMOTE_COMMAND]
        self.process = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE,
                                                            stdout=asyncio.subprocess.PIPE,
                                                            stderr=asyncio.subprocess.DEVNULL)
        self.reader = asyncio.create_task(self._read())
        await self.send(self.init)
        ready = await asyncio.wait_for(self.queue.get(), timeout=35)
        if ready.get('kind') != 'ready':
            raise ConfigError(f'Worker {self.host} could not initialize: {ready.get("error", "exited")}')

    async def _read(self) -> None:
        while line := await self.process.stdout.readline():
            try:
                await self.queue.put(json.loads(line))
            except ValueError:
                await self.queue.put({'kind': 'fatal', 'error': 'invalid_node_output'})
        await self.queue.put({'kind': 'exit', 'returncode': await self.process.wait()})

    async def send(self, message: dict) -> None:
        self.process.stdin.write((json.dumps(message, separators=(',', ':')) + '\n').encode())
        await self.process.stdin.drain()

    async def close(self) -> None:
        if self.process and self.process.returncode is None:
            try:
                await self.send({'kind': 'stop'})
                await asyncio.wait_for(self.process.wait(), timeout=45)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                self.process.terminate()
                try:
                    await asyncio.wait_for(self.process.wait(), timeout=5)
                except TimeoutError:
                    self.process.kill()
                    await self.process.wait()
        if self.reader:
            await self.reader


async def run_cluster(args) -> int:
    signal_stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, signal_stop.set)
        except NotImplementedError:
            pass
    hosts = [x.strip() for x in args.hosts.split(',') if x.strip()]
    if not hosts or len(set(hosts)) != len(hosts) or any(x != 'local' and not HOST_RE.fullmatch(x) for x in hosts):
        raise ConfigError('Hosts must be distinct SSH profile names or local')
    live = args.mode != 'simulate'
    if live and not args.live:
        raise ConfigError('HTTP and browser modes require --live')
    if live and (not args.event_url or not args.max_rate):
        raise ConfigError('Live modes require --event-url and --max-rate')
    if live and not args.ends_at and not args.until_stopped and args.target_votes is None:
        raise ConfigError('Live modes require --ends-at, --target-votes, or explicit --until-stopped')
    if live and not args.vote_email:
        raise ConfigError('Live modes require --vote-email')
    if live:
        parsed = urlsplit(args.event_url)
        if parsed.scheme != 'https' or parsed.hostname != 'juke.band':
            raise ConfigError('Live event URL must be on https://juke.band')
    ends_at = parse_utc(args.ends_at).timestamp() if args.ends_at else None
    if ends_at and ends_at <= time.time():
        raise ConfigError('Event end time has passed')

    control_path = Path(args.control_file).expanduser()
    if control_path.exists() and not args.reset_control:
        raise ConfigError('Control file exists; use --reset-control to replace it')
    if args.count_poll_seconds < 0.5:
        raise ConfigError('Count polling must be at least 0.5 seconds')
    if args.votes_per_minute is not None and args.votes_per_minute <= 0:
        raise ConfigError('Votes per minute must be positive')
    if not 0 <= args.alternate_probability <= 1:
        raise ConfigError('Alternate probability must be between 0 and 1')
    alternatives = args.alternate_song
    primary = (normalized(args.song), normalized(args.artist))
    seen = {primary}
    for song, artist in alternatives:
        key = normalized(song), normalized(artist)
        if not all(key) or key in seen:
            raise ConfigError('Alternate songs must be distinct and differ from the primary nomination')
        seen.add(key)
    if alternatives and (args.mode == 'http' or args.target_votes is not None):
        raise ConfigError('Mixed nominations require browser/simulate mode without --target-votes')
    interval = (args.interval if args.interval is not None else
                60 * args.voters / args.votes_per_minute if args.votes_per_minute else 6.0)
    initial = Control(interval, args.voters, None if args.until_stopped else args.max_submissions,
                      args.max_rate or 100.0, target_votes=args.target_votes)
    initial.validate()

    token_source = None
    template = None
    count_template = None
    exact_votes = 0 if args.mode == 'simulate' else None
    needs_count_source = args.mode == 'http' or (args.mode == 'browser' and args.target_votes is not None)
    if needs_count_source:
        if not args.har:
            raise ConfigError('This mode/target needs a fresh --har from the same event')
        count_template = load_har_template(Path(args.har).expanduser(), args.song, args.artist,
                                           args.event_url, allow_guest_count=args.mode == 'browser')
        captured_email = normalized(str(count_template.post_body.get('customerEmail', '')))
        if captured_email and captured_email != normalized(args.vote_email):
            raise ConfigError('HAR was captured with a different vote email')
        if count_template.auth_subject:
            token_source = TokenProvider(args.token_file, args.token_command, args.token_email)
            if str(jwt_claims(token_source.get()).get('sub', '')) != count_template.auth_subject:
                raise ConfigError('Current token is from a different Juke session than the HAR')
            captured = parse_utc(count_template.captured_at).timestamp()
            if time.time() - captured > args.har_max_age_minutes * 60 or captured > time.time() + 60:
                raise ConfigError('HAR is too old for this live event; capture a fresh same-event template')
        elif args.token_file or args.token_command or args.token_email:
            raise ConfigError('Guest public counts do not use an account token')
        # Resolve the user's nomination against the live list, even if absent
        # from the HAR's older list snapshot. This is GET-only preflight.
        count_template = await resolve_live_song(count_template, token_source.get() if token_source else None)
        exact_votes = count_template.captured_votes
        if args.mode == 'http':
            template = count_template
        emit('nomination', mode=args.mode, song=args.song, artist=args.artist,
             current_votes=exact_votes)
    if args.target_votes is not None and exact_votes is not None and exact_votes >= args.target_votes:
        emit('finished', reason='target_already_reached', exact_votes=exact_votes,
             attempted=0, confirmed=0, pending=0)
        return 0
    write_control(control_path, initial)
    init = {'kind': 'init', 'mode': args.mode, 'event_url': args.event_url,
            'song': args.song, 'artist': args.artist, 'ends_at': ends_at,
            'state_path': args.state_path, 'token_email': args.token_email,
            'vote_email': args.vote_email}
    if template:
        init['template'] = template.node_config()
    links = [NodeLink(host, init) for host in hosts]
    try:
        for link in links:
            await link.start()
        emit('started', hosts=hosts, mode=args.mode, interval=initial.interval_seconds,
             voters=initial.voters, max_submissions=initial.max_submissions,
             target_votes=initial.target_votes, exact_votes=exact_votes,
             song=args.song, artist=args.artist, alternate_songs=alternatives,
             alternate_probability=args.alternate_probability if alternatives else 0,
             ends_at=args.ends_at, continue_on_isolated_failures=args.continue_on_isolated_failures)
        attempted = confirmed = failed = consecutive_failures = 0
        recent_outcomes = []
        estimated_votes = exact_votes or 0
        last_count_poll = time.monotonic()
        in_flight: dict[str, int] = {}
        last_sent: dict[int, float] = {}
        slot = 0
        next_slot = time.monotonic()
        previous = initial
        stopping_reason = None
        end_reason = None
        approaching_announced = False
        def drain_results() -> None:
            nonlocal confirmed, estimated_votes, stopping_reason, failed, consecutive_failures
            for link in links:
                while not link.queue.empty():
                    item = link.queue.get_nowait()
                    if item.get('kind') == 'result':
                        in_flight.pop(item.get('request_id'), None)
                        recent_outcomes.append(bool(item.get('ok')))
                        del recent_outcomes[:-20]
                        if item.get('ok'):
                            consecutive_failures = 0
                            confirmed += 1
                            estimated_votes += 1
                            emit('vote', host=link.host, worker=item['worker'], proof=item['proof'],
                                 record_hash=item.get('record_hash'), elapsed_ms=item.get('elapsed_ms'),
                                 confirmed=confirmed, attempted=attempted,
                                 song=item.get('song'), artist=item.get('artist'))
                        else:
                            failed += 1
                            consecutive_failures += 1
                            reason = item.get('error', 'vote_failed')
                            stop = failure_requires_stop(reason, recent_outcomes, consecutive_failures,
                                                         args.continue_on_isolated_failures)
                            if stop:
                                stopping_reason = reason
                            emit('stopping' if stop else 'vote_skipped', host=link.host, worker=item['worker'],
                                 reason=reason, uncertain=item.get('uncertain', False),
                                 failed=failed, consecutive_failures=consecutive_failures,
                                 failures_in_last_20=recent_outcomes.count(False), retried=False)
                    elif item.get('kind') in ('fatal', 'exit'):
                        stopping_reason = 'worker_exit'
                        emit('stopping', host=link.host, reason=stopping_reason)

        async def poll_exact() -> None:
            nonlocal exact_votes, estimated_votes, last_count_poll, stopping_reason
            if args.mode == 'simulate':
                exact_votes = confirmed
                estimated_votes = confirmed
            else:
                try:
                    current = await resolve_live_song(count_template, token_source.get() if token_source else None)
                    exact_votes = current.captured_votes
                    estimated_votes = max(estimated_votes, exact_votes) if in_flight else exact_votes
                    emit('tally', exact_votes=exact_votes, target_votes=control.target_votes)
                except (VoteError, ConfigError):
                    stopping_reason = 'exact_count_unavailable'
                    emit('stopping', reason=stopping_reason)
            last_count_poll = time.monotonic()

        while True:
            drain_results()
            control = read_control(control_path)
            if control.max_submissions != initial.max_submissions or control.max_rate_per_second != initial.max_rate_per_second:
                stopping_reason = 'immutable_control_changed'
            if control != previous:
                emit('control', interval=control.interval_seconds, voters=control.voters,
                     target_votes=control.target_votes, paused=control.paused, stop=control.stop)
                next_slot = time.monotonic() + control.interval_seconds / control.voters
                slot = 0
                approaching_announced = False
                previous = control
            if stopping_reason or control.stop or signal_stop.is_set() or (ends_at and time.time() >= ends_at):
                break
            if control.target_votes is not None:
                if exact_votes is None:
                    stopping_reason = 'target_needs_exact_count_source'
                    break
                poll_age = time.monotonic() - last_count_poll
                if (poll_age >= args.count_poll_seconds
                        or (estimated_votes + len(in_flight) >= control.target_votes
                            and not in_flight and poll_age >= 0.5)):
                    await poll_exact()
                if stopping_reason:
                    break
                if exact_votes >= control.target_votes:
                    end_reason = 'target_reached'
                    break
                if estimated_votes + len(in_flight) >= control.target_votes:
                    if in_flight:
                        await asyncio.sleep(0.1)
                        continue
                    # Wait for a fresh count with no votes pending. Never stop
                    # early because an accepted-but-pending vote was counted twice.
                    await asyncio.sleep(0.1)
                    continue
                near = control.target_votes - estimated_votes <= max(10, 2 * control.voters)
                if near and not approaching_announced:
                    emit('approaching_target', estimated_votes=estimated_votes,
                         target_votes=control.target_votes)
                    approaching_announced = True
            else:
                near = False
            if control.max_submissions is not None and attempted >= control.max_submissions:
                if not in_flight:
                    break
                await asyncio.sleep(0.1)
                continue
            if control.paused:
                await asyncio.sleep(0.1)
                continue
            now = time.monotonic()
            if now < next_slot:
                await asyncio.sleep(min(0.1, next_slot - now))
                continue
            worker = slot % control.voters
            slot += 1
            next_slot = max(next_slot + control.interval_seconds / control.voters,
                            now + control.interval_seconds / control.voters)
            if worker in in_flight.values() or now - last_sent.get(worker, -1e12) < control.interval_seconds:
                continue  # Skip a busy slot; never queue a burst or overlap a voter.
            if near and worker != 0:
                continue  # Finish with one voter to bound target overshoot.
            try:
                token = token_source.get() if token_source else None
            except ConfigError as exc:
                stopping_reason = type(exc).__name__
                emit('stopping', reason='token_unavailable')
                break
            request_id = str(uuid.uuid4())
            link = links[worker % len(links)]
            song, artist = choose_nomination(args.song, args.artist, alternatives,
                                             args.alternate_probability)
            await link.send({'kind': 'vote', 'request_id': request_id, 'worker': worker,
                             'token': token, 'min_interval': control.interval_seconds,
                             'song': song, 'artist': artist})
            in_flight[request_id] = worker
            last_sent[worker] = now
            attempted += 1
        if in_flight:
            emit('draining', pending=len(in_flight))
        drain_deadline = time.monotonic() + 45
        while in_flight and time.monotonic() < drain_deadline:
            drain_results()
            await asyncio.sleep(0.1)
        drain_results()
        if control.target_votes is not None and not stopping_reason and count_template is not None:
            await poll_exact()
            if exact_votes is not None and exact_votes >= control.target_votes:
                end_reason = 'target_reached'
        if args.mode == 'simulate':
            exact_votes = confirmed
        final_reason = stopping_reason or end_reason or ('stopped' if control.stop or signal_stop.is_set() else 'limit_or_end')
        emit('finished', reason=final_reason, attempted=attempted,
             confirmed=confirmed, failed=failed, exact_votes=exact_votes,
             estimated_votes=estimated_votes, pending=len(in_flight))
        return 1 if stopping_reason or final_reason == 'target_guard' else 0
    finally:
        for link in links:
            await link.close()


def control_command(args) -> None:
    path = Path(args.control_file).expanduser()
    current = read_control(path)
    voters = args.voters if args.voters is not None else current.voters
    if args.votes_per_minute is not None and args.votes_per_minute <= 0:
        raise ConfigError('Votes per minute must be positive')
    interval = (args.interval if args.interval is not None else
                60 * voters / args.votes_per_minute if args.votes_per_minute else current.interval_seconds)
    update = dataclasses.replace(
        current,
        interval_seconds=interval,
        voters=voters,
        target_votes=args.target_votes if args.target_votes is not None else current.target_votes,
        paused=args.pause if args.pause is not None else current.paused,
        stop=args.stop or current.stop,
    )
    write_control(path, update)
    emit('control_written', interval=update.interval_seconds, voters=update.voters,
         target_votes=update.target_votes, paused=update.paused, stop=update.stop)


def deploy_command(args) -> None:
    for host in (x.strip() for x in args.hosts.split(',')):
        if host == 'local':
            continue
        if not HOST_RE.fullmatch(host):
            raise ConfigError('Invalid SSH host name')
        subprocess.run(['ssh', host, 'mkdir -p "$HOME/.local/share/juke-vote-prototype/current/tests"'], check=True)
        subprocess.run(['scp', '-q', str(APP / 'juke_vote.py'), str(APP / 'model.py'),
                        str(APP / 'adapters.py'), str(APP / 'requirements.txt'),
                        f'{host}:{REMOTE_DIR}/'], check=True)
        subprocess.run(['scp', '-q', str(APP / 'tests' / 'test_juke_vote.py'),
                        f'{host}:{REMOTE_DIR}/tests/'], check=True)
        emit('deployed', host=host)


def auth_command(args) -> None:
    from playwright.sync_api import sync_playwright

    path = Path(args.state_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(channel='chrome', headless=False)
        try:
            context = browser.new_context()
            page = context.new_page()
            page.goto('https://juke.band/p/login')
            print('Sign in yourself in Chrome, then press Enter here. No vote will be submitted.')
            try:
                input()
            except (KeyboardInterrupt, EOFError) as exc:
                raise ConfigError('Authentication setup canceled; no state saved') from exc
            save_state(path, context.storage_state(indexed_db=True))
        finally:
            browser.close()
    emit('auth_state_saved', path=str(path))


async def token_from_browser_command(args) -> None:
    """Read a fresh ID token from a headless signed-in Juke page; cast no vote."""
    from playwright.async_api import async_playwright

    path = Path(args.state_path).expanduser()
    if not path.is_file() or path.stat().st_mode & 0o077:
        raise ConfigError('Browser state must exist and be owner-only')
    target = urlsplit(args.event_url)
    if target.scheme != 'https' or target.hostname != 'juke.band':
        raise ConfigError('Event URL must be on https://juke.band')
    loop = asyncio.get_running_loop()
    found = loop.create_future()
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            context = await browser.new_context(storage_state=str(path))
            page = await context.new_page()

            def record(request):
                url = urlsplit(request.url)
                if url.hostname == 'jukeremote.com' and url.path == '/tips/grouped':
                    token = parse_qs(url.query).get('authToken', [None])[0]
                    if token and not found.done():
                        found.set_result(token)

            page.on('request', record)
            await page.goto(args.event_url, wait_until='domcontentloaded', timeout=20000)
            deadline = time.monotonic() + 20
            email_submitted = False
            while not found.done():
                if not email_submitted:
                    email_submitted = await fill_email_prompt(page, args.vote_email)
                if time.monotonic() >= deadline:
                    raise ConfigError('No Juke token request was observed')
                await asyncio.sleep(0.25)
            token = found.result()
            if jwt_expiry(token) - time.time() <= 90:
                raise ConfigError('Browser supplied an expired ID token')
            if args.token_email and str(jwt_claims(token).get('email', '')).casefold() != args.token_email.casefold():
                raise ConfigError('Browser token belongs to a different account')
            save_state(path, await context.storage_state(indexed_db=True))
            await context.close()
        finally:
            await browser.close()
    # This subcommand is intended only as --token-command. Never log its stdout.
    sys.stdout.write(token + '\n')


async def bootstrap_command(args) -> None:
    """Cast one normal headless vote and capture a same-event HAR for HTTP mode."""
    if not args.live:
        raise ConfigError('Bootstrap requires --live because it casts one vote')
    if not args.vote_email:
        raise ConfigError('Bootstrap requires --vote-email')
    if parse_utc(args.ends_at).timestamp() <= time.time():
        raise ConfigError('Event end time has passed')
    target = urlsplit(args.event_url)
    if target.scheme != 'https' or target.hostname != 'juke.band':
        raise ConfigError('Event URL must be on https://juke.band')
    path = Path(args.output_har).expanduser()
    if path.exists():
        raise ConfigError('HAR output exists; choose a new filename')
    state_path = Path(args.state_path).expanduser()
    existing_state = str(state_path) if args.reuse_state and state_path.is_file() else None
    if args.token_email and not existing_state:
        raise ConfigError('Signed-in bootstrap requires --reuse-state and an existing state file')
    previous_umask = os.umask(0o077)
    adapter = None
    state_saved = False
    try:
        adapter = BrowserAdapter(args.event_url, args.song, args.artist, existing_state,
                                 str(path), token_email=args.token_email,
                                 vote_email=args.vote_email)
        result = await adapter.vote(0)
        try:
            save_state(state_path, await adapter._context.storage_state(indexed_db=True))
            state_saved = True
        except ConfigError:
            pass  # The vote already happened; never rerun it just to get state.
    finally:
        try:
            if adapter:
                await adapter.close()
        finally:
            os.umask(previous_umask)
    if not path.is_file():
        raise ConfigError('Vote completed but HAR was not saved; do not repeat it automatically')
    os.chmod(path, 0o600)
    template = load_har_template(path, args.song, args.artist, args.event_url)
    emit('bootstrap', proof=result['proof'], har=str(path), state_saved=state_saved,
         **template.safe_summary())
    if not state_saved:
        emit('warning', reason='guest_state_not_saved; provide a fresh token source before HTTP mode')


async def probe_command(args) -> None:
    """Read-only check for a dated event route, including client-side redirects."""
    from playwright.async_api import async_playwright

    target = urlsplit(args.event_url)
    if target.scheme != 'https' or target.hostname != 'juke.band':
        raise ConfigError('Event URL must be on https://juke.band')
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.goto(args.event_url, wait_until='domcontentloaded', timeout=20000)
            await asyncio.sleep(2)  # Allow the SPA router to redirect missing dates.
            final = urlsplit(page.url)
            dated_route = final.hostname == 'juke.band' and final.path.rstrip('/') == target.path.rstrip('/')
            has_song_entry = await page.get_by_text('Choose A Song', exact=True).count() > 0
            has_requests = await page.get_by_role('heading', name='Current Requests', exact=True).count() > 0
            emit('probe', requested=args.event_url, final=page.url, dated_route=dated_route,
                 song_entry_visible=has_song_entry, requests_visible=has_requests)
        finally:
            await browser.close()


async def status_command(args) -> None:
    """Read one exact current vote count; submit no vote."""
    template = load_har_template(Path(args.har).expanduser(), args.song, args.artist, args.event_url)
    captured_email = normalized(str(template.post_body.get('customerEmail', '')))
    if args.vote_email and captured_email and captured_email != normalized(args.vote_email):
        raise ConfigError('HAR was captured with a different vote email')
    provider = TokenProvider(args.token_file, args.token_command, args.token_email)
    token = provider.get()
    if str(jwt_claims(token).get('sub', '')) != template.auth_subject:
        raise ConfigError('Current token is from a different Juke session than the HAR')
    current = await resolve_live_song(template, token)
    emit('status', song=args.song, artist=args.artist, exact_votes=current.captured_votes)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    inspect = sub.add_parser('inspect-har', help='Read-only HAR and nomination validation')
    inspect.add_argument('--har', required=True)
    inspect.add_argument('--song', required=True)
    inspect.add_argument('--artist', required=True)
    inspect.add_argument('--event-url', required=True)

    deploy = sub.add_parser('deploy', help='Copy code only to SSH hosts')
    deploy.add_argument('--hosts', default='medusa,intrepid')

    auth = sub.add_parser('auth', help='Create a local Playwright login state; user signs in')
    auth.add_argument('--state-path', default='~/.config/juke-vote-prototype/auth-state.json')

    token = sub.add_parser('token-from-browser', help='Output a fresh ID token from headless Juke auth state')
    token.add_argument('--state-path', default='~/.config/juke-vote-prototype/guest-state.json')
    token.add_argument('--event-url', required=True)
    token.add_argument('--token-email')
    token.add_argument('--vote-email')

    bootstrap = sub.add_parser('bootstrap', help='One live headless vote and fresh same-event HAR')
    bootstrap.add_argument('--live', action='store_true')
    bootstrap.add_argument('--event-url', required=True)
    bootstrap.add_argument('--ends-at', required=True)
    bootstrap.add_argument('--song', required=True)
    bootstrap.add_argument('--artist', required=True)
    bootstrap.add_argument('--vote-email', required=True)
    bootstrap.add_argument('--token-email')
    bootstrap.add_argument('--state-path', default='~/.config/juke-vote-prototype/guest-state.json')
    bootstrap.add_argument('--reuse-state', action='store_true', help='Reuse an existing owner-only Juke state')
    bootstrap.add_argument('--output-har', required=True)

    probe = sub.add_parser('probe', help='Read-only check for a dated Juke event page')
    probe.add_argument('--event-url', required=True)

    status = sub.add_parser('status', help='Read-only exact vote total from a live event')
    status.add_argument('--event-url', required=True)
    status.add_argument('--har', required=True)
    status.add_argument('--song', required=True)
    status.add_argument('--artist', required=True)
    status.add_argument('--vote-email')
    status.add_argument('--token-file')
    status.add_argument('--token-command')
    status.add_argument('--token-email')

    run = sub.add_parser('run', help='Start a bounded coordinator on local and SSH hosts')
    run.add_argument('--mode', choices=('simulate', 'http', 'browser'), default='simulate')
    run.add_argument('--hosts', default='local')
    run.add_argument('--song', required=True)
    run.add_argument('--artist', required=True)
    run.add_argument('--alternate-song', nargs=2, action='append', default=[],
                     metavar=('TITLE', 'ARTIST'), help='Another allowed song; repeat for each choice')
    run.add_argument('--alternate-probability', type=float, default=0.1,
                     help='Chance per vote of choosing uniformly from alternate songs (default 0.1)')
    run.add_argument('--event-url')
    run.add_argument('--har')
    run.add_argument('--har-max-age-minutes', type=float, default=30)
    run.add_argument('--token-file')
    run.add_argument('--token-command')
    run.add_argument('--vote-email', help='Email entered in the voting flow')
    run.add_argument('--token-email', help='Optional account email expected in a signed-in JWT')
    run.add_argument('--state-path')
    run.add_argument('--control-file', default='juke-control.json')
    run_pace = run.add_mutually_exclusive_group()
    run_pace.add_argument('--interval', type=float, help='Minimum seconds per voter (default 6)')
    run_pace.add_argument('--votes-per-minute', type=float, help='Requested aggregate rate across voters')
    run.add_argument('--voters', type=int, default=1, help='Logical workers across all hosts')
    run.add_argument('--max-submissions', type=int, default=12)
    run.add_argument('--target-votes', type=int, help='Public vote total at which to stop')
    run.add_argument('--count-poll-seconds', type=float, default=2.0)
    run.add_argument('--max-rate', type=float, help='Authorized aggregate requests per second ceiling')
    run_duration = run.add_mutually_exclusive_group()
    run_duration.add_argument('--ends-at', help='Event end, ISO 8601 with timezone')
    run_duration.add_argument('--until-stopped', action='store_true',
                              help='Explicitly remove submission and time caps; retain rate and stop controls')
    run.add_argument('--live', action='store_true', help='Required before HTTP/browser votes')
    run.add_argument('--reset-control', action='store_true')
    run.add_argument('--continue-on-isolated-failures', action='store_true',
                     help='Skip isolated failed/uncertain attempts without retry; stop on five consecutive or ten of twenty failures')

    control = sub.add_parser('control', help='Adjust a running coordinator via its local file')
    control.add_argument('--control-file', default='juke-control.json')
    control_pace = control.add_mutually_exclusive_group()
    control_pace.add_argument('--interval', type=float)
    control_pace.add_argument('--votes-per-minute', type=float)
    control.add_argument('--voters', type=int)
    control.add_argument('--target-votes', type=int)
    choices = control.add_mutually_exclusive_group()
    choices.add_argument('--pause', dest='pause', action='store_const', const=True, default=None)
    choices.add_argument('--resume', dest='pause', action='store_const', const=False)
    control.add_argument('--stop', action='store_true')

    sub.add_parser('node', help='Internal SSH worker protocol')
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.command == 'node':
            asyncio.run(node_main())
        elif args.command == 'run':
            return asyncio.run(run_cluster(args))
        elif args.command == 'control':
            control_command(args)
        elif args.command == 'deploy':
            deploy_command(args)
        elif args.command == 'auth':
            auth_command(args)
        elif args.command == 'token-from-browser':
            asyncio.run(token_from_browser_command(args))
        elif args.command == 'bootstrap':
            asyncio.run(bootstrap_command(args))
        elif args.command == 'probe':
            asyncio.run(probe_command(args))
        elif args.command == 'status':
            asyncio.run(status_command(args))
        elif args.command == 'inspect-har':
            template = load_har_template(Path(args.har).expanduser(), args.song, args.artist, args.event_url)
            emit('har', **template.safe_summary())
        return 0
    except (ConfigError, VoteError, OSError, subprocess.CalledProcessError) as exc:
        # A subprocess exception can include command arguments. Print its class only.
        emit('error', error=type(exc).__name__ if not isinstance(exc, (ConfigError, VoteError)) else str(exc))
        return 2


if __name__ == '__main__':
    sys.exit(main())
