import pytest
from inventory import Inventory


def test_instances_are_independent():
    a = Inventory()
    a.add("apple", 3)
    b = Inventory()
    assert b.total() == 0


def test_remove_to_zero_drops_sku():
    inv = Inventory()
    inv.add("pear", 2)
    inv.remove("pear", 2)
    assert "pear" not in inv.items


def test_remove_too_many():
    inv = Inventory()
    with pytest.raises(KeyError):
        inv.remove("kiwi")
