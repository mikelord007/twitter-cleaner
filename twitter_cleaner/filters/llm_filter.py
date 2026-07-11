from __future__ import annotations

import json
import urllib.error
import urllib.request
import warnings
from pathlib import Path
from typing import Protocol

import click


CLASSIFY_BATCH_SIZE = 20
DEBUG_LOG_FILE = Path.cwd() / "llm_debug.txt"


def _write_debug_log(
    tweets: list[str],
    results: list[bool] | None,
    raw: str,
    batch_num: int,
) -> None:
    """Append one batch to llm_debug.txt. Pass results=None to log a parse failure."""
    mode = "w" if batch_num == 1 else "a"
    with open(DEBUG_LOG_FILE, mode, encoding="utf-8") as f:
        f.write(f"=== Batch {batch_num} ===\n")
        f.write(f"Raw response: {raw}\n\n")
        if results is None:
            f.write("  [PARSE FAILURE — could not decode response as JSON array]\n")
        else:
            for i, (tweet, match) in enumerate(zip(tweets, results), 1):
                label = "YES" if match else "NO "
                f.write(f"  {i:>2}. [{label}] {tweet}\n")
        f.write("\n")


def _strip_code_fence(text: str) -> str:
    """Remove markdown code fences that some models wrap their response in."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]  # drop opening ```json line
        text = text.rsplit("```", 1)[0]  # drop closing ```
    return text.strip()


class LLMClient(Protocol):
    def classify_batch(self, tweets: list[str], description: str, on_progress=None) -> list[bool]:
        """Return a bool per tweet: True = matches description, False = skip."""
        ...


class _OpenAICompatibleFilter:
    """Base for any provider that speaks the OpenAI chat completions API."""

    _base_url: str
    _default_model: str

    def __init__(self, api_key: str, model: str | None = None, debug: bool = False) -> None:
        self._api_key = api_key
        self._model = model or self._default_model
        self._debug = debug

    def _extra_headers(self) -> dict[str, str]:
        return {}

    def classify_batch(self, tweets: list[str], description: str, on_progress=None) -> list[bool]:
        results: list[bool] = []
        for i in range(0, len(tweets), CLASSIFY_BATCH_SIZE):
            chunk = tweets[i:i + CLASSIFY_BATCH_SIZE]
            batch_num = i // CLASSIFY_BATCH_SIZE + 1
            results.extend(self._classify_chunk(chunk, description, batch_num=batch_num))
            if on_progress:
                on_progress(min(i + CLASSIFY_BATCH_SIZE, len(tweets)), len(tweets))
        return results

    def _classify_chunk(self, tweets: list[str], description: str, batch_num: int = 1) -> list[bool]:
        numbered = "\n".join(f'{i + 1}. "{t}"' for i, t in enumerate(tweets))
        prompt = (
            f'For each tweet, decide if it matches this description: "{description}"\n'
            f"Reply with ONLY a JSON array of true/false, one value per tweet, in order. "
            f"No explanation.\n\n"
            f"{numbered}"
        )
        payload = json.dumps({
            "model": self._model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max(50, len(tweets) * 8),
            "temperature": 0,
        }).encode()

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            **self._extra_headers(),
        }
        req = urllib.request.Request(self._base_url, data=payload, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read())
            content = data["choices"][0]["message"]["content"].strip()
            try:
                parsed = json.loads(_strip_code_fence(content))
            except json.JSONDecodeError:
                if self._debug:
                    _write_debug_log(tweets, None, content, batch_num)
                warnings.warn(f"LLM response is not valid JSON — skipping chunk. Raw: {content!r}", stacklevel=3)
                return [False] * len(tweets)
            if isinstance(parsed, list) and len(parsed) == len(tweets):
                results = [bool(r) for r in parsed]
                if self._debug:
                    self._print_debug(tweets, results, content, batch_num)
                return results
            if self._debug:
                _write_debug_log(tweets, None, content, batch_num)
            warnings.warn(
                f"LLM returned {len(parsed) if isinstance(parsed, list) else '?'} results "
                f"for {len(tweets)} tweets — skipping chunk.",
                stacklevel=3,
            )
            return [False] * len(tweets)
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode())
                detail = body.get("error", {}).get("message") or str(body)
            except Exception:
                detail = e.reason
            if e.code == 401:
                raise click.ClickException(
                    f"LLM API authentication failed (401): {detail}\n"
                    "Check that your API key is correct and has not expired."
                )
            if e.code == 429:
                raise click.ClickException(
                    f"LLM API error (429): {detail}\n"
                    "The model may be at capacity. Try a different one with --llm-model, e.g.:\n"
                    "  --llm-model mistralai/mistral-7b-instruct:free\n"
                    "  --llm-model qwen/qwen-2.5-7b-instruct:free\n"
                    "Browse all free models at openrouter.ai/models?q=free"
                )
            if e.code == 404:
                raise click.ClickException(
                    f"LLM model not found (404): {self._model!r}\n"
                    "The model may have been removed or renamed. "
                    "Specify a different one with --llm-model.\n"
                    "Browse available models at openrouter.ai/models"
                )
            warnings.warn(f"LLM API error {e.code}: {detail} — chunk skipped.", stacklevel=3)
            return [False] * len(tweets)
        except urllib.error.URLError as e:
            warnings.warn(f"LLM API unreachable: {e.reason} — chunk skipped.", stacklevel=3)
            return [False] * len(tweets)
        except KeyError as e:
            warnings.warn(f"LLM response unexpected format: {e} — chunk skipped.", stacklevel=3)
            return [False] * len(tweets)

    def _print_debug(self, tweets: list[str], results: list[bool], raw: str, batch_num: int) -> None:
        from rich.console import Console
        from rich.table import Table
        c = Console()
        table = Table(title=f"Batch {batch_num} — raw: {raw}", show_lines=True)
        table.add_column("#", style="dim", width=3)
        table.add_column("Tweet", overflow="fold")
        table.add_column("Match", width=6)
        for i, (tweet, match) in enumerate(zip(tweets, results), 1):
            table.add_row(str(i), tweet[:120], "[green]yes[/]" if match else "[red]no[/]")
        c.print(table)
        _write_debug_log(tweets, results, raw, batch_num)


class OpenAIFilter(_OpenAICompatibleFilter):
    """OpenAI chat completions API."""
    _base_url = "https://api.openai.com/v1/chat/completions"
    _default_model = "gpt-4o-mini"


class OpenRouterFilter(_OpenAICompatibleFilter):
    """OpenRouter — gives access to hundreds of models with one API key."""
    _base_url = "https://openrouter.ai/api/v1/chat/completions"
    _default_model = "gpt-4o-mini"

    def _extra_headers(self) -> dict[str, str]:
        return {"X-Title": "twtr-cleaner"}


class AnthropicFilter:
    """Anthropic Messages API."""

    _default_model = "claude-haiku-4-5-20251001"

    def __init__(self, api_key: str, model: str | None = None, debug: bool = False) -> None:
        self._api_key = api_key
        self._model = model or self._default_model
        self._debug = debug

    def classify_batch(self, tweets: list[str], description: str, on_progress=None) -> list[bool]:
        results: list[bool] = []
        for i in range(0, len(tweets), CLASSIFY_BATCH_SIZE):
            chunk = tweets[i:i + CLASSIFY_BATCH_SIZE]
            batch_num = i // CLASSIFY_BATCH_SIZE + 1
            results.extend(self._classify_chunk(chunk, description, batch_num=batch_num))
            if on_progress:
                on_progress(min(i + CLASSIFY_BATCH_SIZE, len(tweets)), len(tweets))
        return results

    def _classify_chunk(self, tweets: list[str], description: str, batch_num: int = 1) -> list[bool]:
        numbered = "\n".join(f'{i + 1}. "{t}"' for i, t in enumerate(tweets))
        prompt = (
            f'For each tweet, decide if it matches this description: "{description}"\n'
            f"Reply with ONLY a JSON array of true/false, one value per tweet, in order. "
            f"No explanation.\n\n"
            f"{numbered}"
        )
        payload = json.dumps({
            "model": self._model,
            "max_tokens": max(50, len(tweets) * 8),
            "messages": [{"role": "user", "content": prompt}],
        }).encode()

        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=payload,
            headers={
                "x-api-key": self._api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read())
            content = data["content"][0]["text"].strip()
            try:
                parsed = json.loads(content)
            except json.JSONDecodeError:
                if self._debug:
                    _write_debug_log(tweets, None, content, batch_num)
                warnings.warn(f"Anthropic response is not valid JSON — skipping chunk. Raw: {content!r}", stacklevel=3)
                return [False] * len(tweets)
            if isinstance(parsed, list) and len(parsed) == len(tweets):
                results = [bool(r) for r in parsed]
                if self._debug:
                    self._print_debug(tweets, results, content, batch_num)
                return results
            if self._debug:
                _write_debug_log(tweets, None, content, batch_num)
            warnings.warn(
                f"Anthropic returned {len(parsed) if isinstance(parsed, list) else '?'} results "
                f"for {len(tweets)} tweets — skipping chunk.",
                stacklevel=3,
            )
            return [False] * len(tweets)
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode())
                detail = body.get("error", {}).get("message") or str(body)
            except Exception:
                detail = e.reason
            if e.code == 401:
                raise click.ClickException(
                    f"Anthropic API authentication failed (401): {detail}\n"
                    "Check that your ANTHROPIC_API_KEY is correct and has not expired."
                )
            if e.code == 429:
                raise click.ClickException(f"Anthropic API rate limit (429): {detail}")
            warnings.warn(f"Anthropic API error {e.code}: {detail} — chunk skipped.", stacklevel=3)
            return [False] * len(tweets)
        except urllib.error.URLError as e:
            warnings.warn(f"Anthropic API unreachable: {e.reason} — chunk skipped.", stacklevel=3)
            return [False] * len(tweets)
        except (KeyError, json.JSONDecodeError) as e:
            warnings.warn(f"Anthropic response parse error: {e} — chunk skipped.", stacklevel=3)
            return [False] * len(tweets)

    def _print_debug(self, tweets: list[str], results: list[bool], raw: str, batch_num: int) -> None:
        from rich.console import Console
        from rich.table import Table
        c = Console()
        table = Table(title=f"Batch {batch_num} — raw: {raw}", show_lines=True)
        table.add_column("#", style="dim", width=3)
        table.add_column("Tweet", overflow="fold")
        table.add_column("Match", width=6)
        for i, (tweet, match) in enumerate(zip(tweets, results), 1):
            table.add_row(str(i), tweet[:120], "[green]yes[/]" if match else "[red]no[/]")
        c.print(table)
        _write_debug_log(tweets, results, raw, batch_num)


class KeywordFilter:
    """Simple keyword/substring filter — no API needed."""

    def __init__(self, keywords: list[str]) -> None:
        self._keywords = [k.lower() for k in keywords]

    def classify_batch(self, tweets: list[str], description: str) -> list[bool]:
        return [
            any(kw in tweet.lower() for kw in self._keywords)
            for tweet in tweets
        ]


def build_llm_filter(provider: str, api_key: str, model: str | None = None, debug: bool = False) -> LLMClient:
    provider = provider.lower()
    if provider == "openai":
        return OpenAIFilter(api_key, model, debug=debug)
    elif provider in ("anthropic", "claude"):
        return AnthropicFilter(api_key, model, debug=debug)
    elif provider == "openrouter":
        return OpenRouterFilter(api_key, model, debug=debug)
    raise ValueError(f"Unknown LLM provider: {provider!r}. Choose 'openai', 'anthropic', or 'openrouter'.")
