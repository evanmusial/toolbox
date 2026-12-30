# Juke vote test prototype

A bounded command-line prototype for an authorized Juke song-request test. It
coordinates logical workers on the laptop, `medusa`, and `intrepid`. Workers
share a per-worker interval and are staggered evenly across that interval.
Changing the interval or worker count through a local control file takes effect
without restarting the coordinator.
"Voters" means concurrent worker streams using one Juke session and the same
email label; it does not create separate accounts or claim distinct people.

**The simulator is the default.** HTTP and browser modes need `--live` and an
aggregate rate ceiling. They normally use an event end time and submission cap.
An explicit `--until-stopped` opts out of submission and time caps when the
operator requests an uncapped run. Rate, pause, stop, and error handling still
apply. Bounded runs remain the default. The repository contains no credentials.

## Current qualification

- The three-machine simulator, dynamic interval/worker update, mock HTTP vote,
  and local headless browser flow have been tested.
- `medusa` and `intrepid` are reachable through the user's SSH profile. Their
  dedicated virtual environments contain `httpx` and Playwright 1.64.1; each
  launches Playwright Chromium headless shell successfully.
- Single live guest headless votes were confirmed on November 15 and 29,
  including a matching HTTP 200 record and a one-vote public tally increase.
  Live HTTP replay remains unvalidated: the guest request has no JWT, while
  the current replay parser requires one. The
  November 14 HAR came from a signed-in flow, is expired, and that event's
  Boost controls are closed. It is **not** a template for the new email-only
  flow.
- `carrot@example.com` is the email entered in the new flow. No account is
  created by this tool. The site may still create an anonymous session token
  internally; a fresh capture is needed to learn and verify that contract.

## Install and deploy

From the repository root on the laptop:

```sh
python3.14 -m venv apps/juke-vote-prototype/.venv
apps/juke-vote-prototype/.venv/bin/python -m pip install -r apps/juke-vote-prototype/requirements.txt
apps/juke-vote-prototype/.venv/bin/python -m playwright install --only-shell chromium
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py deploy --hosts medusa,intrepid
```

The remote nodes use `~/.local/share/juke-vote-prototype/venv` and the deployed
code in `~/.local/share/juke-vote-prototype/current`. `deploy` copies code and
tests only. It never copies the HAR or authentication state. `medusa` is Ubuntu
24.04; `intrepid` is actually Ubuntu 26.04. Both are x86-64.

## Nominate a new song

Before the event opens, use the read-only probe to tell a dated event page
from the generic team redirect. The previous working Juke URL used
`MM-DD-YYYY`; supply the exact canonical URL for the new event rather than
assuming its date format:

```sh
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py probe \
  --event-url 'https://juke.band/indyfuel/11-15-2026'
```

The operator supplies the **current event URL**, song title, and artist. The
browser mode finds that exact row on the live page. HTTP mode reads a fresh HAR
from the **same active event** to get its vote schema and event IDs, then calls
Juke's current grouped-request endpoint to resolve the nominated song ID. The
song can be absent from the HAR snapshot; it must be present in the live
"Current Requests" list when the run starts. Ambiguous or missing matches stop
the run. A new event needs a new same-event HAR or organizer-provided event
metadata; the old November 14 HAR cannot target another event safely.

For a new event without a HAR, `bootstrap` can create one **headlessly** from
exactly one ordinary free vote for any song currently offered. It starts with
an empty guest browser state if no saved state exists, enters the supplied
email if the site prompts for it, saves the resulting Juke session state, and
requires an explicit `--live` flag:

```sh
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py bootstrap \
  --live --event-url 'https://juke.band/venue/date/song-request' \
  --ends-at '2026-11-15T23:59:00-05:00' \
  --song 'Any Current Request' --artist 'Its Artist' \
  --vote-email carrot@example.com \
  --state-path ~/.config/juke-vote-prototype/guest-state.json \
  --output-har ~/.config/juke-vote-prototype/current-event.har
```

The nominated load-test song can be different from this bootstrap song. If no
song is currently requestable, or the site redirects to account creation,
bootstrap stops. The guest browser flow was verified live on November 15 and
29. Bootstrap's post-vote HAR parser still expects a JWT and rejects the
captured guest schema after a successful vote; never rerun a bootstrap solely
because that parsing step failed. Plain bounded browser runs avoid that parser.

Read-only HAR check:

