"""A refused listings page waits for OnBuy's next clock hour instead of giving up after ten minutes."""
from types import SimpleNamespace

import buybox_defense
import listings_cache


def test_a_rate_limit_waits_past_the_next_hour_twice_and_then_gives_up():
    half_past = 1_798_605_000 // 3600 * 3600 + 1800
    assert listings_cache.pause_for(429, 0, now=half_past) == 1860
    assert listings_cache.pause_for(429, 1, now=half_past + 1799) == 61
    assert listings_cache.pause_for(429, 2, now=half_past) is None


def test_server_trouble_waits_two_minutes_and_a_good_page_does_not_wait():
    assert listings_cache.pause_for(503, 4) == 120 and listings_cache.pause_for(503, 5) is None
    assert listings_cache.pause_for(200, 0) is None and listings_cache.pause_for(404, 0) is None


def test_the_buy_box_check_goes_on_after_the_wait(monkeypatch):
    slept, answers = [], [429, 200, 200]
    monkeypatch.setattr(buybox_defense.time, "sleep", slept.append)

    def send(*_a, **_k):
        code = answers.pop(0)
        return SimpleNamespace(status_code=code, raise_for_status=lambda: None,
                               json=lambda: {"results": [{"sku": "1", "price": "9.99", "stock": "2"}]})
    shop = SimpleNamespace(_send=send, site_id=2000, more_listings=lambda *_a: False)
    assert buybox_defense.page_listings(shop)["1"] == (9.99, 2)
    assert len(slept) == 1 and 60 < slept[0] <= 3660
