"""Visit a running demo like a guest, and fail if something doesn't work. Only needs Python.

python demo/visit.py http://localhost:8000
"""

import re
import sys
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from urllib.parse import urlencode


class Visitor:
    def __init__(self, address: str) -> None:
        self._address = address
        cookies = urllib.request.HTTPCookieProcessor(CookieJar())
        self._browser = urllib.request.build_opener(cookies)
        self._browser.addheaders = [("Accept", "text/html"), ("Origin", address)]

    def get(self, path: str, form: dict[str, str] | None = None) -> str:
        data = None if form is None else urlencode(form).encode()
        with self._browser.open(self._address + path, data, timeout=60) as answer:
            return str(answer.read().decode())


def found(pattern: str, page: str) -> str:
    match = re.search(pattern, page, re.DOTALL)
    if match is None:
        raise SystemExit(f"not on the page: {pattern}\n{page[:2000]}")
    return match.group(1)


def main(address: str) -> None:
    started = time.monotonic()
    while True:  # the first start takes a while
        try:
            Visitor(address).get("/health")
            break
        except (urllib.error.URLError, ConnectionError) as exc:
            if time.monotonic() - started > 300:
                raise SystemExit(f"no answer: {exc}") from None
            time.sleep(1)
    print(f"awake after {time.monotonic() - started:.0f} s")

    ann, ben = Visitor(address), Visitor(address)
    found("(Start the demo)", ann.get("/deals"))  # nobody gets in without the door
    before = time.monotonic()
    deals = ann.get("/demo", {})
    print(f"a guest is in after {time.monotonic() - before:.1f} s")
    ben.get("/demo", {})

    deal = found(r'href="(/deals/[0-9a-f-]{36})">Brightlane', deals)
    page = ann.get(deal)
    waiting = int(found(r"<h2>(\d+) changes wait for you</h2>", page))
    change = found(r'action="/changes/([0-9a-f-]{36})/decision"', page)
    ann.get(f"/changes/{change}/decision", {"decision": "approve"})
    for _ in range(60):  # it is delivered after the answer, as in a real installation
        note = found(rf'<article class="note" id="change-{change}">(.*?)</article>', ann.get(deal))
        if "in HubSpot" in note:
            break
        time.sleep(0.5)
    found("Approved by Jonas Weber,(\\s+in HubSpot)", note)
    found(rf"<h2>({waiting - 1}) changes wait for you</h2>", ann.get(deal))
    found(rf"<h2>({waiting}) changes wait for you</h2>", ben.get(deal))  # his copy is untouched

    found("(Nothing is stuck)", ann.get("/status"))
    found("(Total over 2 years)", ann.get(found(r'href="(/deals/[0-9a-f-]{36})">Brandt', deals)))
    print(f"all well: {waiting} changes waited, one is decided, and the next guest sees {waiting}")


if __name__ == "__main__":
    main(sys.argv[1].rstrip("/"))
