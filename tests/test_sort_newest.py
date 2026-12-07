"""A user asked for "sort by date listed: newest first" and listings under an hour old. The sort
was chosen only when the browsing agent thought to (about one check in two on 2026-12-07); the
other checks read Facebook's default order, where the ads were weeks old."""

from __future__ import annotations

import web_watcher.navigate as N

MARK = "sortBy=creation_time_descend"
OPTION = "Date listed: Newest first"


class _Loc:
    def __init__(self, page, name, shown):
        self.page, self.name, self._shown = page, name, shown

    @property
    def first(self):
        return self

    def count(self):
        return 1 if self._shown() else 0

    def is_visible(self):
        return self._shown()


class _Page:
    """Results page with a 'Sort by' button that opens a menu holding the option."""

    def __init__(self, url, has_control=True, option_works=True):
        self.url, self.menu_open = url, False
        self.has_control, self.option_works, self.clicks = has_control, option_works, []

    def get_by_text(self, text, exact=False):
        return _Loc(self, text, lambda: self.menu_open and text == OPTION)

    def locator(self, sel):
        # Only the aria-label form exists on this page; the other spellings find nothing.
        return _Loc(self, "Sort by", lambda: self.has_control and "aria-label" in sel)


def _wire(monkeypatch):
    def click(page, loc, timeout=5000):
        page.clicks.append(loc.name)
        if loc.name == "Sort by":
            page.menu_open = True
        elif loc.name == OPTION and page.option_works:
            page.menu_open = False
            page.url += ("&" if "?" in page.url else "?") + MARK
        return True
    monkeypatch.setattr(N, "_human_click", click)
    monkeypatch.setattr(N.time, "sleep", lambda s: None)


FB = "https://www.facebook.com/marketplace/105999576097040/search/?query=cars"


def test_opens_sort_by_and_picks_newest_first(monkeypatch):
    _wire(monkeypatch)
    page = _Page(FB)
    assert N.sort_newest_first(page) is True
    assert page.clicks == ["Sort by", OPTION] and MARK in page.url


def test_already_newest_first_touches_nothing(monkeypatch):
    _wire(monkeypatch)
    page = _Page(FB + "&" + MARK)
    assert N.sort_newest_first(page) is True and page.clicks == []


def test_a_page_without_the_control_is_left_alone(monkeypatch):
    _wire(monkeypatch)
    page = _Page(FB, has_control=False)
    assert N.sort_newest_first(page) is False and page.clicks == []
    # ...and a site with no mapped sort is never clicked on at all.
    cl = _Page("https://skagit.craigslist.org/search/cta?query=tacoma")
    assert N.sort_newest_first(cl) is False and cl.clicks == []


def test_a_click_that_changes_nothing_is_reported_as_a_miss(monkeypatch):
    _wire(monkeypatch)
    clock = iter(range(0, 1000, 3))
    monkeypatch.setattr(N.time, "time", lambda: next(clock))     # the 8-second wait, instantly
    page = _Page(FB, option_works=False)
    assert N.sort_newest_first(page) is False
    assert page.clicks == ["Sort by", OPTION]


def test_only_a_watch_that_asked_for_newest_gets_it():
    req = N.build_search_request(
        "https://www.facebook.com/marketplace/search?query=cars&sort=date_listed",
        "Find vehicles under $10,000 within 50 miles of Burlington, WA, sorted by date listed, newest first")
    assert N.wants_newest_first(req)
    plain = N.build_search_request("https://www.facebook.com/marketplace/search?query=cars",
                                   "Find vehicles under $10,000 near Burlington, WA")
    assert not N.wants_newest_first(plain)
