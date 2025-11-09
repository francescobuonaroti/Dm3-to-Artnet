import pytest

from main import combine_10bit, ch_on_from_cc, scale_10bit_to_dmx


def test_combine_10bit_basic():
    assert combine_10bit(0, 0) == 0
    assert combine_10bit(0, 16) == 1
    assert combine_10bit(1, 0) == 8
    assert combine_10bit(127, 127) == 127 * 8 + (127 // 16)


def test_ch_on_threshold():
    assert not ch_on_from_cc(0)
    assert not ch_on_from_cc(63)
    assert ch_on_from_cc(64)
    assert ch_on_from_cc(127)


def test_scale_to_dmx():
    assert scale_10bit_to_dmx(0) == 0
    assert scale_10bit_to_dmx(1023) == 255
    assert scale_10bit_to_dmx(512) in (127, 128)
