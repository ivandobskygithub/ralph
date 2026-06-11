"""Shared utilities: logging, HTTP, retry, rate limiting."""

import logging
import time

import requests
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
)

from .config import DATA_DIR

LOG_FILE = DATA_DIR / "extraction.log"


def setup_logging(name: str = "historical_data") -> logging.Logger:
    """Configure dual-handler logging (console + file)."""
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.DEBUG)

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(fmt)
    logger.addHandler(console)

    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    return logger


def make_session() -> requests.Session:
    """Create an HTTP session with a reasonable User-Agent."""
    session = requests.Session()
    session.headers.update({
        "User-Agent": "basketball-historical-data/1.0 (research)"
    })
    return session


def with_retry(func):
    """Decorator: retry up to 3 times with exponential backoff on HTTP errors."""
    return retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type(requests.exceptions.RequestException),
        reraise=True,
    )(func)


def rate_limit(delay: float) -> None:
    """Simple sleep-based rate limiter."""
    time.sleep(delay)
