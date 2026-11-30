"""Классификатор тем (работа / жильё / попутчики и такси) и определение города. Без ИИ и сети.

Использует те же словари и «скелет» текста, что и фильтр попутчиков. Правила — rules/topics.json,
слова — rules/lexicons*.json, метро и районы — rules/places.json (всё правится без изменения кода).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .cities import CityIndex
from .engine import FilterEngine
from .lexicon import Lexicons, compile_phrase, compile_regex
from .loader import RuleSet, load_ruleset, mtimes
from .normalize import extract_phones, skeleton, strip_speaker


@dataclass
class TopicResult:
    topic: str | None = None           # jobs | housing | rides | None
    score: int = 0
    scores: dict = field(default_factory=dict)
    city: str | None = None            # spb | moscow | kazan | ... | None
    city_source: str = "none"          # text | source | none
    reasons: list = field(default_factory=list)
    note: str = ""                     # low | ambiguous | short | ""

    def to_dict(self) -> dict:
        return {"topic": self.topic, "score": self.score, "scores": self.scores, "city": self.city,
                "city_source": self.city_source, "note": self.note, "reasons": self.reasons}


class _Rule:
    def __init__(self, spec: dict, lex: Lexicons):
        self.id, self.topic, self.group = spec["id"], spec["topic"], spec["group"]
        self.score = spec.get("score", 0)
        self.requires = spec.get("requires_groups", [])
        self.any_required = spec.get("any_required", False)
        self.desc = spec.get("desc", {}).get("ru", spec["id"])
        comp = compile_regex if spec.get("type", "phrase") == "regex" else compile_phrase
        self.rx = [comp(p, lex) for p in spec.get("patterns", [])]

    def ready(self, groups: set[str]) -> bool:
        if not self.requires:
            return True
        return any(g in groups for g in self.requires) if self.any_required else all(g in groups for g in self.requires)

    def search(self, sk: str) -> str | None:
        for rx in self.rx:
            m = rx.search(sk)
            if m:
                return m.group(0)
        return None


class TopicEngine:
    def __init__(self, rs: RuleSet, tm_engine: FilterEngine | None = None, base_dir: str | Path | None = None):
        self.base_dir = base_dir
        self.cfg = rs.topics or {"settings": {}, "topics": {}, "group_caps": {}}
        self.settings = self.cfg.get("settings", {})
        self.topics = self.cfg.get("topics", {})
        self.caps = self.cfg.get("group_caps", {})
        self.lex = Lexicons(rs.lexicons)
        self.rules = [_Rule(r, self.lex) for r in rs.topic_rules]
        self.cities = CityIndex(rs.cities)
        self.places = CityIndex(rs.places) if rs.places else None
        self._place_city = {p["id"]: p.get("city") for p in rs.places}
        self.tm = tm_engine
        self._mt = dict(rs.mtimes)

    @classmethod
    def from_dir(cls, path: str | Path, tm_engine: FilterEngine | None = None) -> "TopicEngine":
        return cls(load_ruleset(path), tm_engine, path)

    def changed(self) -> bool:
        return bool(self.base_dir) and mtimes(self.base_dir) != self._mt

    # ------------------------------------------------------------------
    def detect_city(self, tokens: list[str], default: str | None = None) -> tuple[str | None, str]:
        """СПб побеждает, если упомянут (город, метро или район); иначе другой город России из текста;
        иначе город чата-источника (default)."""
        spb = False
        others: list[str] = []
        for h in self.cities.find(tokens):
            if h.id == "spb":
                spb = True
            elif h.country == "RU" and h.id != "russia" and h.id not in others:
                others.append(h.id)
        place_cities: list[str] = []
        if self.places is not None:
            for h in self.places.find(tokens):
                c = self._place_city.get(h.id)
                if c:
                    place_cities.append(c)
        if spb or "spb" in place_cities:
            return "spb", "text"
        if others:
            return others[0], "text"
        if place_cities:
            return place_cities[0], "text"
        if default:
            return default, "source"
        return None, "none"

    def _place_hits(self, tokens: list[str]) -> int:
        return len(self.places.find(tokens)) if self.places is not None else 0

    def classify(self, text: str, *, source_city: str | None = None, now: datetime | None = None) -> TopicResult:
        res = TopicResult()
        raw = strip_speaker(text or "")
        if len(raw.strip()) < self.settings.get("min_chars", 8):
            res.note = "short"
            return res
        no_phone, _phones = extract_phones(raw)
        sk = skeleton(no_phone)
        tokens = sk.split()
        res.city, res.city_source = self.detect_city(tokens, source_city)

        fired: list[tuple[_Rule, str]] = []
        groups: set[str] = set()
        pending = []
        for r in self.rules:
            if r.requires:
                pending.append(r)
                continue
            m = r.search(sk)
            if m is not None:
                fired.append((r, m))
                groups.add(r.group)
        place_hits = self._place_hits(tokens)
        if place_hits and ({"h_core", "h_place"} & groups):
            groups.add("h_metro")
        for r in pending:
            if r.ready(groups):
                m = r.search(sk)
                if m is not None:
                    fired.append((r, m))
                    groups.add(r.group)

        scores = {t: 0 for t in self.topics}
        gsum: dict[tuple[str, str], int] = {}
        for r, _m in fired:
            gsum[(r.topic, r.group)] = gsum.get((r.topic, r.group), 0) + r.score
        reasons: list[dict] = []
        for r, m in fired:
            reasons.append({"code": r.id, "points": r.score, "match": m, "desc": r.desc})
        for (topic, group), total in gsum.items():
            cap = self.caps.get(group, 100)
            scores[topic] = scores.get(topic, 0) + (max(total, -cap) if total < 0 else min(total, cap))
        if "h_metro" in groups:
            add = min(10 * place_hits, self.caps.get("h_metro", 15))
            scores["housing"] = scores.get("housing", 0) + add
            reasons.append({"code": "housing.metro", "points": add, "match": "", "desc": "метро/район рядом"})

        # поездки в/из Туркменистана — существующий фильтр попутчиков
        if self.tm is not None:
            tm = self.tm.analyze(text, now=now)
            if not tm.excluded and tm.gate and tm.score >= self.settings.get("rides_tm_min", 40):
                scores["rides"] = scores.get("rides", 0) + tm.score
                reasons.append({"code": "rides.tm", "points": tm.score, "match": tm.category,
                                "desc": "поездка в/из Туркменистана (фильтр попутчиков)"})
        if {"r_taxi", "r_pax", "r_car", "r_trip"} & groups:
            ru = {h.id for h in self.cities.find(tokens) if h.country == "RU" and h.id != "russia"}
            if ru:
                add = min(10 * len(ru), self.caps.get("r_geo", 20))
                scores["rides"] = scores.get("rides", 0) + add
                reasons.append({"code": "rides.cities", "points": add, "match": ",".join(sorted(ru)), "desc": "города России в маршруте"})

        scores = {t: max(0, min(100, v)) for t, v in scores.items()}
        res.scores, res.reasons = scores, reasons
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        best_t, best = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else 0
        if best < self.topics.get(best_t, {}).get("min_score", 40):
            res.note = "low"
            return res
        if best - second < self.settings.get("lead", 10):
            res.note = "ambiguous"
            return res
        res.topic, res.score = best_t, best
        return res
