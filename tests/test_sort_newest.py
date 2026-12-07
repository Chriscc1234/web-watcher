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


def test_a_price_box_only_gets_a_price_the_goal_states():
    """The agent typed 50 (the miles) into Facebook's maximum-price box: "cars up to $50" spent
    a whole check reading toy cars."""
    from web_watcher.agent import _invented_filter_value as bad, _goal_price_numbers as prices
    goal = ("Find vehicles priced under $10,000 within 50 miles of Burlington, WA, listed "
            "within the last 60 minutes, sorted by date listed, newest first")
    assert prices(goal) == {10000}
    assert bad("Max", "50", goal) and bad("Min", "50", goal) and bad("Maximum price", "60", goal)
    assert bad("Max", "10000", goal) == "" and bad("Max", "10,000", goal) == ""
    assert bad("Max", "$10,000", goal) == ""
    # Other ways a goal states money.
    assert prices("boats between $2,000 and $8,000") == {2000, 8000}
    assert prices("a truck under 15k near Seattle") == {15000}
    assert prices("anything up to 500 dollars") == {500}
    assert prices("sailboats within 100 miles, no older than 3 days") == set()
    # A keyword is never a filter value, and a goal with no price keeps the older rule.
    assert bad("Search Marketplace", "cars", goal) == ""
    assert bad("Max", "13000", "MacGregor sailboats near Anacortes")


def test_a_page_carrying_someone_elses_filter_is_not_refreshed_in_place():
    """...?maxPrice=50&query=cars has the right keyword and the wrong search."""
    from types import SimpleNamespace as NS
    import web_watcher.scheduler as sch
    req = NS(terms="cars", price_max=10000, price_min=None)
    home = "https://www.facebook.com/marketplace/"
    base = "https://www.facebook.com/marketplace/105999576097040/search?sortBy=creation_time_descend&query=cars&exact=false"
    showing = lambda url: sch._showing_our_results(NS(url=url), req, home)
    assert showing(base) is True
    assert showing(base + "&maxPrice=10000") is True
    assert showing(base + "&maxPrice=50") is False
    assert showing(base + "&minPrice=50") is False
    assert showing(base + "&daysSinceListed=1") is False
    # craigslist spells it with an underscore; a matching cap is still this watch's own page.
    cl = "https://skagit.craigslist.org/search/cta?max_price=10000&query=cars"
    assert sch._showing_our_results(NS(url=cl), req, "https://skagit.craigslist.org/search/cta") is True


def test_facebooks_price_boxes_are_called_range():
    """'Minimum Range' and 'Maximum Range' (the labels in the agent's own control map). The
    v0.222 guard looked for "min"/"max" as whole words and let 50 into 'Minimum Range' again."""
    from web_watcher.agent import (_invented_filter_value as bad, _goal_price_for_box as ours,
                                   _is_bare_location)
    goal = ("Find vehicles priced under $10,000 within 50 miles of Burlington, WA, listed "
            "within the last 60 minutes, sorted by date listed, newest first")
    assert bad("Minimum Range", "50", goal) and bad("Maximum Range", "50", goal)
    assert bad("Maximum Range", "10000", goal) == ""
    # The watch's own cap is a price in a price box, not a zip code in a keyword box.
    assert _is_bare_location("10000") and ours("Maximum Range", "10000", goal)
    assert not ours("Search Marketplace", "10000", goal)       # still a place there
    assert not ours("Maximum Range", "98233", goal)            # not a price the goal states
    # A distance or year box that shares a word with a price box is judged as what it is.
    assert bad("Maximum distance", "50", goal) == ""
    assert bad("Year from", "2005", "trucks from 2005 or newer") == ""
