"""
Telling the website's visitors apart without keeping who they are.

`code_of` turns a visitor's address and browser into a code that is good for one day (UTC). It is only ever said as a
point's `once` (services/measures/page_metrics.py), which turns it into the point's id: neither the address nor the code is stored,
logged or sent anywhere. The day and a secret of ours are mixed in, so a visitor of today can't be told from their code to be
one of yesterday, and nobody without the secret can try addresses until one fits. Two people behind one address with the
same browser count as one.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from datetime import datetime, timezone

from fastapi import Request

from core.rate_limit import visitor_address
from core.settings import settings

# Every worker and the next deploy have to come to the same code, so it is a secret that they share. Without metrics
# nothing is sent either, and any will do.
_SECRET = (settings.metrics_token.get_secret_value().encode() if settings.metrics_token else os.urandom(32))

# Programs that say what they are. Most run no JavaScript and never get as far as sending a beacon.
_PROGRAM = re.compile(
    r"bot\b|crawl|spider|slurp|headless|lighthouse|pagespeed|ptst|preview|facebookexternalhit|monitor|pingdom|uptime"
    r"|curl|wget|python|axios|node|java/|go-http|okhttp|scrapy|phantomjs|selenium|playwright|puppeteer", re.IGNORECASE)


def is_a_program(request: Request) -> bool:
    browser = request.headers.get("user-agent", "")
    return not browser or _PROGRAM.search(browser) is not None


def code_of(request: Request) -> str:
    today = datetime.now(timezone.utc).date().isoformat()
    said = "\n".join((today, visitor_address(request), request.headers.get("user-agent", "")))
    return hmac.new(_SECRET, said.encode(), hashlib.sha256).hexdigest()
