"""GitHub core: credentials, REST and GraphQL calls, retry, spacing between mutations.

`Core(cfg)` takes the `github:` section of the site config (every value comes from there; none is built in):
  identity               app | machine-user (switching it is a config change, no code change)
  api_url, api_version, user_agent
  app_id, installation_id, keychain_app_key      (identity: app; ids are not secrets, the private key is in the keychain)
  keychain_token                                 (identity: machine-user; the fine-grained token is in the keychain)
  jwt_ttl_s, token_refresh_margin_s              (app: JWT lifetime, refresh an installation token this long before it expires)
  retries, retry_base_s                          (retry on 5xx and secondary limits: wait Retry-After, else retry_base_s * 2^n)
  min_mutation_spacing_s                         (least gap between two writes)
`core.own(comments)` keeps those by the identity signed in here: the App's bot user, or the machine user. `core.opened(issues)`
is the same for issues.
Secrets are read at call time (machine user: every call; app: the key when a token is minted or the App asks who it is), held only
in memory,
and never logged or put in an error. Tests pass `transport`, `keychain`, `sleep`, `clock` and `mono` in place of the real ones.
"""

import base64
import json
import logging
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from lib import network

log = logging.getLogger("factory.gh")

IDENTITIES = ("app", "machine-user")
_TOKEN = re.compile(r"[!-~]+")  # visible ASCII on one line: http.client puts a header value that it refuses into its error


class GHError(Exception):
    """A failed GitHub call. Carries the status and GitHub's message, never a credential."""

    def __init__(self, status, message, what=""):
        super().__init__(f"{what} -> {status}: {message}" if what else f"{status}: {message}")
        self.status, self.message = status, message


def passing(e):
    """Is this GHError a fault on GitHub's side, which may be gone on the next try? GraphQL reports one as an answer, not as a 5xx."""
    return e.status >= 500 or "something went wrong while executing your query" in e.message.lower()  # lint: ok HTTP


def roots(e, notes=()):
    """[(exception, notes)] of what is behind this one: each one of a group, or the one it was raised from; else itself. The notes are those
    of all that were passed on the way."""
    notes = (*notes, *getattr(e, "__notes__", ()))
    if isinstance(e, BaseExceptionGroup):
        return [root for one in e.exceptions for root in roots(one, notes)]
    return roots(e.__cause__, notes) if e.__cause__ else [(e, notes)]


def outside(e):
    """Is this exception, of any kind, a fault of GitHub or of the network only, and not of the program that asked?"""
    return all(
        e.status in (0, 429) or passing(e) or "rate limit" in e.message.lower()  # lint: ok HTTP; 0: no answer at all
        if isinstance(e, GHError)
        else network.down(e)
        for e, _ in roots(e)
    )


class ConfigError(Exception):
    pass


def keychain_read(service):
    """The macOS keychain item `service` (a generic password), or ConfigError. The value is never echoed."""
    r = subprocess.run(["security", "find-generic-password", "-s", service, "-w"], check=False, capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        raise ConfigError(f"keychain item {service!r} not found")
    out = r.stdout.strip()
    if re.fullmatch(r"[0-9a-fA-F]+", out) and len(out) % 2 == 0:  # `security -w` hex-encodes some multi-line items (a PEM key)
        text = bytes.fromhex(out).decode("utf-8", "replace")
        if text.startswith("-----"):
            return text.strip()
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # the bearer token must never follow a redirect to another host
        return None


def urllib_transport(method, url, headers, body):
    """(status, lower-cased response headers, body bytes). HTTP errors come back as a status, not an exception."""
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=60) as r:  # lint: ok
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()
    except (urllib.error.URLError, OSError) as e:  # URLError is an OSError; this also catches read timeouts
        raise GHError(0, f"network error: {getattr(e, 'reason', type(e).__name__)}") from None


def _b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def sign_jwt(app_id, private_key_pem, now, ttl_s):
    """An RS256 JWT for the App, signed with the `openssl` command (no new dependency). The key goes in on stdin, never to disk."""
    head = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = _b64url(json.dumps({"iat": int(now) - 60, "exp": int(now) + ttl_s, "iss": str(app_id)}).encode())  # lint: ok
    signing_input = head + b"." + claims
    with tempfile.TemporaryDirectory() as d:
        data = Path(d) / "signing-input"
        data.write_bytes(signing_input)
        r = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", "/dev/stdin", str(data)],
            input=private_key_pem.encode(),
            check=False,
            capture_output=True,
        )
    if r.returncode != 0 or not r.stdout:
        raise ConfigError("openssl could not sign the App JWT (is the keychain item a PEM private key?)")
    return (signing_input + b"." + _b64url(r.stdout)).decode()


def by_app(comments, app_id):
    """Those of these comments that the App's bot user wrote. A person who signs in through the App writes as that person."""
    found = [c for c in comments if (c.get("performed_via_github_app") or {}).get("id") == app_id]
    return [c for c in found if (c.get("user") or {}).get("type") == "Bot"]


def _parse_time(s):
    return datetime.fromisoformat(s).astimezone(UTC).timestamp()