```sh
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py inspect-har \
  --har /private/path/current-event.har \
  --event-url 'https://juke.band/venue/date/song-request' \
  --song 'Nominated Song' --artist 'Nominated Artist'
```

## Run a three-machine simulation

```sh
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py run \
  --mode simulate --hosts local,medusa,intrepid \
  --song Example --artist Example --interval 6 --voters 6 \
  --max-submissions 12 --control-file /tmp/juke-control.json
```

This performs no Juke requests. The laptop opens one persistent SSH worker
process on each remote machine. It schedules six logical workers across the
three machines, with one slot every `interval / voters` seconds. Each logical
worker submits no more often than its own `interval`. Slow or busy workers
skip slots; they do not catch up in a burst. Closing the coordinator ends the
SSH workers.
Use `--votes-per-minute` instead of `--interval` when you want to set the
aggregate rate directly; the coordinator derives one shared per-worker
interval from that rate and the worker count.

## HTTP mode (primary)

Provide a **fresh Juke session token** from an owner-controlled
`--token-command` or an owner-only `--token-file`. The command must print only
one token. A token command can refresh it when asked; the captured HAR token
expires after roughly one hour and is never reused by this prototype. The HAR
does not contain a refresh token. Do not put tokens on the command line or in
the repo. The runner checks that the fresh token's Firebase subject matches
the subject in the same-event HAR; the vote email is a separate field.

One built-in token command launches a headless Juke page with the saved guest
state only when a new token is needed, captures its token from the site's
normal grouped-request GET, refreshes the owner-only state, and **casts no
vote**. Use it as the value of `--token-command` if Juke does not provide a
separate test credential:

```text
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py token-from-browser --event-url https://juke.band/venue/date/song-request --state-path ~/.config/juke-vote-prototype/guest-state.json --vote-email carrot@example.com
```

This still uses a headless browser about once per token renewal, while the
actual vote workload remains HTTP only. A Juke-provided refresh credential
and owner-controlled token command would remove that browser dependency.

```sh
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py run \
  --mode http --live --hosts local,medusa,intrepid \
  --event-url 'https://juke.band/venue/date/song-request' \
  --ends-at '2026-11-15T23:59:00-05:00' \
  --har /private/path/fresh-same-event.har \
  --token-command '/private/path/print-current-juke-id-token' \
  --vote-email carrot@example.com \
  --song 'Nominated Song' --artist 'Nominated Artist' \
  --interval 6 --voters 6 --max-rate 1 \
  --target-votes 5000 --max-submissions 5000 \
  --control-file /tmp/juke-control.json
```

The preflight performs one **read-only** lookup of the current requests and
checks the nomination, active song status, zero minimum, and event gig ID.
Each worker then sends one zero-dollar `votes: 1` boost per scheduled turn. A
vote is confirmed only by HTTP 200 with a matching song and returned record
ID. Timeouts and malformed replies are **ambiguous**: the run stops without
retrying them. Any HTTP error also stops the run. The HAR must have been
captured within 30 minutes of starting; `--har-max-age-minutes` can adjust that
bound for an authorized workflow.

The coordinator reads the exact public song count from Juke's grouped-request
API. It polls at most every two seconds by default, reduces to one worker near
`--target-votes`, and stops at the target or a conservative guard that may
finish slightly early rather than overshoot. `--max-submissions` remains an
independent hard cap on requests sent by this tool. If the guard stops early,
use the read-only `status` command to inspect the exact total before deciding
whether another bounded run is warranted.

```sh
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py status \
  --event-url 'https://juke.band/venue/date/song-request' \
  --har /private/path/fresh-same-event.har \
  --token-command '/private/path/print-current-juke-id-token' \
  --vote-email carrot@example.com \
  --song 'Nominated Song' --artist 'Nominated Artist'
```

The backend's duplicate handling is still unverified. A single authorized
canary and an exact count readback are required before a sustained production
run. Juke's UI rounds totals above 1,000, so the rounded page label is not an
exact count proof.

## Headless browser fallback

The fallback follows the observed UI flow: locate the exact song and artist,
select Boost, verify the free `+1 Vote` dialog, submit once, enter
`carrot@example.com` if an email prompt appears, wait for "Your song has been
requested", and select Return. It cancels wrong-song dialogs and does not
retry an ambiguous submission. Browser pages are headless on the assigned
machines, and account sign-up redirects stop the flow.

No account state is required for a guest flow. If the site instead requires
sign-in to an **existing** account, this optional command lets the user sign
in manually (it never creates an account):

