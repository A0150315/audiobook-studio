"""Core pipeline modules for the audiobook studio.

The package is deliberately dependency-light: the cleaner needs BeautifulSoup and
ebooklib, everything else uses the Python standard library only.
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = [
    "auto_caster",
    "epub_cleaner",
    "llm_client",
    "script_director",
    "voice_bank",
]
