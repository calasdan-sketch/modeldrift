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
import os
import urllib.error
import urllib.parse
import urllib.request

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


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


def resolve_api_key(endpoint: str, api_key_env: str) -> str | None:
    """Read the key from the environment only. Never from a file.

    Returns None for keyless local endpoints. Raises EndpointError
    for remote endpoints with no key set.
    """
    key = os.environ.get(api_key_env)
    if key:
        return key
    if is_local_endpoint(endpoint):
        return None
    raise EndpointError(
        f"no API key: set {api_key_env} in the environment "
        "(modeldrift reads keys from the environment only, never "
        "stores them, and never writes them to files)"
    )


STYLES = ("auto", "openai", "anthropic")
ANTHROPIC_VERSION = "2023-06-01"


def detect_style(endpoint: str, style: str = "auto") -> str:
    """Resolve --api-style. auto = anthropic only for api.anthropic.com."""
    if style in ("openai", "anthropic"):
        return style
    try:
        host = urllib.parse.urlparse(endpoint).hostname or ""
    except ValueError:
        host = ""
    return "anthropic" if host == "api.anthropic.com" else "openai"


def default_key_env(style: str) -> str:
    return "ANTHROPIC_API_KEY" if style == "anthropic" else "OPENAI_API_KEY"


class OpenAIClient:
    """Minimal chat client: OpenAI-compatible, or native Anthropic Messages."""

    def __init__(self, endpoint: str, api_key: str | None = None,
                 timeout: int = 120, style: str = "openai"):
        self.style = style
        suffix = "/messages" if style == "anthropic" else "/chat/completions"
        # Build the REQUEST url by inserting /chat/completions
        # BEFORE any query string or fragment: appending it to the
        # raw string would put it after "?api_key=..." and produce
        # a nonsense path. The query/fragment ride along on the
        # request (some gateways need them); they never appear in
        # display_url, which sanitize_endpoint strips.
        parts = urllib.parse.urlparse(endpoint)
        path = parts.path.rstrip("/")
        if not path.endswith(suffix):
            path = path + suffix
        self.url = urllib.parse.urlunparse(
            (parts.scheme, parts.netloc, path, parts.params,
             parts.query, parts.fragment)
        )
        # Error strings and logs use the sanitized URL only; the raw
        # URL (possibly userinfo/query-bearing) is never printed.
        self.display_url = sanitize_endpoint(self.url)
        self.api_key = api_key
        self.timeout = timeout
        self.last_meta: dict = {}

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
        if self.style == "anthropic":
            headers["anthropic-version"] = ANTHROPIC_VERSION
            if self.api_key:
                headers["x-api-key"] = self.api_key
        elif self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            self.url,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as e:
                raise EndpointError(
                    "endpoint returned non-UTF-8 output "
                    f"for {self.display_url}: {e}"
                )
            payload = json.loads(text)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            raise EndpointError(
                f"endpoint returned HTTP {e.code} for {self.display_url}: {detail}"
            )
        except urllib.error.URLError as e:
            raise EndpointError(f"cannot reach endpoint {self.display_url}: {e.reason}")
        except (TimeoutError, OSError) as e:
            raise EndpointError(f"endpoint request failed for {self.display_url}: {e}")
        except json.JSONDecodeError as e:
            raise EndpointError(f"endpoint returned non-JSON output: {e}")
        try:
            if self.style == "anthropic":
                # Join text blocks; thinking/tool blocks are not output.
                content = [b for b in payload["content"]
                           if isinstance(b, dict) and b.get("type") == "text"]
                if not content:
                    raise EndpointError(
                        "endpoint returned no text blocks "
                        f"for {self.display_url}")
            else:
                content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise EndpointError(
                "endpoint response has no "
                + ("content[]" if self.style == "anthropic"
                   else "choices[0].message.content") + " "
                f"(got: {str(payload)[:300]})"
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
        meta = {
            "system_fingerprint": payload.get("system_fingerprint")
            if isinstance(payload, dict) else None,
            "usage": payload.get("usage")
            if isinstance(payload, dict) else None,
            "output_length": len(content),
        }
        self.last_meta = meta
        return content, meta


def run_probes(client: OpenAIClient, model: str,
               probes: list[dict]) -> list[dict]:
    """Run probes sequentially (avoids provider rate limits).

    Each probe runs `samples` times (probe file, default 3 — the
    drift-vs-noise defence). Returns one entry per probe:
    {"probe_id", "samples": [outputs], "errors": [messages],
     "fingerprints": [per-sample system_fingerprint or None],
     "output_lengths": [per-sample lengths],
     "usage": [per-sample usage dicts or None]}.
    The meta lists are parallel to "samples" (failed attempts
    contribute nothing). Partial failures keep their successful
    samples (consensus from what succeeded, errors noted);
    all-failed probes have empty samples and are errors, never drift.
    """
    results = []
    for probe in probes:
        samples = []
        errors = []
        fingerprints = []
        output_lengths = []
        usage = []
        for _ in range(probe.get("samples", 1)):
            try:
                content, meta = client.complete_with_meta(
                    model, probe["prompt"], probe["temperature"],
                    probe["max_tokens"],
                )
                samples.append(content)
                fingerprints.append(meta.get("system_fingerprint"))
                output_lengths.append(meta.get("output_length"))
                usage.append(meta.get("usage"))
            except EndpointError as e:
                errors.append(str(e))
        results.append(
            {"probe_id": probe["id"], "samples": samples, "errors": errors,
             "fingerprints": fingerprints,
             "output_lengths": output_lengths, "usage": usage}
        )
    return results
