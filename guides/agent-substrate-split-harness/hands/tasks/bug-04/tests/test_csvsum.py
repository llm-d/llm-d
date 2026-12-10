from csvsum import parse_line, column_sum


def test_plain():
    assert parse_line("a, b ,c") == ["a", "b", "c"]


def test_quoted_comma():
    assert parse_line('"Smith, J",42') == ["Smith, J", "42"]


def test_column_sum_with_quotes():
    text = 'name,amount\n"Smith, J",10.5\n"Doe, A",4.5\n'
    assert column_sum(text, "amount") == 15.0
