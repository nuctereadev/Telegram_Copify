"""Advertisement detection engine.

A deterministic, configurable scoring engine. Every signal contributes a
weighted score; the total is compared against configurable thresholds to
produce one of three decisions: accept / review / reject.

False-positive prevention is built in through domain and username
whitelists, excluded keywords, and informational-content hints.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable
from urllib.parse import urlparse

from app.processing.text_processor import extract_links, extract_usernames

_AFFILIATE_RE = re.compile(
    r"(ref=|/ref/|\bref\b=|aff=|affiliate|partner=|utm_source=.+utm_medium=(affiliate|cpa|cpc)|/r/\d|\?r=\w|promocode=)",
    re.IGNORECASE,
)
_DISCOUNT_RE = re.compile(
    r"\d+\s*(%|٪|percent|off\b)|(پیشنهاد ویژه|تخفیف ویژه|پیشنهاد شگفت‌انگیز|پیشنهاد شگفت انگیز|جشنواره فروش|special offer)",
    re.IGNORECASE,
)
_CTA_RE = re.compile(
    r"(خرید کنید|سفارش دهید|همین حالا سفارش|ثبت سفارش|همین حالا بخرید|عجله کنید|فرصت محدود|فقط امروز|"
    r"buy now|order now|shop now|limited time|act now|don't miss out|grab yours|sign up now|join now|"
    r"کلیک کنید|لینک خرید|ورود به سایت|مشاهده محصول)",
    re.IGNORECASE,
)
_HASHTAG_RE = re.compile(r"#([A-Za-z0-9_\u0600-\u06FF]+)")


@dataclass
class Detection:
    score: int = 0
    decision: str = "accept"
    reasons: list[dict] = field(default_factory=list)
    evidence: dict = field(default_factory=dict)

    def add(self, code: str, label: str, weight: int, detail: str = "") -> None:
        self.score += weight
        self.reasons.append({"code": code, "label": label, "weight": weight, "detail": detail})


def _domain_of(url: str) -> str:
    parsed = urlparse(url if "://" in url else "https://" + url)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


class AdDetector:
    def __init__(
        self,
        keywords: Iterable[dict] | None = None,
        whitelist_domains: Iterable[str] = (),
        blacklist_domains: Iterable[str] = (),
        whitelist_usernames: Iterable[str] = (),
        blacklist_usernames: Iterable[str] = (),
        score_weights: dict | None = None,
        thresholds: dict | None = None,
        known_identities: Iterable[str] = (),
    ) -> None:
        self.keywords = list(keywords or [])  # dicts: keyword, weight, kind
        self.whitelist_domains = {d.lower().strip() for d in whitelist_domains if d.strip()}
        self.blacklist_domains = {d.lower().strip() for d in blacklist_domains if d.strip()}
        self.whitelist_usernames = {u.lower().strip().lstrip("@") for u in whitelist_usernames if u.strip()}
        self.blacklist_usernames = {u.lower().strip().lstrip("@") for u in blacklist_usernames if u.strip()}
        self.weights = score_weights or {}
        self.thresholds = thresholds or {"review": 35, "reject": 60}
        # Usernames of this installation's own channels; references to them
        # are never treated as promotional.
        self.known_identities = {i.lower().strip().lstrip("@") for i in known_identities if i and i.strip()}

    def _weight(self, code: str, default: int) -> int:
        return int(self.weights.get(code, default))

    def _keyword_signals(self, text: str) -> None:
        lowered = text.lower()
        hint_added = False
        cta_added = False
        for kw in self.keywords:
            word = str(kw["keyword"]).strip()
            if not word:
                continue
            kind = kw.get("kind", "keyword")
            weight = int(kw.get("weight", self._weight("keyword", 15)))
            if kind == "excluded":
                # Informational content hints: negative weight, capped at once.
                if not hint_added and re.search(r"(?<![\w])" + re.escape(word.lower()) + r"(?![\w])", lowered):
                    self.result.add("informational_hint", f"informational hint: {word}", self._weight("informational_hint", -10))
                    hint_added = True
            elif kind == "label":
                if re.search(r"(?<![\w])" + re.escape(word.lower()) + r"(?![\w])", lowered):
                    self.result.add("sponsored_label", f"sponsored label: {word}", self._weight("sponsored_label", 50))
            elif kind == "cta":
                if not cta_added and re.search(r"(?<![\w])" + re.escape(word.lower()) + r"(?![\w])", lowered):
                    self.result.add("call_to_action", f"call to action: {word}", self._weight("call_to_action", 20))
                    cta_added = True
            else:
                if re.search(r"(?<![\w])" + re.escape(word.lower()) + r"(?![\w])", lowered):
                    self.result.add("keyword", f"promotional keyword: {word}", weight)

    def _cta_regex(self, text: str) -> None:
        if _CTA_RE.search(text):
            self.result.add("call_to_action", "sales call-to-action phrase", self._weight("call_to_action", 20))

    def _discount_signal(self, text: str) -> None:
        if _DISCOUNT_RE.search(text):
            self.result.add("discount_pattern", "discount/percentage pattern", self._weight("discount_pattern", 10))

    def _link_signals(self, links: list[str]) -> None:
        external: list[str] = []
        for link in links:
            domain = _domain_of(link)
            if not domain:
                continue
            if domain in self.whitelist_domains:
                continue
            external.append(link)
            if domain in self.blacklist_domains:
                self.result.add(
                    "blacklisted_domain",
                    f"blacklisted domain: {domain}",
                    self._weight("blacklisted_domain", 30),
                )
                continue
            if _AFFILIATE_RE.search(link):
                self.result.add(
                    "affiliate_link", f"affiliate/referral link: {domain}", self._weight("affiliate_link", 30)
                )
        if len(external) >= 2:
            self.result.add(
                "multiple_links",
                f"{len(external)} external links",
                self._weight("multiple_links", 20),
            )
        self.result.evidence["external_links"] = external

    def _username_signals(self, usernames: list[str], links: list[str]) -> None:
        promo_hits = 0
        for name in usernames:
            normalized = name.lower().lstrip("@")
            if not normalized or normalized in self.known_identities or normalized in self.whitelist_usernames:
                continue
            if normalized in self.blacklist_usernames:
                self.result.add(
                    "promo_username", f"blacklisted username: @{normalized}", self._weight("promo_username", 15)
                )
                continue
            promo_hits += 1
        # t.me links to channels that are not part of this installation.
        for link in links:
            domain = _domain_of(link)
            if domain != "t.me" and not domain.endswith(".t.me"):
                continue
            path = urlparse(link).path.strip("/").split("/")[0].lower()
            if not path or path in ("joinchat", "addstickers", "share", "proxy"):
                continue
            if path in self.known_identities or path in self.whitelist_usernames:
                continue
            if path in self.blacklist_usernames:
                self.result.add(
                    "promo_username", f"blacklisted channel link: {path}", self._weight("promo_username", 15)
                )
                continue
            promo_hits += 1
        if promo_hits:
            self.result.add(
                "promo_username",
                f"{promo_hits} unlisted channel mention(s)",
                self._weight("promo_username", 15) if promo_hits <= 2 else self._weight("promo_username", 15) * 2,
                detail="capped",
            )

    def _telegram_patterns(self, text: str) -> None:
        for tag in _HASHTAG_RE.findall(text):
            lowered = tag.lower()
            if lowered in ("ads", "ad", "sponsored", "sponsor", "تبلیغ", "تبلیغات"):
                self.result.add("sponsored_label", f"sponsored hashtag: #{tag}", self._weight("sponsored_label", 50))

    def analyze(
        self,
        text: str,
        entities: list[dict] | None = None,
        buttons: list[dict] | None = None,
        media_count: int = 0,
    ) -> Detection:
        self.result = Detection(evidence={"media_count": media_count})
        text = text or ""
        links = extract_links(text, entities)
        usernames = extract_usernames(text, entities)
        for row in buttons or []:
            if isinstance(row, dict):
                row = [row]
            for button in row:
                if not isinstance(button, dict):
                    continue
                url = button.get("url")
                if url:
                    links.append(url)
        self.result.evidence["links"] = links
        self.result.evidence["usernames"] = usernames

        self._telegram_patterns(text)
        self._keyword_signals(text)
        self._cta_regex(text)
        self._discount_signal(text)
        self._link_signals(links)
        self._username_signals(usernames, links)

        review_threshold = int(self.thresholds.get("review", 35))
        reject_threshold = int(self.thresholds.get("reject", 60))
        if self.result.score >= reject_threshold:
            self.result.decision = "reject"
        elif self.result.score >= review_threshold:
            self.result.decision = "review"
        else:
            self.result.decision = "accept"
        self.result.reasons.sort(key=lambda r: -r["weight"])
        return self.result


def build_detector(
    keywords: Iterable[dict],
    whitelist_domains: Iterable[str],
    blacklist_domains: Iterable[str],
    whitelist_usernames: Iterable[str],
    blacklist_usernames: Iterable[str],
    score_weights: dict,
    thresholds: dict,
    known_identities: Iterable[str],
) -> AdDetector:
    return AdDetector(
        keywords=keywords,
        whitelist_domains=whitelist_domains,
        blacklist_domains=blacklist_domains,
        whitelist_usernames=whitelist_usernames,
        blacklist_usernames=blacklist_usernames,
        score_weights=score_weights,
        thresholds=thresholds,
        known_identities=known_identities,
    )