class Core:
    def __init__(self, cfg, transport=urllib_transport, keychain=keychain_read, sleep=time.sleep, clock=time.time, mono=time.monotonic):
        self.cfg = cfg
        self.identity = self._need("identity")
        if self.identity not in IDENTITIES:
            raise ConfigError(f"identity must be one of {IDENTITIES}, not {self.identity!r}")
        if not self._need("api_url").startswith("https://"):
            raise ConfigError("api_url must be https")
        ttl = self._need("jwt_ttl_s")
        if self.identity == "app" and not 0 < ttl <= 540:  # lint: ok (10 min limit less the 60 s back-date)
            raise ConfigError("jwt_ttl_s must be 1 to 540")
        self.transport, self.keychain, self.sleep, self.clock, self.mono = transport, keychain, sleep, clock, mono
        self._token = self._expires = None  # the App's installation token and when it ends (epoch s)
        self._last_mutation = None
        self._me = (None, None)  # the machine user's (token, user id)
        self._bot = None  # the user id of the App's bot

    def _need(self, key):
        if key not in self.cfg:
            raise ConfigError(f"github config is missing {key!r}")
        return self.cfg[key]

    # credentials ------------------------------------------------------------------------------------------------

    def token(self):
        """The bearer token to use now."""
        if self.identity == "machine-user":
            item = self._need("keychain_token")
            value = self.keychain(item)  # read at call time: a rotated token is picked up at once
            if not _TOKEN.fullmatch(value):
                raise ConfigError(f"keychain item {item!r} does not hold a token: one line, no spaces")
            return value
        if self._token is None or self.clock() >= self._expires - self._need("token_refresh_margin_s"):
            self._mint()
        return self._token

    def own(self, comments):
        """Those of these comments, as GitHub returned them, that the factory's identity wrote."""
        if self.identity == "app":
            return by_app(comments, int(self._need("app_id")))
        if not comments:
            return []
        token = self.token()
        if token != self._me[0]:  # another token may be another user's
            self._me = (token, self.rest("GET", "/user")["id"])
        return [c for c in comments if (c.get("user") or {}).get("id") == self._me[1]]

    def opened(self, issues):
        """Those of these issues, as GitHub returned them, that the factory's identity opened. GitHub names the App on its comments
        but not on its issues, so an App's issues are told by the user id of its bot."""
        if self.identity != "app" or not issues:
            return self.own(issues)
        if self._bot is None:
            slug = self._send("GET", "/app", None, bearer=self._jwt())["slug"]
            self._bot = self.rest("GET", f"/users/{slug}%5Bbot%5D")["id"]
        return [i for i in issues if (i.get("user") or {}).get("id") == self._bot]

    def _jwt(self):
        return sign_jwt(self._need("app_id"), self.keychain(self._need("keychain_app_key")), self.clock(), self._need("jwt_ttl_s"))

    def _mint(self):
        jwt = self._jwt()
        path = f"/app/installations/{self._need('installation_id')}/access_tokens"
        data = self._send("POST", path, {}, bearer=jwt, mutation=False)
        self._token, self._expires = data["token"], _parse_time(data["expires_at"])
        log.info("minted an installation token, expires %s", data["expires_at"])

    # calls ------------------------------------------------------------------------------------------------------

    def rest(self, method, path, body=None, accept=None):
        """One REST call. Returns parsed JSON, or the text when `accept` asks for a non-JSON type (a diff)."""
        return self._send(method, path, body, accept=accept, mutation=method != "GET")

    def graphql(self, query, variables=None):
        mutation, attempt = is_mutation(query), 0
        while True:
            data = self._send("POST", "/graphql", {"query": query, "variables": variables or {}}, mutation=mutation)
            if not data.get("errors"):
                return data["data"]
            failed = GHError(200, "; ".join(e.get("message", "?") for e in data["errors"]), "graphql")  # lint: ok
            if mutation or not passing(failed) or attempt >= self._need("retries"):  # a write that failed so may still have been done
                raise failed
            self.sleep(self._need("retry_base_s") * 2**attempt)
            attempt += 1

    def _space(self):
        if self._last_mutation is not None:
            wait = self._need("min_mutation_spacing_s") - (self.mono() - self._last_mutation)
            if wait > 0:
                self.sleep(wait)
        self._last_mutation = self.mono()

    def _send(self, method, path, body, accept=None, bearer=None, mutation=False):
        if not path.startswith("/"):
            raise ValueError("a GitHub path starts with /")  # never send the bearer token to an arbitrary URL
        url = self._need("api_url") + path
        retries, base = self._need("retries"), self._need("retry_base_s")
        refreshed, attempt = False, 0
        while True:
            if mutation:
                self._space()
            headers = {
                "Authorization": f"Bearer {bearer or self.token()}",
                "Accept": accept or "application/vnd.github+json",
                "X-GitHub-Api-Version": self._need("api_version"),
                "User-Agent": self._need("user_agent"),
            }
            raw = None if body is None else json.dumps(body).encode()
            status, rh, data = self.transport(method, url, headers, raw)
            log.debug("%s %s -> %s", method, path, status)
            if status < 300:  # lint: ok
                text = data.decode("utf-8", "replace")
                return text if accept and "json" not in accept else (json.loads(text) if text.strip() else {})
            message = _message(data)
            if status == 401 and self.identity == "app" and bearer is None and not refreshed:  # lint: ok
                self._token, refreshed = None, True  # the installation token was revoked or ended early: mint a new one once
                continue  # (this does not use up a retry)
            limited = status in (403, 429) and ("retry-after" in rh or "secondary rate limit" in message.lower())  # lint: ok
            if (status >= 500 or limited) and attempt < retries:  # lint: ok
                wait = _wait(rh.get("retry-after"), base * 2**attempt)
                attempt += 1
                log.warning("%s %s -> %s, retry %d in %.1fs", method, path, status, attempt, wait)
                self.sleep(wait)
                continue
            raise GHError(status, message, f"{method} {path}")


def is_mutation(query):
    return bool(re.match(r"(\s|#[^\n]*\n)*mutation\b", query))


def _wait(retry_after, fallback):
    try:
        return float(retry_after)
    except (TypeError, ValueError):  # missing, or an HTTP date
        return float(fallback)


def _message(data):
    try:
        return str(json.loads(data).get("message", ""))
    except (ValueError, AttributeError):
        return data.decode("utf-8", "replace")[:200]
