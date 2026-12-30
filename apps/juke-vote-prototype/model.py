"""Validated inputs for the Juke vote test prototype.

HAR bodies contain account identifiers and tokens. Never print a loaded template.
"""

from __future__ import annotations

import base64
import copy
import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit


class ConfigError(ValueError):
    pass


def normalized(value: str) -> str:
    return " ".join(value.split()).casefold()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_utc(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ConfigError("Expected an ISO 8601 date/time") from exc
    if result.tzinfo is None:
        raise ConfigError("Date/time must include a timezone")
    return result.astimezone(timezone.utc)


def jwt_claims(token: str) -> dict:
    """Read claims without claiming to verify the token's signature."""
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        claims = json.loads(base64.urlsafe_b64decode(part))
        if not isinstance(claims, dict):
            raise ValueError('JWT payload is not an object')
        return claims
    except (IndexError, ValueError, KeyError, TypeError) as exc:
        raise ConfigError("Token has no readable JWT claims") from exc


def jwt_expiry(token: str) -> int:
    try:
        return int(jwt_claims(token)["exp"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ConfigError("Token has no readable JWT expiry") from exc


@dataclass(frozen=True)
class HarTemplate:
    post_url: str
    post_body: dict
    grouped_url: str
    grouped_query: dict
    song: str
    artist: str
    song_id: str
    gig_id: str
    auth_subject: str
    captured_votes: int
    captured_at: str

    def safe_summary(self) -> dict:
        return {
            "song": self.song,
            "artist": self.artist,
            "captured_votes": self.captured_votes,
            "captured_at": self.captured_at,
            "has_song_id": bool(self.song_id),
            "has_gig_id": bool(self.gig_id),
            "zero_cost": self.post_body.get("amount_total") == 0,
        }

    def node_config(self) -> dict:
        # Contains private account data. Send over SSH stdin; never log it.
        return asdict(self)


def load_har_template(path: Path, song: str, artist: str, event_url: str,
                      *, allow_guest_count: bool = False) -> HarTemplate:
    try:
        entries = json.loads(path.read_text())["log"]["entries"]
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise ConfigError("Cannot read HAR entries") from exc

    tip_entry = None
    for entry in entries:
        request = entry.get("request", {})
        url = urlsplit(request.get("url", ""))
        if request.get("method") == "POST" and url.hostname == "jukeremote.com" and url.path == "/tip":
            tip_entry = entry
    if tip_entry is None:
        raise ConfigError("HAR has no Juke vote POST")

    request = tip_entry["request"]
    try:
        body = json.loads(request["postData"]["text"])
    except (KeyError, ValueError, TypeError) as exc:
        raise ConfigError("Vote POST has no JSON body") from exc
    if any(body.get(key) != 0 for key in ("amount_subtotal", "amount_total", "amount_earned")):
        raise ConfigError("HAR vote was not zero cost")
    if body.get("type") != "boost" or body.get("votes") != 1:
        raise ConfigError("HAR POST is not a one-vote boost")
    token = body.get('authToken')
    auth_subject = str(jwt_claims(token).get('sub', '')) if token else ''
    if not auth_subject and not allow_guest_count:
        raise ConfigError("HAR vote has no authenticated subject")

    referrer = next((h.get("value", "") for h in request.get("headers", []) if h.get("name", "").lower() == "referer"), "")
    target, captured = urlsplit(event_url), urlsplit(referrer)
    if target.scheme != "https" or target.hostname != "juke.band" or captured.hostname != "juke.band":
        raise ConfigError("Event URL and HAR referrer must both be on Juke")

    vote_url = urlsplit(request["url"])
    vote_query = parse_qs(vote_url.query, keep_blank_values=True)
    guest_count_only = allow_guest_count and not auth_subject
    if not (guest_count_only and not vote_query) and (set(vote_query) != {"sid"} or len(vote_query["sid"]) != 1):
        raise ConfigError("Unexpected Juke vote URL query")

    selected = None
    grouped_url = None
    grouped_query = None
    for entry in reversed(entries):
        grouped_request = entry.get("request", {})
        url = urlsplit(grouped_request.get("url", ""))
        if grouped_request.get("method") != "GET" or url.hostname != "jukeremote.com" or url.path != "/tips/grouped":
            continue
        try:
            grouped = json.loads(entry["response"]["content"]["text"])
        except (KeyError, ValueError, TypeError):
            continue
        if grouped.get("gigId") != body.get("gigId"):
            continue
        grouped_url = urlunsplit((url.scheme, url.netloc, url.path, "", ""))
        grouped_query = {k: v[0] for k, v in parse_qs(url.query).items() if k != "authToken"}
        matches = [
            item for item in grouped.get("requests", [])
            if normalized(item.get("name", "")) == normalized(song)
            and normalized(item.get("artist", "")) == normalized(artist)
        ]
        if len(matches) > 1:
            raise ConfigError("Song and artist match multiple requests")
        if matches:
            selected = matches[0]
            break
    if grouped_url is None:
        raise ConfigError("HAR has no matching grouped-request endpoint for this event")

    body = copy.deepcopy(body)
    body.pop("authToken", None)  # The captured ID token is expired; never reuse it.
    body.update(songId=selected["songId"] if selected else "", songName=song, artist=artist)
    return HarTemplate(
        post_url=request["url"],
        post_body=body,
        grouped_url=grouped_url,
        grouped_query=grouped_query,
        song=song,
        artist=artist,
        song_id=selected["songId"] if selected else "",
        gig_id=body["gigId"],
        auth_subject=auth_subject,
        captured_votes=int(selected.get("votes", 0)) if selected else 0,
        captured_at=tip_entry["startedDateTime"],
    )


@dataclass(frozen=True)
class Control:
    interval_seconds: float
    voters: int
    max_submissions: int | None
    max_rate_per_second: float
    target_votes: int | None = None
    paused: bool = False
    stop: bool = False

    def validate(self) -> None:
        if not 0.5 <= self.interval_seconds <= 3600:
            raise ConfigError("Interval must be between 0.5 and 3600 seconds")
        if not 1 <= self.voters <= 64:
            raise ConfigError("Voters must be between 1 and 64")
        if self.max_submissions is not None and self.max_submissions < 1:
            raise ConfigError("Max submissions must be positive")
        if self.target_votes is not None and self.target_votes < 1:
            raise ConfigError("Target votes must be positive")
        if self.max_rate_per_second <= 0 or self.voters / self.interval_seconds > self.max_rate_per_second + 1e-9:
            raise ConfigError("Requested voters/interval exceeds the rate ceiling")


def read_control(path: Path) -> Control:
    try:
        result = Control(**json.loads(path.read_text()))
        result.validate()
        return result
    except (OSError, ValueError, TypeError) as exc:
        raise ConfigError(f"Invalid control file: {path}") from exc


def write_control(path: Path, control: Control) -> None:
    control.validate()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(asdict(control), file, indent=2)
            file.write("\n")
        os.replace(temp, path)
        os.chmod(path, 0o600)
    finally:
        if temp.exists():
            temp.unlink()
