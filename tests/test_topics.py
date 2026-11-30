"""Темы (работа / жильё / попутчики и такси), города и маршрутизация. Тексты — обезличенные примеры."""
import pytest

from app.bot.routing import match_routes
from app.filter.engine import FilterEngine
from app.filter.normalize import skeleton
from app.filter.topics import TopicEngine


@pytest.fixture(scope="module")
def te():
    return TopicEngine.from_dir("rules", FilterEngine.from_dir("rules"))


CASES = [
    ("jobs", "Нужно 4 человека. Караваевская 23. Загрузка/выгрузка товара. Оплата 400/4/1600"),
    ("jobs", "Mana ish gerek, student gapdalyndan ishlejek bolyan"),
    ("jobs", "🚨 СРОЧНО! 3 грузчика. График 6/1, смена 11 часов, от 4000 ₽ за смену"),
    ("jobs", "Ишчилар керак, 4500 дан 5200 гача толанади, иш бор"),
    ("jobs", "Ким такси акаунт ачдыржак болса хабарлашын, условия хорошие"),
    ("housing", "Комната герек, билйан болсаныз айдайын"),
    ("housing", "Salam metro Kupchino tarapda kwartira bar 1 oglana, registrasiya bar"),
    ("housing", "Есть одно место для парня возле метро ОЗЕРКИ. Оплата за месяц 10 000, коммуналка внутри"),
    ("housing", "Salam metro nawicherkanskida 1 oglana yer bar"),
    ("rides", "Всем привет! 02.05.2026 лечу Питер - Казань - Ашхабад - Мары, заберу документы"),
    ("rides", "🚕 Такси Москва ↔ Питер, Питер ↔ Казань. Каждый день есть машина"),
    ("rides", "Salam Ufadan Pitere taksi barmyka"),
    ("rides", "𝐊𝐚𝐳𝐚𝐧➡️𝐌𝐨𝐬𝐤𝐯𝐚➡️𝐏𝐢𝐭𝐞𝐫 gatnawlar HER GUN, adam pocta alyp gidyas"),
]


@pytest.mark.parametrize("topic,text", CASES)
def test_topic(te, topic, text):
    assert te.classify(text, source_city="spb").topic == topic


@pytest.mark.parametrize("text", ["Всем привет, как дела?", "Salam hemmelere", "ok", "Спасибо большое"])
def test_chatter_is_not_routed(te, text):
    assert te.classify(text).topic is None


def test_taxi_park_ad_is_job_not_ride(te):
    r = te.classify("Ким такси акаунт ачдыржак болса хабарлашын, Яндекс такси 3%")
    assert r.topic == "jobs"


def test_city_from_text_beats_source_default(te):
    assert te.classify("Требуются грузчики, смена 3500, метро Ветеранов", source_city="moscow").city == "spb"
    assert te.classify("Требуются грузчики, смена 3500, Москва, Томилино", source_city="spb").city == "moscow"
    assert te.classify("Требуются грузчики, смена 3500, адрес в личку", source_city="spb").city == "spb"
    assert te.classify("Требуются грузчики, смена 3500, адрес в личку").city is None


def test_rides_without_spb_go_elsewhere(te):
    r = te.classify("30.05.26 Мары - Ашхабад - Казань могу забрать документы и посылку до 15 кг", source_city="spb")
    assert r.topic == "rides" and r.city == "kazan"


def test_fancy_unicode_font_and_glued_words():
    assert skeleton("𝐊𝐚𝐳𝐚𝐧➡️𝐌𝐨𝐬𝐤𝐯𝐚") == "kazan maskva"
    assert skeleton("ДашогузАшхабад") == skeleton("Дашогуз Ашхабад")


ROUTES = [
    {"id": "spb_jobs", "topic": "jobs", "city": "spb", "chat_id": -1, "thread_id": 11},
    {"id": "all_housing", "topic": "housing", "city": None, "chat_id": -2, "thread_id": None},
]


def test_match_routes():
    assert [r["id"] for r in match_routes(ROUTES, "jobs", "spb")] == ["spb_jobs"]
    assert match_routes(ROUTES, "jobs", "moscow") == []
    assert match_routes(ROUTES, "jobs", None) == []
    assert [r["id"] for r in match_routes(ROUTES, "jobs", None, "any")] == ["spb_jobs"]
    assert [r["id"] for r in match_routes(ROUTES, "housing", "kazan")] == ["all_housing"]
    assert match_routes(ROUTES, None, "spb") == []
