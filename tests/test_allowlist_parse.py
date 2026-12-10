"""v0.23 allow-list upload parsing: untrusted .xlsx, never evaluated, normalised, capped (pure)."""

import io
import zipfile

import openpyxl
import pytest

from cutover.engine import allowlist as al


def xlsx(rows, *, title="Sheet1", extra_sheet=None) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = title
    for r in rows:
        ws.append(list(r))
    if extra_sheet:
        ws2 = wb.create_sheet("Other")
        for r in extra_sheet:
            ws2.append(list(r))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_template_is_a_valid_upload():
    r = al.parse_upload(al.template_xlsx(), "template.xlsx")
    assert r.can_apply and r.valid == ("first.person@example.com", "second.person@example.com")
    assert all(a.endswith("@example.com") for a in r.valid)


@pytest.mark.parametrize("header", ["Email", "email", "EMAIL ID", "Email Address", "e-mail", "  Email   ID "])
def test_accepted_header_names_case_insensitive(header):
    r = al.parse_upload(xlsx([["Name", header], ["A", "a@x.com"]]), "list.xlsx")
    assert r.valid == ("a@x.com",) and r.error is None


def test_header_may_sit_below_a_title_row_and_other_columns_are_ignored():
    r = al.parse_upload(xlsx([["Client allow-list"], [], ["Role", "E-mail", "Notes"],
                              ["Assignee", "b@y.org", "=1+1"]]), "list.xlsx")
    assert r.valid == ("b@y.org",) and r.invalid == ()


def test_missing_header_is_refused_naming_every_header_searched():
    r = al.parse_upload(xlsx([["Mail"], ["a@x.com"]]), "list.xlsx")
    assert not r.can_apply
    for h in al.HEADERS:
        assert f'"{h}"' in r.error


def test_only_the_first_sheet_is_read():
    r = al.parse_upload(xlsx([["Nothing here"]], extra_sheet=[["Email"], ["a@x.com"]]), "list.xlsx")
    assert r.error and "no email column" in r.error


def test_normalise_validate_dedupe_and_count():
    r = al.parse_upload(xlsx([
        ["Email"],
        ["  Alice@Example.COM "],   # trimmed + lowercased
        ["alice@example.com"],      # duplicate after normalising
        [None],                     # blank: not read
        ["   "],                    # blank: not read
        ["not-an-address"],
        ["Bob <bob@example.com>"],  # display names are not accepted
        ["a@b"],                    # no TLD
        [12345],                    # not text
        ["=HYPERLINK(\"http://evil\",\"x@y.com\")"],  # formula, never evaluated
        ["carol@example.co.uk"],
    ]), "list.xlsx")
    assert r.valid == ("alice@example.com", "carol@example.co.uk")
    assert r.duplicates == 1 and r.rows_read == 8
    reasons = {i.row: i.reason for i in r.invalid}
    assert reasons == {6: "not a valid email address", 7: "not a valid email address",
                       8: "not a valid email address", 9: "not text", 10: "formula not accepted"}
    assert r.can_apply and len(r.sha256) == 64


def test_formula_cells_are_refused_not_evaluated():
    wb = openpyxl.Workbook()
    wb.active.append(["Email"])
    wb.active.append(["a@x.com"])
    wb.active["A3"] = '=LOWER("B@X.COM")'
    buf = io.BytesIO()
    wb.save(buf)
    r = al.parse_upload(buf.getvalue(), "list.xlsx")
    assert r.valid == ("a@x.com",) and [i.reason for i in r.invalid] == ["formula not accepted"]


def test_zero_valid_addresses_is_refused():
    r = al.parse_upload(xlsx([["Email"], ["nope"]]), "list.xlsx")
    assert not r.can_apply and "no valid email address" in r.error


@pytest.mark.parametrize("name", ["list.xls", "list.csv", "list.xlsm", "list.xlsx.exe", "list"])
def test_only_xlsx_extension(name):
    assert "only .xlsx" in al.parse_upload(al.template_xlsx(), name).error


def test_content_is_checked_not_just_the_extension():
    assert "not an .xlsx" in al.parse_upload(b"Email\na@x.com\n", "list.xlsx").error
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("hello.txt", "hi")
    assert "not an .xlsx" in al.parse_upload(buf.getvalue(), "list.xlsx").error


def test_macro_workbooks_are_refused():
    src = io.BytesIO(al.template_xlsx())
    out = io.BytesIO()
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(out, "w") as zout:
        for item in zin.infolist():
            zout.writestr(item, zin.read(item.filename))
        zout.writestr("xl/vbaProject.bin", b"\x00" * 10)
    assert "macros" in al.parse_upload(out.getvalue(), "list.xlsx").error


def test_size_and_zip_expansion_caps(monkeypatch):
    assert "larger than 2 MB" in al.parse_upload(b"x" * (al.MAX_UPLOAD_BYTES + 1), "list.xlsx").error
    monkeypatch.setattr(al, "MAX_UNZIPPED_BYTES", 1000)
    assert "too large when unpacked" in al.parse_upload(al.template_xlsx(), "list.xlsx").error


def test_address_and_row_caps(monkeypatch):
    monkeypatch.setattr(al, "MAX_ADDRESSES", 3)
    r = al.parse_upload(xlsx([["Email"]] + [[f"u{i}@x.com"] for i in range(4)]), "list.xlsx")
    assert not r.can_apply and "more than 3 addresses" in r.error and r.valid == ()
    monkeypatch.setattr(al, "MAX_ROWS", 2)
    r = al.parse_upload(xlsx([["Email"], ["bad"], ["bad2"], ["bad3"]]), "list.xlsx")
    assert "more than 2 filled rows" in r.error


def test_shown_invalid_values_are_short_plain_text():
    r = al.parse_upload(xlsx([["Email"], ["\u202e" + "x" * 500], ["ok@x.com"]]), "list.xlsx")
    assert len(r.invalid[0].value) <= al.SHOWN_VALUE_MAX and "\u202e" not in r.invalid[0].value


@pytest.mark.parametrize("addr", ["a@x.com", "first.last+tag@sub.example.co.uk", "o'neil@x.ie", "x_y-z@a-b.io"])
def test_valid_addresses(addr):
    assert al.normalise(addr) == (addr, None)


@pytest.mark.parametrize("addr", ["a@@x.com", ".a@x.com", "a.@x.com", "a..b@x.com", "a@-x.com", "a@x.c",
                                  "a b@x.com", "a@x.com,b@y.com", "<a@x.com>", "a@[1.2.3.4]", "\"a\"@x.com"])
def test_invalid_addresses(addr):
    assert al.normalise(addr)[0] is None


def test_every_valid_address_is_searchable_by_the_imap_adapter():
    from cutover.adapters.mail_imap_smtp import _SAFE_SEARCH_VALUE

    for addr in ("o'neil@x.ie", "a+b=c@x.com", "q{x}|~@x.com"):
        assert al.normalise(addr)[0] and _SAFE_SEARCH_VALUE.match(addr)
