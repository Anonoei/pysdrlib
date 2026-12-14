"""RxMeta.join: the pieces of a block read one after another, as one"""
import pytest

from pysdrlib import err
from pysdrlib.base.stream import Event, RxMeta


def piece(index, count=100, **k):
    return RxMeta(index=index, count=count, freq=100e6, rate=1e6, time=1.0, **k)


def test_counts_add_up_and_the_rest_is_the_firsts():
    joined = RxMeta.join([piece(0, hw_time=5.0), piece(100), piece(200)])
    assert (joined.index, joined.count, joined.hw_time, joined.gaps, joined.events) == (0, 300, 5.0, (), ())
    assert joined.next_index == 300


def test_gaps_and_events_keep_their_place():
    a = piece(0, gaps=((10, 3),), events=(Event(5, "gain", 20.0),))
    b = piece(103, gaps=((40, 2),), events=(Event(0, "freq", 101e6),))
    joined = RxMeta.join([a, b])
    assert joined.gaps == ((10, 3), (140, 2)) and [e.offset for e in joined.events] == [5, 100]
    assert joined.next_index == b.next_index


def test_samples_missing_between_pieces_are_a_gap_where_the_second_starts():
    joined = RxMeta.join([piece(0), piece(150)])   # 50 never came
    assert joined.gaps == ((100, 50),) and joined.next_index == 250
    again = RxMeta.join([piece(0), piece(150, gaps=((0, 50),))])   # (the radio said so itself: in its index already)
    assert again.gaps == ((100, 50),) and again.next_index == 250


def test_overload_and_lock():
    joined = RxMeta.join([piece(0, overload=0.0, ref_locked=True), piece(100, overload=0.2, ref_locked=False), piece(200)])
    assert joined.overload == 0.2 and joined.ref_locked is False
    assert RxMeta.join([piece(0)]).overload is None and RxMeta.join([piece(0)]).ref_locked is None


def test_nothing_or_two_channels_are_refused():
    with pytest.raises(err.InvalidValue):
        RxMeta.join([])
    with pytest.raises(err.InvalidValue):
        RxMeta.join([piece(0), piece(100, channel=1)])


def test_the_clip_share_of_joined_blocks_is_weighted_by_their_samples():
    from pysdrlib.base.stream import RxMeta
    a = RxMeta(index=0, count=100, freq=1e6, rate=1e6, clip=0.5)
    b = RxMeta(index=100, count=300, freq=1e6, rate=1e6, clip=0.0)
    c = RxMeta(index=400, count=100, freq=1e6, rate=1e6)
    assert RxMeta.join([a, b, c]).clip == 0.125 and RxMeta.join([c]).clip is None
