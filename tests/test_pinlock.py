import threading

import pytest

from photokeep import pinlock


def test_only_a_salted_hash_is_kept():
    a, b = pinlock.new_pin("2468"), pinlock.new_pin("2468")
    assert a["salt"] != b["salt"] and a["hash"] != b["hash"] and "2468" not in str(a)
    assert pinlock.matches("2468", a) and not pinlock.matches("2469", a)


def test_short_pin_is_refused():
    with pytest.raises(ValueError):
        pinlock.new_pin("123")


@pytest.mark.parametrize("change", [{"kdf": "scrypt:1048576:8:1"}, {"salt": "not hex"}, {"hash": 7}, {"salt": ""}])
def test_a_pin_record_from_another_drive_must_be_the_known_kind(change):
    # a costlier kdf would let a planted log make every unlock attempt eat memory and time
    assert not pinlock.matches("2468", pinlock.new_pin("2468") | change)


def test_sessions_expire_when_idle_and_close(monkeypatch):
    sessions, now = pinlock.Sessions(), [100.0]
    monkeypatch.setattr(pinlock.time, "monotonic", lambda: now[0])
    token = sessions.open()
    now[0] += pinlock.IDLE - 1
    assert sessions.unlocked(token)  # each use restarts the idle clock
    now[0] += pinlock.IDLE - 1
    assert sessions.unlocked(token)
    now[0] += pinlock.IDLE + 1
    assert not sessions.unlocked(token)
    other = sessions.open()
    sessions.close(other)
    assert not sessions.unlocked(other) and not sessions.unlocked(None)


def test_parallel_wrong_pins_get_no_more_than_the_allowed_tries():
    sessions, record = pinlock.Sessions(), pinlock.new_pin("2468")
    checked, barrier = [], threading.Barrier(12)

    def guess():
        barrier.wait()
        try:
            checked.append(sessions.check("0000", record))
        except pinlock.Paused:
            pass
    threads = [threading.Thread(target=guess) for _ in range(12)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(checked) <= pinlock.TRIES
    with pytest.raises(pinlock.Paused):
        sessions.check("2468", record)
