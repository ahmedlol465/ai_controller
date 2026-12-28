"""Architecture guards: the reasoning pipeline must never call an AI API.

These static checks fail the build if someone later adds an AI SDK, an API
endpoint, or dynamic code execution of model output.
"""

from __future__ import annotations

import re
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent / "computer_agent"
SOURCES = {p: p.read_text(encoding="utf-8") for p in sorted(PKG.rglob("*.py"))}

# Concrete AI endpoints / SDKs / API credentials that are forbidden anywhere in the package.
FORBIDDEN_API = [
    r"api\.deepseek\.com",
    r"api\.openai\.com",
    r"api\.anthropic\.com",
    r"generativelanguage\.googleapis\.com",
    r"openrouter\.ai",
    r"api\.groq\.com",
    r"api\.mistral\.ai",
    r"\bopenai\b",
    r"\banthropic\b",
    r"\bgemini\b",
    r"\blitellm\b",
    r"\bollama\b",
    r"huggingface",
    r"OPENAI_API_KEY",
    r"DEEPSEEK_API_KEY",
    r"ANTHROPIC_API_KEY",
    r"GEMINI_API_KEY",
    r"api_key\s*=",
    r"Authorization['\"]?\s*[:=]\s*['\"]?Bearer",
]

# HTTP client libraries that would indicate direct model endpoint calls.
FORBIDDEN_CLIENTS = [r"\bimport\s+requests\b", r"\bfrom\s+requests\b", r"\bimport\s+httpx\b", r"\bimport\s+aiohttp\b", r"urllib\.request", r"\bimport\s+openai\b", r"\bfrom\s+openai\b"]

# Dynamic code execution of model output.
FORBIDDEN_DYNAMIC = [r"\beval\(", r"\bexec\(", r"pickle\.loads\(", r"os\.system\(", r"shell\s*=\s*True"]


def _scan(patterns: list[str]) -> list[str]:
    hits = []
    for path, text in SOURCES.items():
        for pat in patterns:
            for m in re.finditer(pat, text, flags=re.IGNORECASE):
                line = text.count("\n", 0, m.start()) + 1
                hits.append(f"{path.relative_to(PKG.parent)}:{line}: {m.group(0)!r} matches /{pat}/")
    return hits


def test_no_ai_api_endpoints_or_sdks_in_package():
    assert _scan(FORBIDDEN_API) == []
    assert _scan(FORBIDDEN_CLIENTS) == []


def test_no_dynamic_code_execution_of_ai_output():
    assert _scan(FORBIDDEN_DYNAMIC) == []


def test_only_network_destination_is_the_deepseek_website():
    # URLs hard-coded in the package (outside docstrings/comments) must be the DeepSeek website only.
    urls = set()
    for path, text in SOURCES.items():
        for m in re.finditer(r"https?://[A-Za-z0-9.\-]+", text):
            urls.add(m.group(0))
    allowed_hosts = {"https://chat.deepseek.com", "http://example.com", "https://example.com"}
    assert urls <= allowed_hosts, urls - allowed_hosts


def test_persistent_browser_profiles_are_separate():
    from computer_agent.config import Config

    cfg = Config()
    assert cfg.deepseek_profile != cfg.target_profile
    assert cfg.deepseek_profile.name == "deepseek" and cfg.target_profile.name == "target"


def test_brain_is_only_wired_to_deepseek_web_browser_in_cli():
    cli = (PKG / "cli.py").read_text(encoding="utf-8")
    assert "DeepSeekBrowser(" in cli
    assert "Brain(" not in cli.replace("DeepSeekBrowser(", "")
