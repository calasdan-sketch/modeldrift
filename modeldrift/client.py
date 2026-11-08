"""OpenAI-compatible HTTP client (stdlib only).

The client talks to whatever endpoint the USER points it at: a
provider API (key from an environment variable, never stored) or a
keyless local endpoint (Ollama, freellmapi). It never phones home,
never sends data anywhere except the configured endpoint, and never
writes keys to disk.

Endpoint convention: --endpoint is the API base URL, e.g.
http://127.0.0.1:11434/v1 — the client inserts /chat/completions
into the path (before any query string or fragment, unless the
path already ends with it).
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .textsafe import one_line

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
# Responses larger than this are refused (a hostile or broken
# endpoint must not be able to exhaust memory). Real chat
# completions are a few KB; 8 MiB is generous.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
# Only these statuses are retried: they mean "try again later"
# and a rate-limited / gateway-failed request is not billed.
# 500 is NOT retried (it can mean the request ran).
RETRY_STATUSES = (429, 502, 503, 504)
DEFAULT_RETRIES = 2
MAX_RETRY_SLEEP = 30.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect.

    urllib copies the Authorization header onto the redirected
    request, even to another host: a compromised or misconfigured
    endpoint could bounce the bearer key to a server of its
    choosing. A drift monitor talks to exactly one configured
    endpoint, so a redirect is an error, not something to follow.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class EndpointError(Exception):
    """The endpoint could not produce an output (not drift)."""


def is_local_endpoint(endpoint: str) -> bool:
    """True for loopback hosts (keyless use is allowed there)."""
    try:
        host = urllib.parse.urlparse(endpoint).hostname or ""
    except ValueError:
        return False
    return host in LOCAL_HOSTS or host.endswith(".localhost")


def sanitize_endpoint(endpoint: str) -> str:
    """Strip userinfo, query string, and fragment from an endpoint URL.

    Endpoints are stored in baselines, run files, index entries, and
    printed in every report — a URL like
    https://user:pass@host/v1?api_key=SECRET#frag would leak
    credentials into all of them. The sanitized form is the
    identity used everywhere else; two URLs differing only in
    userinfo, query, or fragment are the same endpoint for
    identity. The query string is NOT dropped from the request
    itself (see OpenAIClient: it is reattached after
    /chat/completions) — only from everything stored or printed.
    """
    try:
        parts = urllib.parse.urlparse(endpoint)
    except ValueError:
        return endpoint
    netloc = parts.hostname or ""
    if parts.port:
        netloc += f":{parts.port}"
    return urllib.parse.urlunparse(
        (parts.scheme, netloc, parts.path, parts.params, "", "")
    )


def resolve_api_key(endpoint: str, api_key_env: str,
                    allow_insecure: bool = False) -> str | None:
    """Read the key from the environment only. Never from a file.

    Returns None for keyless local endpoints. Raises EndpointError
    for remote endpoints with no key set, and for a key that would
    travel over cleartext http:// to a non-loopback host (fail
    closed; pass allow_insecure=True / --allow-insecure-http to
    accept that risk on a trusted network).
    """
    key = os.environ.get(api_key_env)
    if key:
        try:
            scheme = urllib.parse.urlparse(endpoint).scheme.lower()
        except ValueError:
            scheme = ""
        if (scheme != "https" and not is_local_endpoint(endpoint)
                and not allow_insecure):
            raise EndpointError(
                "refusing to send an API key over cleartext "
                f"{scheme or 'non-https'}:// to a non-loopback host "
                "(use https://, or pass --allow-insecure-http if the "
                "network is trusted)"
            )
        return key
    if is_local_endpoint(endpoint):
        return None
    raise EndpointError(
        f"no API key: set {api_key_env} in the environment "
        "(modeldrift reads keys from the environment only, never "
        "stores them, and never writes them to files)"
    )


class _RetryableHTTP(Exception):
    def __init__(self, message: str, retry_after: float | None):
        super().__init__(message)
        self.message = message
        self.retry_after = retry_after


def _parse_retry_after(err: urllib.error.HTTPError) -> float | None:
    """Retry-After in seconds (HTTP-date form is ignored)."""
    try:
        raw = err.headers.get("Retry-After") if err.headers else None
        val = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None
    # "nan" / "inf" parse as floats; neither is a usable delay.
    return val if val is not None and math.isfinite(val) else None


class OpenAIClient:
    """Minimal chat-completions client."""

    def __init__(self, endpoint: str, api_key: str | None = None,
                 timeout: int = 120, retries: int = DEFAULT_RETRIES,
                 sleep=time.sleep):
        # Build the REQUEST url by inserting /chat/completions
        # BEFORE any query string or fragment: appending it to the
        # raw string would put it after "?api_key=..." and produce
        # a nonsense path. The query/fragment ride along on the
        # request (some gateways need them); they never appear in
        # display_url, which sanitize_endpoint strips.
        parts = urllib.parse.urlparse(endpoint)
        path = parts.path.rstrip("/")
        if not path.endswith("/chat/completions"):
            path = path + "/chat/completions"
        self.url = urllib.parse.urlunparse(
            (parts.scheme, parts.netloc, path, parts.params,
             parts.query, parts.fragment)
        )
        # Error strings and logs use the sanitized URL only; the raw
        # URL (possibly userinfo/query-bearing) is never printed.
        self.display_url = sanitize_endpoint(self.url)
        self.api_key = api_key
        self.timeout = timeout
        self.retries = max(0, int(retries))
        self._sleep = sleep
        self.last_meta: dict = {}
        # Optional whole-run wall-clock cap (monotonic instant). Once
        # passed, no further request is sent: it errors instead.
        self.deadline_at: float | None = None
        self.deadline_s: float | None = None
        # Every HTTP request attempted (retries included): the
        # honest denominator for "how many calls did this cost".
        self.request_count = 0
        # Endpoint-reported token totals across every successful call.
        self.tokens = {"prompt": 0, "completion": 0, "reported": 0}

    def set_deadline(self, seconds: float | None) -> None:
        """Stop sending requests `seconds` from now (None = no cap)."""
        self.deadline_s = seconds
        self.deadline_at = (None if seconds is None
                            else time.monotonic() + seconds)

    def complete(self, model: str, prompt: str, temperature: float,
                 max_tokens: int) -> str:
        """Return the assistant message content, or raise EndpointError."""
        content, _meta = self.complete_with_meta(
            model, prompt, temperature, max_tokens)
        return content

    def complete_with_meta(self, model: str, prompt: str,
                           temperature: float,
                           max_tokens: int) -> tuple[str, dict]:
        """Like complete(), plus response metadata.

        Returns (content, meta) where meta carries
        "system_fingerprint" and "usage" when the endpoint sent
        them, plus "output_length". Fingerprints are how a check
        can warn that the provider rotated the backing model
        without any probe output changing — a warning, not drift.
        """
        body = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        data = json.dumps(body).encode("utf-8")
        started = time.monotonic()
        payload = self._post_with_retry(data, headers)
        latency_ms = int((time.monotonic() - started) * 1000)
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise EndpointError(
                "endpoint response has no choices[0].message.content "
                f"(got: {one_line(str(payload)[:300])})"
            )
        if isinstance(content, list):
            # List-form content blocks (OpenAI-style parts):
            # join the text parts. A list with no text is a real
            # endpoint oddity, reported as such — not "empty".
            texts = [
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ]
            content = "".join(texts)
            if not content.strip():
                raise EndpointError(
                    "endpoint returned content blocks with no text "
                    f"for {self.display_url}"
                )
        if not isinstance(content, str) or not content.strip():
            raise EndpointError("endpoint returned empty content")
        is_obj = isinstance(payload, dict)
        choice0 = payload["choices"][0] if is_obj else {}
        resolved_model = payload.get("model") if is_obj else None
        finish = choice0.get("finish_reason") if isinstance(choice0, dict) \
            else None
        meta = {
            "system_fingerprint": payload.get("system_fingerprint")
            if is_obj else None,
            "usage": payload.get("usage") if is_obj else None,
            "output_length": len(content),
            # The model string the PROVIDER says answered (an alias
            # may resolve to a dated snapshot here; a change is a
            # direct silent-swap signal).
            "resolved_model": resolved_model
            if isinstance(resolved_model, str) else None,
            "finish_reason": finish if isinstance(finish, str) else None,
            "latency_ms": latency_ms,
        }
        usage = meta["usage"]
        if isinstance(usage, dict):
            pt, ct = usage.get("prompt_tokens"), usage.get("completion_tokens")
            if isinstance(pt, int) and isinstance(ct, int) \
                    and not isinstance(pt, bool) and not isinstance(ct, bool):
                self.tokens["prompt"] += pt
                self.tokens["completion"] += ct
                self.tokens["reported"] += 1
        self.last_meta = meta
        return content, meta

    def _post_with_retry(self, data: bytes, headers: dict):
        """POST once, retrying only 429/502/503/504 (bounded, with
        Retry-After honoured up to MAX_RETRY_SLEEP seconds)."""
        attempt = 0
        while True:
            if (self.deadline_at is not None
                    and time.monotonic() >= self.deadline_at):
                raise EndpointError(
                    f"run deadline of {self.deadline_s:g}s reached; "
                    "request not sent")
            try:
                return self._post_once(data, headers)
            except _RetryableHTTP as e:
                if attempt >= self.retries:
                    raise EndpointError(e.message)
                delay = e.retry_after
                if delay is None:
                    delay = float(2 ** attempt)
                delay = min(max(delay, 0.0), MAX_RETRY_SLEEP)
                if self.deadline_at is not None:
                    delay = min(delay, max(0.0,
                                self.deadline_at - time.monotonic()))
                self._sleep(delay)
                attempt += 1

    def _post_once(self, data: bytes, headers: dict):
        """One POST, abandoned after `timeout` wall-clock seconds in
        total (headers + body). The socket timeout alone restarts on
        every received byte, so an endpoint dripping its status line or
        body one byte at a time would otherwise hang a cron job. The
        worker is a daemon thread: an abandoned request cannot keep the
        process alive."""
        box: dict = {}

        def work():
            try:
                box["ok"] = self._post_once_inner(data, headers)
            except BaseException as e:  # re-raised in the caller
                box["err"] = e

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        worker.join(self.timeout + 1.0)
        if worker.is_alive():
            raise EndpointError(
                "endpoint response not completed within "
                f"{self.timeout}s for {self.display_url} "
                "(slow or stalled; abandoned)")
        if "err" in box:
            raise box["err"]
        return box["ok"]

    def _post_once_inner(self, data: bytes, headers: dict):
        req = urllib.request.Request(
            self.url, data=data, headers=headers, method="POST",
        )
        self.request_count += 1
        try:
            started = time.monotonic()
            with _OPENER.open(req, timeout=self.timeout) as resp:
                # Read in chunks against a wall-clock deadline: the
                # socket timeout alone restarts on every received
                # byte, so a drip-feeding endpoint (1 byte/second)
                # could hang a cron job forever.
                chunks = []
                got = 0
                read = getattr(resp, "read1", resp.read)
                while got <= MAX_RESPONSE_BYTES:
                    if time.monotonic() - started > self.timeout:
                        raise EndpointError(
                            "endpoint response not completed within "
                            f"{self.timeout}s for {self.display_url} "
                            "(slow or stalled; refused)")
                    chunk = read(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    got += len(chunk)
                raw = b"".join(chunks)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise EndpointError(
                    f"endpoint response exceeds {MAX_RESPONSE_BYTES} "
                    f"bytes for {self.display_url} (refused)"
                )
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as e:
                raise EndpointError(
                    "endpoint returned non-UTF-8 output "
                    f"for {self.display_url}: {e}"
                )
            return json.loads(text)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read(300).decode("utf-8", errors="replace")
            except Exception:
                pass
            detail = one_line(detail)
            message = (
                f"endpoint returned HTTP {e.code} for "
                f"{self.display_url}: {detail}"
            )
            if 300 <= e.code < 400:
                message += (" (redirects are never followed: they could "
                            "carry the API key to another host)")
            if e.code in RETRY_STATUSES:
                raise _RetryableHTTP(message, _parse_retry_after(e))
            raise EndpointError(message)
        except urllib.error.URLError as e:
            raise EndpointError(f"cannot reach endpoint {self.display_url}: {e.reason}")
        except (TimeoutError, OSError) as e:
            raise EndpointError(f"endpoint request failed for {self.display_url}: {e}")
        except json.JSONDecodeError as e:
            raise EndpointError(f"endpoint returned non-JSON output: {e}")


def run_probes(client: OpenAIClient, model: str,
               probes: list[dict], early_stop: bool = False) -> list[dict]:
    """Run probes sequentially (avoids provider rate limits).

    Each probe runs `samples` times (probe file, default 3 — the
    drift-vs-noise defence). Returns one entry per probe:
    {"probe_id", "samples": [outputs], "errors": [messages],
     "fingerprints": [per-sample system_fingerprint or None],
     "output_lengths": [per-sample lengths],
     "usage": [per-sample usage dicts or None],
     "resolved_models", "finish_reasons", "latencies_ms": parallel
     per-sample lists}.
    The meta lists are parallel to "samples" (failed attempts
    contribute nothing). Partial failures keep their successful
    samples (consensus from what succeeded, errors noted);
    all-failed probes have empty samples and are errors, never drift.

    early_stop=True stops sampling a probe as soon as a strict
    majority of its planned samples already agree (see
    compare.majority_decided): the verdict is identical to the
    full run, at fewer billed calls. Only the dissent note is lost.
    """
    from .compare import majority_decided  # local: avoid import cycle

    results = []
    for probe in probes:
        samples: list[str] = []
        errors = []
        fingerprints = []
        output_lengths = []
        usage = []
        resolved_models = []
        finish_reasons = []
        latencies = []
        planned = probe.get("samples", 1)
        for _ in range(planned):
            if early_stop and majority_decided(probe, samples, planned):
                break
            try:
                content, meta = client.complete_with_meta(
                    model, probe["prompt"], probe["temperature"],
                    probe["max_tokens"],
                )
                samples.append(content)
                fingerprints.append(meta.get("system_fingerprint"))
                output_lengths.append(meta.get("output_length"))
                usage.append(meta.get("usage"))
                resolved_models.append(meta.get("resolved_model"))
                finish_reasons.append(meta.get("finish_reason"))
                latencies.append(meta.get("latency_ms"))
            except EndpointError as e:
                errors.append(str(e))
        results.append(
            {"probe_id": probe["id"], "samples": samples, "errors": errors,
             "fingerprints": fingerprints,
             "output_lengths": output_lengths, "usage": usage,
             "resolved_models": resolved_models,
             "finish_reasons": finish_reasons,
             "latencies_ms": latencies}
        )
    return results
