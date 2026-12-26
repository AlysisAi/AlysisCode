"""How long the search for card numbers takes on a long list of numbers."""

import time

from alysis_code.bots.owl_data import payment_numbers


def test_a_long_list_of_account_and_card_numbers_is_read_in_seconds():
    count = 20_000
    text = "GB82WEST12345698765432\n4111111111111111\n" * count
    started = time.perf_counter()
    found = list(payment_numbers(text, include_repeated=False))
    assert len(found) == count
    assert found[0] == (23, 39)
    assert time.perf_counter() - started < 5


def test_a_card_number_beside_an_account_number_is_still_found():
    # The digits inside the account number are left alone; the card on the next line is found.
    mixed = "AT61 1904 3002 3457 3201\n4111 1111 1111 1111"
    assert list(payment_numbers(mixed, include_repeated=False)) == [(25, 44)]