```sh
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py auth \
  --state-path ~/.config/juke-vote-prototype/auth-state.json
```

The state file from bootstrap or optional existing-account sign-in can contain
Juke/Firebase refresh credentials. It is saved owner-only, with Google sign-in
cookies and non-Juke origins removed. If browser mode needs that same session
on remote hosts, it must be provisioned separately, owner-only, at the **same
path on each host**. The CLI does not copy it. Otherwise omit `--state-path`
and let each headless worker start an email-only guest session.

```sh
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py run \
  --mode browser --live --hosts local,medusa,intrepid \
  --event-url 'https://juke.band/venue/date/song-request' \
  --ends-at '2026-11-15T23:59:00-05:00' \
  --har /private/path/fresh-same-event.har \
  --token-command '/private/path/print-current-juke-id-token' \
  --vote-email carrot@example.com \
  --song 'Nominated Song' --artist 'Nominated Artist' \
  --interval 6 --voters 6 --max-rate 1 \
  --target-votes 5000 --max-submissions 5000 \
  --control-file /tmp/juke-control.json
```

The HAR/token in browser mode are used only for **read-only exact-count
checks**, not HTTP vote replay. Without that count source, omit `--target-votes`
and use only the bounded `--max-submissions` cap.

For the verified guest flow, the same-event HAR can supply public count
metadata without a JWT. Browser mode then omits `--token-file` and
`--token-command`; the HAR is used only to locate the grouped GET endpoint and
check the event, and each count is read live. Authenticated HTTP replay still
requires a fresh JWT and fresh capture. A browser run with `--target-votes`
can omit `--ends-at`: the public target is its automatic stopping condition,
with `--max-submissions` as an independent request ceiling. It reduces to one
worker near the target and reconciles the public count with no votes pending.

## Mix nominations in a slow run

Browser and simulator modes accept repeated `--alternate-song 'Title' 'Artist'`
options. Each scheduled vote chooses the primary nomination with probability
`1 - --alternate-probability` (default 90 percent); otherwise it chooses uniformly
from the supplied alternatives. Every browser vote verifies its own title,
artist, and free-vote dialog. Results record which song was voted for. This is
an independent random choice per vote, so short runs can differ from 90/10.

For a single slow worker, use `--interval 60 --voters 1 --max-rate 0.016667`
with an explicit `--ends-at` and `--max-submissions` limit. The existing control
file can pause or stop the run. Mixed nominations cannot use HTTP mode or a
public `--target-votes`; use a bounded submission limit instead.

## Update a running session

When explicitly requested, `--continue-on-isolated-failures` skips a failed or
uncertain scheduled attempt without replaying it, retires that browser page,
and lets later normal slots continue on fresh pages. Every attempted vote still
consumes the submission budget, and the public tally remains the target source.
The run stops on five consecutive observed failures or ten failures in the
last twenty outcomes. Rate-limit/auth refusals, a closed event, an unavailable
free nomination, and loss of the exact count source still stop the run. The
default remains stopping on the first error.

To explicitly run without a submission or time cap, start a new run with
`--until-stopped` instead of `--ends-at`. This also overrides `--max-submissions`.
For example, three workers with `--interval 30 --max-rate 0.1` submit about six
votes per minute, staggered ten seconds apart. Stop or pause it through the
same control file. Errors or a closed event stop the run without automatic retry.

In another laptop terminal, use the same control file:

```sh
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py control \
  --control-file /tmp/juke-control.json --interval 8 --voters 6
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py control \
  --control-file /tmp/juke-control.json --votes-per-minute 30 --voters 6
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py control \
  --control-file /tmp/juke-control.json --pause
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py control \
  --control-file /tmp/juke-control.json --resume
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py control \
  --control-file /tmp/juke-control.json --target-votes 5500
apps/juke-vote-prototype/.venv/bin/python apps/juke-vote-prototype/juke_vote.py control \
  --control-file /tmp/juke-control.json --stop
```

All workers receive the same new interval and are staggered by the laptop's
coordinator. The startup `--max-rate` ceiling and `--max-submissions` cap
cannot be raised through the control file. A nomination change starts a new
bounded run; this prevents old-event or old-song work from leaking into a new
nomination.

Live runs require an explicit instruction from the user. Setup and simulation
do not authorize voting. Every run needs a traffic ceiling and either explicit
end limits or the operator's request to continue until stopped.
