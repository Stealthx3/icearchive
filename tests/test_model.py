from __future__ import annotations

from datetime import UTC, datetime

from icearchive.store.archive import Keyring, pseudonymize, snowflake_time
from tests.synthetic import ALEX, image, message


def test_reprs_show_ids_only() -> None:
    msg = message(1, content="a private sentence", attachments=(image(7, "holiday.png"),))
    text = repr(msg)
    assert "private sentence" not in text
    assert "Alex Example" not in text
    assert "alex.example" not in text
    assert "holiday" not in text
    assert str(ALEX.id) in text


def test_snowflake_time() -> None:
    assert snowflake_time(175928847299117063) == datetime(
        2016, 4, 30, 11, 18, 25, 796000, tzinfo=UTC
    )


def test_mention_pseudonym_is_keyed_and_separate() -> None:
    a = Keyring("k", b"0" * 32, b"pepper-one-0123456789abcdef")
    b = Keyring("k", b"0" * 32, b"pepper-two-0123456789abcdef")
    assert a.mention(5) == a.mention(5)
    assert a.mention(5) != b.mention(5)
    assert a.mention(5) != a.author_hash(5).hex()[:32]


def test_mentions_pseudonymized_everywhere_in_the_payload() -> None:
    ring = Keyring("k", b"0" * 32, b"pepper-one-0123456789abcdef")
    uid = ALEX.id
    payload = {
        "content": f"hi <@{uid}>",
        "embeds": [{"description": f"by <@!{uid}>", "fields": [{"value": f"<@{uid}>", "n": 1}]}],
        "mentions": [uid],
    }
    out = pseudonymize(ring, payload)
    assert str(uid) not in repr(out)
    assert out["embeds"][0]["fields"][0] == {"value": f"<@~{ring.mention(uid)}>", "n": 1}
    assert out["mentions"] == [ring.mention(uid)]
