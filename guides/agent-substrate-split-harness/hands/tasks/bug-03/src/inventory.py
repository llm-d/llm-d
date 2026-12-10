class Inventory:
    def __init__(self, items={}):
        self.items = items

    def add(self, sku, qty=1):
        if qty <= 0:
            raise ValueError("qty must be positive")
        self.items[sku] = self.items.get(sku, 0) + qty

    def remove(self, sku, qty=1):
        have = self.items.get(sku, 0)
        if qty > have:
            raise KeyError(sku)
        self.items[sku] = have - qty

    def total(self):
        return sum(self.items.values())
