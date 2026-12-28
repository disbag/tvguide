"""Bounded reads and concise diagnostics for scheduled builds."""
from http.client import HTTPException
from urllib.error import HTTPError
import os
import time
import xml.etree.ElementTree as ET
import zlib

import build

DATA_ERRORS = (OSError, ValueError, EOFError, HTTPException, ET.ParseError, zlib.error, LookupError)


class Unavailable(Exception):
    """External input could not be obtained or validated."""


def event(message, warning=True):
    print(('::warning::' if warning else '') + message, flush=True)
    if path := os.getenv('GITHUB_STEP_SUMMARY'):
        with open(path, 'a', encoding='utf8') as summary:
            print('- ' + message, file=summary)


def fetch(label, url, limit, validate=lambda data: data):
    for attempt in (1, 2):
        try:
            return validate(build.read_source(url, None, limit))
        except DATA_ERRORS as error:
            status = error.code if isinstance(error, HTTPError) else None
            reason = f'HTTP {status}' if status else type(error).__name__
            if attempt == 2 or (status and status < 500 and status not in (408, 429)):
                raise Unavailable(f'{label} — {reason}, попыток {attempt}') from error
            time.sleep(2)
