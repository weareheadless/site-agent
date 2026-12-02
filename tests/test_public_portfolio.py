"""The public portfolio is percentages, declared packages and visible sites."""

from site_agent.application.portfolio import build_portfolio


def _config(sites):
    return {"portfolio": {"enabled": True, "source_url": "http://source", "sites": sites}}


def _source(*sites):
    return {"schemaVersion": "1.0", "generatedAt": "2026-12-02T20:00:00+00:00", "sites": list(sites)}


def test_a_site_that_is_not_visible_is_absent_from_cards_and_totals():
    config = _config([
        {"key": "public", "name": "Public", "domain": "public.test", "package": "growth", "visible": True},
        {"key": "private", "name": "Private", "domain": "private.test", "package": "growth", "visible": False},
    ])
    payload = build_portfolio(
        config,
        {},
        fetch=lambda *_: _source(
            {"domain": "public.test", "state": "live", "health": {"score": 80}, "speed": {"score": 90},
             "opportunities": {"accepted": 4, "delivered": 3}},
            {"domain": "private.test", "state": "live", "health": {"score": 20}, "speed": {"score": 20}},
        ),
    )

    assert [site["key"] for site in payload["sites"]] == ["public"]
    assert payload["totals"] == {"sites": 1, "health": 80, "speed": 90, "fixes": 75}


def test_package_decides_which_widgets_a_card_may_show():
    config = _config([
        {"key": "site", "name": "Site", "domain": "site.test", "package": "new_site", "visible": True},
        {"key": "growth", "name": "Growth", "domain": "growth.test", "package": "growth_content", "visible": True},
    ])
    payload = build_portfolio(
        config,
        {},
        fetch=lambda *_: _source(
            {"domain": "site.test", "state": "live", "health": {"score": 88}, "speed": {"score": 91},
             "growth": {"changePct": 4, "index": []}, "opportunities": {"accepted": 1, "delivered": 1}},
            {"domain": "growth.test", "state": "live", "health": {"score": 70}, "speed": {"score": 60},
             "growth": {"changePct": 40, "index": []}, "opportunities": {"accepted": 10, "delivered": 9}},
        ),
    )

    site, growth = payload["sites"]
    assert site["features"] == ["health", "speed"]
    assert site["growth"] is None and site["fixes"] is None
    assert growth["features"] == ["health", "speed", "growth", "fixes"]
    assert growth["growth"]["changePct"] == 40
    assert growth["fixes"]["deliveredPct"] == 90


def test_a_new_site_keeps_its_launch_date_and_no_invented_series():
    config = _config([
        {"key": "new", "name": "New", "domain": "new.test", "package": "growth",
         "launched_at": "2026-12-01", "visible": True},
    ])
    payload = build_portfolio(
        config,
        {},
        fetch=lambda *_: _source({"domain": "new.test", "state": "new", "health": None, "speed": None}),
    )

    site = payload["sites"][0]
    assert site["state"] == "new"
    assert site["launchedAt"] == "2026-12-01"
    assert site["health"] is None and site["speed"] is None
    assert site["growth"] is None and site["fixes"] is None


def test_the_source_receives_only_declared_domains():
    seen = {}

    def fetch(_section, _env, domains):
        seen["domains"] = domains
        return _source()

    config = _config([
        {"key": "a", "name": "A", "domain": "https://www.a.test/path", "package": "website", "visible": True},
        {"key": "b", "name": "B", "domain": "b.test", "package": "website", "visible": False},
    ])
    build_portfolio(config, {}, fetch=fetch)

    assert seen["domains"] == ["a.test"]
