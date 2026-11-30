"""Разбор команды /members и CSV-реестр."""
import csv
import io
from datetime import datetime, timezone

import pytest

from app.bot.members_cmd import parse_args, parse_chat_ref
from app.common.members_export import build_csv, dup_groups, hash_id


@pytest.mark.parametrize("tok,ref", [("@my_chat", "@my_chat"), ("https://t.me/my_chat", "@my_chat"), ("t.me/my_chat/", "@my_chat"),
                                     ("-1001234567890", "-1001234567890"), ("https://t.me/c/1234567890/55", "-1001234567890")])
def test_chat_ref(tok, ref):
    assert parse_chat_ref(tok) == ref


def test_parse_modes():
    assert parse_args(None) == {"cmd": "help"}
    assert parse_args("status") == {"cmd": "status", "id": None}
    assert parse_args("get 12") == {"cmd": "get", "id": 12}
    assert parse_args("@my_chat") == {"cmd": "new", "ref": "@my_chat", "mode": "members", "days": None, "hash_ids": False}
    assert parse_args("@my_chat messages 90 hash") == {"cmd": "new", "ref": "@my_chat", "mode": "messages", "days": 90, "hash_ids": True}
    assert parse_args("@my_chat all")["days"] == 30


@pytest.mark.parametrize("bad", ["@my_chat 30", "@my_chat messages 0", "@my_chat messages 999", "@my_chat foo", "!!", "get x"])
def test_parse_errors(bad):
    assert isinstance(parse_args(bad), str)


ROWS = [
    {"user_id": 1, "first_name": "Иван", "last_name": "Петров", "username": "ivan", "in_members": True, "role": "участник", "is_bot": False, "is_deleted": False},
    {"user_id": 2, "first_name": "Ivan", "last_name": "Petrov", "in_authors": True, "msg_count": 4, "last_msg_at": datetime(2026, 11, 1, 9, 30, tzinfo=timezone.utc)},
    {"user_id": 3, "first_name": "=HYPERLINK(1)", "in_members": True, "is_bot": True},
    {"user_id": 4, "first_name": None, "is_deleted": True, "in_members": True},
]


def test_duplicates_across_scripts_and_skip_deleted():
    assert dup_groups(ROWS) == {1: 1, 2: 1}


def test_csv_content_and_safety():
    raw = build_csv(ROWS, salt="s")
    assert raw.startswith("\ufeff".encode())
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig")), delimiter=";"))
    assert rows[0][0] == "user_id" and len(rows) == 5
    body = {r[0]: r for r in rows[1:]}
    assert body["2"][8] == "автор (в списке не найден)" and body["2"][9] == "4" and body["2"][11] == "1"
    assert body["3"][2].startswith("'=") and body["3"][5] == "да"


def test_hash_mode_hides_ids():
    rows = list(csv.reader(io.StringIO(build_csv(ROWS, salt="s", hash_ids=True).decode("utf-8-sig")), delimiter=";"))
    ids = {r[0] for r in rows[1:]}
    assert "1" not in ids and hash_id("s", 1) in ids and len(hash_id("s", 1)) == 32
