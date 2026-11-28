"""Advertisement detection: scoring, thresholds, false-positive prevention."""
from app.processing.ad_detector import AdDetector, Detection


def detector(**overrides):
    defaults = dict(
        keywords=[
            {"keyword": "تبلیغات", "weight": 15, "kind": "keyword"},
            {"keyword": "تبلیغ", "weight": 50, "kind": "label"},
            {"keyword": "Sponsored", "weight": 50, "kind": "label"},
            {"keyword": "خرید کنید", "weight": 20, "kind": "cta"},
            {"keyword": "Discount", "weight": 10, "kind": "keyword"},
            {"keyword": "آموزش", "weight": 0, "kind": "excluded"},
            {"keyword": "tutorial", "weight": 0, "kind": "excluded"},
        ],
        whitelist_domains=("example.com",),
        blacklist_domains=("t.co", "badshop.com"),
        whitelist_usernames=("friend_channel",),
        blacklist_usernames=("spammer_x",),
        thresholds={"review": 35, "reject": 60},
    )
    defaults.update(overrides)
    return AdDetector(**defaults)


def test_clean_educational_post_accepted():
    result = detector().analyze("آموزش برنامه‌نویسی پایتون https://example.com/docs")
    assert result.decision == "accept"
    assert result.score <= 0


def test_sponsored_label_alone_goes_to_review():
    result = detector().analyze("این یک پست تبلیغ است")
    assert result.decision == "review"  # label +50: below reject threshold (60)
    assert result.score == 50


def test_sponsored_label_rejected():
    result = detector().analyze("این یک پست تبلیغ است! خرید کنید محصول ما عالی است")
    assert result.decision == "reject"
    assert result.score >= 60


def test_keyword_alone_below_review():
    result = detector().analyze("تخفیف نداریم فعلا")  # no configured keyword
    assert result.decision == "accept"
    result = detector().analyze("این پست تبلیغات دارد")
    assert result.decision == "accept"  # 15 < 35


def test_keyword_plus_links_sends_to_review():
    text = "تبلیغات! ببینید: https://shop1.com و https://shop2.com"
    result = detector().analyze(text)
    assert result.decision in ("review", "reject")
    assert result.score >= 35


def test_affiliate_link_weights_heavily():
    result = detector().analyze("پیشنهاد ویژه https://shop.com/?ref=abc123")
    assert result.decision == "review"  # affiliate 30 alone < 35 but with discount pattern
    codes = {r["code"] for r in result.reasons}
    assert "affiliate_link" in codes


def test_blacklisted_domain():
    result = detector().analyze("خرید کنید از https://badshop.com/offer")
    codes = {r["code"] for r in result.reasons}
    assert "blacklisted_domain" in codes
    assert result.decision == "reject"


def test_whitelisted_domain_not_counted():
    result = detector().analyze("مطلب خوب https://example.com/post و https://example.com/other")
    codes = {r["code"] for r in result.reasons}
    assert "multiple_links" not in codes
    assert result.decision == "accept"


def test_whitelisted_username_not_flagged():
    result = detector().analyze("به @friend_channel سر بزنید")
    codes = {r["code"] for r in result.reasons}
    assert "promo_username" not in codes


def test_blacklisted_username_flagged():
    result = detector().analyze("فالو کنید @spammer_x")
    codes = {r["code"] for r in result.reasons}
    assert "promo_username" in codes


def test_known_identity_links_never_flagged():
    d = detector(known_identities=("mychannel",))
    result = d.analyze("به کانال ما بپیوندید: https://t.me/mychannel")
    codes = {r["code"] for r in result.reasons}
    assert "promo_username" not in codes


def test_unknown_tme_link_flagged_lightly():
    result = detector().analyze("پیشنهاد: https://t.me/random_shop")
    codes = {r["code"] for r in result.reasons}
    assert "promo_username" in codes
    assert result.decision == "accept"  # single light signal


def test_cta_plus_unknown_links_rejected():
    text = "همین حالا خرید کنید! فقط امروز https://t.me/shop1 https://t.me/shop2"
    result = detector().analyze(text)
    codes = {r["code"] for r in result.reasons}
    assert "call_to_action" in codes
    assert result.decision == "reject"


def test_informational_hint_reduces_score():
    result = detector().analyze("تخفیف در آموزش پایتون: این یک tutorial است")
    # discount pattern (+10) then tutorial hint (-10)
    assert result.decision == "accept"


def test_buttons_urls_are_analyzed():
    result = detector().analyze(
        "پیشنهاد ما",
        buttons=[[{"text": "buy", "url": "https://shop.com/?ref=aaa"}]],
    )
    codes = {r["code"] for r in result.reasons}
    assert "affiliate_link" in codes


def test_custom_thresholds_change_decision():
    d = detector(thresholds={"review": 10, "reject": 20})
    result = d.analyze("این پست تبلیغات دارد")  # 15 points
    assert result.decision == "review"
    d2 = detector(thresholds={"review": 10, "reject": 14})
    assert d2.analyze("این پست تبلیغات دارد").decision == "reject"


def test_detection_dataclass_scoring():
    detection = Detection()
    detection.add("keyword", "x", 15)
    detection.add("sponsored_label", "y", 50)
    assert detection.score == 65
    assert len(detection.reasons) == 2
