from manga_manager.tools.missing_chapters import find_missing, to_ranges


def ch(lo, hi=None, special=False):
    return {"minNumber": lo, "maxNumber": lo if hi is None else hi, "isSpecial": special}


def test_gap_inside_run():
    assert find_missing([ch(1), ch(2), ch(5)]) == [3, 4]


def test_no_gaps_before_first_chapter():
    assert find_missing([ch(125), ch(127)]) == [126]
    assert find_missing([ch(0), ch(2)]) == [1]


def test_decimals_ignored_both_ways():
    assert find_missing([ch(1), ch(1.5), ch(2)]) == []
    assert find_missing([ch(1), ch(2.5), ch(4)]) == [2, 3]


def test_ranged_file_covers_its_range():
    assert find_missing([ch(1), ch(2, 4), ch(5)]) == []


def test_volume_only_and_specials_skipped():
    assert find_missing([ch(-100000), ch(3, special=True)]) == []
    assert find_missing([]) == []


def test_to_ranges():
    assert to_ranges([3, 7, 8, 9]) == [[3, 3], [7, 9]]
    assert to_ranges([]) == []
