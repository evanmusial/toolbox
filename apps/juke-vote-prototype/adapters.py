"""One-vote adapters. A timeout after submission is never retried here."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import time
from dataclasses import replace
from pathlib import Path

from model import HarTemplate, jwt_claims, normalized, utc_now_iso


class VoteError(Exception):
    """A definite failure: no accepted vote was observed."""


class UncertainVote(VoteError):
    """A request may have reached Juke; stop rather than duplicate it."""


async def fill_email_prompt(page, vote_email: str | None) -> bool:
    """Handle only an explicit email field; never take a sign-up action."""
    if not vote_email:
        return False
    if '/p/login' in page.url or '/p/sign-up' in page.url:
        raise VoteError('account_required')
    field = page.locator('input[type="email"]')
    if await field.count() != 1 or not await field.is_visible():
        return False
    form = field.locator('xpath=ancestor::form[1]')
    has_form = await form.count() > 0
    if has_form:
        text = (await form.inner_text()).casefold()
        if (await form.locator('input[type="password"]').count()
                or any(x in text for x in ('sign up', 'create account', 'log in', 'login'))):
            raise VoteError('account_form_not_allowed')
        labels = [x.casefold() for x in await form.locator('button').all_inner_texts()]
        if not any(any(word in label for word in ('continue', 'confirm', 'submit', 'vote', 'request'))
                   for label in labels):
            raise VoteError('email_prompt_control_unknown')
    await field.fill(vote_email)
    if has_form:
        await field.press('Enter')
        return True
    for label in ('Submit', 'Continue', 'Submit Email', 'Confirm Email'):
        control = page.get_by_text(label, exact=True)
        if await control.count() == 1 and await control.is_visible():
            await control.click()
            return True
    raise VoteError('email_prompt_control_unknown')


async def resolve_live_song(template: HarTemplate, token: str | None, client=None) -> HarTemplate:
    """Resolve any current request by title/artist; the HAR need not mention it."""
    import httpx

    own_client = client is None
    client = client or httpx.AsyncClient(timeout=httpx.Timeout(12.0))
    query = dict(template.grouped_query)
    query.update(initiatedAt=utc_now_iso())
    if token:
        query['authToken'] = token
    else:
        query.pop('authToken', None)
    try:
        response = await client.get(template.grouped_url, params=query)
        if response.status_code != 200:
            raise VoteError(f"song_lookup_http_{response.status_code}")
        grouped = response.json()
    except httpx.RequestError as exc:
        raise VoteError("song_lookup_transport") from exc
    except ValueError as exc:
        raise VoteError("song_lookup_bad_json") from exc
    finally:
        if own_client:
            await client.aclose()
    if grouped.get("gigId") != template.gig_id:
        raise VoteError("gig_mismatch")
    matches = [
        item for item in grouped.get("requests", [])
        if normalized(item.get("name", "")) == normalized(template.song)
        and normalized(item.get("artist", "")) == normalized(template.artist)
    ]
    if len(matches) != 1 or not matches[0].get("songId"):
        raise VoteError("nominated_song_not_in_current_requests")
    if matches[0].get("minimum", 0) != 0 or matches[0].get("status", "unplayed") != "unplayed":
        raise VoteError("nominated_song_not_free_and_active")
    return replace(template, song_id=matches[0]["songId"], captured_votes=int(matches[0].get("votes", 0)))


class SimAdapter:
    async def vote(self, worker_id: int, token: str | None = None, min_interval: float = 0) -> dict:
        await asyncio.sleep(0.01)
        return {"record_hash": f"sim-{worker_id}", "proof": "simulated"}

    async def close(self) -> None:
        pass


class HttpAdapter:
    def __init__(self, template: HarTemplate, event_url: str, vote_email: str, client=None):
        import httpx

        self._httpx = httpx
        self.template = template
        self.vote_email = vote_email
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(12.0))
        self._owns_client = client is None
        self._last_post: dict[int, float] = {}
        self.headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": "https://juke.band",
            "Referer": event_url,
        }

    async def vote(self, worker_id: int, token: str | None = None, min_interval: float = 0) -> dict:
        if not token:
            raise VoteError("missing_token")
        if str(jwt_claims(token).get('sub', '')) != self.template.auth_subject:
            raise VoteError('auth_subject_mismatch')
        if not self.template.song_id:
            raise VoteError("song_not_resolved")
        body = copy.deepcopy(self.template.post_body)
        body.update(
            authToken=token,
            createdAt=utc_now_iso(),
            songId=self.template.song_id,
            songName=self.template.song,
            artist=self.template.artist,
            customerEmail=self.vote_email,
        )
        if body.get("type") != "boost" or body.get("votes") != 1:
            raise VoteError("invalid_vote_template")
        if any(body.get(k) != 0 for k in ("amount_subtotal", "amount_total", "amount_earned")):
            raise VoteError("nonzero_amount")
        await asyncio.sleep(max(0, self._last_post.get(worker_id, -1e12) + min_interval - time.monotonic()))
        self._last_post[worker_id] = time.monotonic()
        try:
            response = await self.client.post(self.template.post_url, json=body, headers=self.headers)
        except self._httpx.TimeoutException as exc:
            raise UncertainVote("http_timeout") from exc
        except self._httpx.RequestError as exc:
            raise UncertainVote("http_transport") from exc
        if response.status_code != 200:
            raise VoteError(f"http_{response.status_code}")
        try:
            result = response.json()
        except ValueError as exc:
            raise UncertainVote("invalid_json_response") from exc
        if not isinstance(result, dict) or not result.get("ID"):
            raise UncertainVote("missing_record_id")
        if result.get("songName") != self.template.song or result.get("artist") != self.template.artist or result.get("votes") != 1:
            raise UncertainVote("response_mismatch")
        record_hash = hashlib.sha256(str(result["ID"]).encode()).hexdigest()[:12]
        return {"record_hash": record_hash, "proof": "http_200_record"}

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()


class BrowserAdapter:
    """Headless version of the previously observed Boost -> +1 -> Return flow."""

    def __init__(self, event_url: str, song: str, artist: str, state_path: str | None,
                 har_path: str | None = None, token_email: str | None = None,
                 vote_email: str | None = None):
        self.event_url = event_url
        self.song = song
        self.artist = artist
        self.state_path = Path(state_path).expanduser() if state_path else None
        self.har_path = Path(har_path).expanduser() if har_path else None
        self.token_email = token_email.casefold() if token_email else None
        self.vote_email = vote_email
        self._playwright = None
        self._browser = None
        self._context = None
        self._pages: dict[int, object] = {}
        self._needs_return: set[int] = set()
        self._last_click: dict[int, float] = {}

    async def start(self) -> None:
        from playwright.async_api import async_playwright

        if self.state_path:
            if not self.state_path.is_file():
                raise VoteError("missing_browser_state")
            if self.state_path.stat().st_mode & 0o077:
                raise VoteError("browser_state_not_owner_only")
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(headless=True)
        options = {"storage_state": str(self.state_path)} if self.state_path else {}
        if self.har_path:
            self.har_path.parent.mkdir(parents=True, exist_ok=True)
            options.update(record_har_path=str(self.har_path), record_har_mode="full")
        self._context = await self._browser.new_context(**options)

    async def _page(self, worker_id: int):
        if worker_id not in self._pages:
            page = await self._context.new_page()
            auth_seen = asyncio.get_running_loop().create_future()

            def on_request(request):
                from urllib.parse import parse_qs, urlsplit

                url = urlsplit(request.url)
                if url.hostname == 'jukeremote.com' and url.path == '/tips/grouped':
                    token = parse_qs(url.query).get('authToken', [None])[0]
                    if token and not auth_seen.done():
                        auth_seen.set_result(token)

            if self.token_email:
                page.on('request', on_request)
            await page.goto(self.event_url, wait_until="domcontentloaded", timeout=20000)
            heading = page.get_by_role("heading", name="Current Requests", exact=True)
            deadline = time.monotonic() + 20
            while not await heading.is_visible():
                if '/p/login' in page.url or '/p/sign-up' in page.url:
                    raise VoteError('account_required')
                await self._fill_email_prompt(page)
                if time.monotonic() >= deadline:
                    raise VoteError('requests_page_unavailable')
                await asyncio.sleep(0.25)
            await self._fill_email_prompt(page)
            if self.token_email:
                try:
                    token = await asyncio.wait_for(auth_seen, timeout=10)
                    if str(jwt_claims(token).get('email', '')).casefold() != self.token_email:
                        raise VoteError('browser_account_mismatch')
                except TimeoutError as exc:
                    raise VoteError('browser_account_unverified') from exc
            self._pages[worker_id] = page
        return self._pages[worker_id]

    async def _fill_email_prompt(self, page) -> bool:
        return await fill_email_prompt(page, self.vote_email)

    async def _return_if_needed(self, worker_id: int, page) -> None:
        if worker_id in self._needs_return:
            await page.get_by_text("Return", exact=True).click(timeout=20000)
            self._needs_return.remove(worker_id)
            await page.get_by_role("heading", name="Current Requests", exact=True).wait_for(timeout=10000)

    async def vote(self, worker_id: int, token: str | None = None, min_interval: float = 0,
                   *, song: str | None = None, artist: str | None = None) -> dict:
        from playwright.async_api import TimeoutError as PlaywrightTimeout

        song = self.song if song is None else song
        artist = self.artist if artist is None else artist

        if self._context is None:
            await self.start()
        page = await self._page(worker_id)
        try:
            await self._return_if_needed(worker_id, page)
        except PlaywrightTimeout as exc:
            raise VoteError("return_unavailable") from exc

        selected = False
        for _ in range(3):
            row = page.locator(".songTableRow").filter(has_text=song)
            if await row.count() != 1 or await row.get_by_text(artist, exact=True).count() != 1:
                raise VoteError("song_not_unique_or_missing")
            card = row.locator("..")
            if await card.get_attribute("disabled") == "true":
                raise VoteError("event_closed")
            try:
                await row.get_by_text("Boost", exact=True).click(timeout=10000)
                await self._fill_email_prompt(page)
                dialog = page.get_by_role("dialog").filter(
                    has=page.get_by_text("+1 Vote", exact=True)
                ).last
                await dialog.wait_for(state="visible", timeout=10000)
            except PlaywrightTimeout:
                await self._fill_email_prompt(page)
                continue  # Nothing was submitted; a fresh Boost selection is safe.
            if (await dialog.get_by_role("heading", name=song, exact=True).count() != 1
                    or await dialog.get_by_role("heading", name=artist, exact=True).count() != 1):
                await dialog.get_by_text("Cancel", exact=True).click(timeout=5000)
                continue
            if not await dialog.get_by_text("You have a free vote!", exact=False).is_visible():
                raise VoteError("free_vote_unavailable")
            selected = True
            break
        if not selected:
            raise VoteError("boost_dialog_unavailable")

        observed_requests = []
        accepted_response = asyncio.get_running_loop().create_future()

        def on_request(request):
            from urllib.parse import urlsplit
            endpoint = urlsplit(request.url)
            if request.method != 'POST' or endpoint.hostname != 'jukeremote.com' or endpoint.path != '/tip':
                return
            try:
                body = request.post_data_json
                if (body.get('songName') == song and body.get('artist') == artist
                        and body.get('votes') == 1 and body.get('type') == 'boost'
                        and all(body.get(k) == 0 for k in ('amount_total', 'amount_subtotal', 'amount_earned'))):
                    observed_requests.append(request)
            except (ValueError, TypeError, AttributeError):
                pass

        def on_response(response):
            if response.request in observed_requests and not accepted_response.done():
                accepted_response.set_result(response)

        page.on('request', on_request)
        page.on('response', on_response)
        record_hash = None
        response_confirmed = False
        try:
            # A click timeout can occur after input dispatch. Treat it as uncertain.
            await asyncio.sleep(max(0, self._last_click.get(worker_id, -1e12) + min_interval - time.monotonic()))
            self._last_click[worker_id] = time.monotonic()
            await dialog.get_by_text("+1 Vote", exact=True).click(timeout=10000)
            success = page.get_by_text("Your song has", exact=False).first
            deadline = time.monotonic() + 30
            while True:
                if accepted_response.done():
                    response = accepted_response.result()
                    if response.status != 200:
                        raise VoteError(f'browser_http_{response.status}')
                    try:
                        result = await response.json()
                    except Exception as exc:
                        raise UncertainVote('browser_response_unreadable') from exc
                    if (not isinstance(result, dict) or not result.get('ID')
                            or result.get('songName') != song or result.get('artist') != artist
                            or result.get('votes') != 1):
                        raise UncertainVote('browser_response_mismatch')
                    record_hash = hashlib.sha256(str(result['ID']).encode()).hexdigest()[:12]
                    response_confirmed = True
                    break
                if await success.is_visible():
                    break
                await self._fill_email_prompt(page)
                if time.monotonic() >= deadline:
                    raise UncertainVote('browser_submission_unconfirmed')
                await asyncio.sleep(0.25)
        except PlaywrightTimeout as exc:
            raise UncertainVote("browser_submission_unconfirmed") from exc
        finally:
            page.remove_listener('request', on_request)
            page.remove_listener('response', on_response)

        if response_confirmed:
            # The matching server record proves acceptance even when Juke hides
            # its success phrase. Recover the page without repeating the vote.
            try:
                await page.get_by_text('Return', exact=True).wait_for(state='visible', timeout=8000)
                await page.get_by_text('Return', exact=True).click(timeout=5000)
                await page.get_by_role('heading', name='Current Requests', exact=True).wait_for(timeout=10000)
            except PlaywrightTimeout:
                try:
                    await page.goto(self.event_url, wait_until='domcontentloaded', timeout=20000)
                    await page.get_by_role('heading', name='Current Requests', exact=True).wait_for(timeout=10000)
                except Exception:
                    self._pages.pop(worker_id, None)
                    await page.close()
            return {'record_hash': record_hash, 'proof': 'browser_http_200_record'}

        self._needs_return.add(worker_id)
        try:
            await self._return_if_needed(worker_id, page)
        except PlaywrightTimeout:
            pass  # The success screen already proves the vote; recover next cycle.
        return {"record_hash": None, "proof": "visible_success_screen"}

    async def reset_worker(self, worker_id: int) -> None:
        """Retire a failed page; a later scheduled turn starts fresh, never retries."""
        page = self._pages.pop(worker_id, None)
        self._needs_return.discard(worker_id)
        if page:
            try:
                await asyncio.wait_for(page.close(), timeout=5)
            except Exception:
                pass

    async def close(self) -> None:
        if self._context:
            await self._context.close()  # Required to finish an optional HAR recording.
        if self._browser:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()
