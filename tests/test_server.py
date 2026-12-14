from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

import server
from conftest import HTML_BYTES, OTHER_PDF_BYTES, PDF_BYTES, all_files, run


def download(**kwargs):
    return run(server.download_pdf(**kwargs))


# --------------------------------------------------------------------------
# Saving
# --------------------------------------------------------------------------
def test_saves_valid_pdf(mock, area, allow_loopback):
    result = download(url=mock.url("/ok.pdf"), filename="part.pdf")

    assert result["status"] == "saved"
    saved = Path(result["path"])
    assert saved == area.default / "part.pdf"
    assert saved.read_bytes() == PDF_BYTES
    assert result["bytes"] == len(PDF_BYTES)
    assert result["sha256"] == hashlib.sha256(PDF_BYTES).hexdigest()
    assert result["pages"] == 2
    assert result["http_status"] == 200
    assert result["content_type"] == "application/pdf"
    assert result["final_url"] == mock.url("/ok.pdf")
    assert "\n" not in result["message"]
    assert all_files(area.default) == ["part.pdf"]  # no .part left behind
    json.dumps(result)  # every outcome is plain JSON


def test_refuses_html_and_leaves_no_part(mock, area, allow_loopback):
    result = download(url=mock.url("/html"), filename="page.pdf")

    assert result["status"] == "not_pdf"
    assert result["http_status"] == 200
    assert result["content_type"].startswith("text/html")
    assert result["final_url"] == mock.url("/html")
    assert result["page_title"] == "Just a moment..."
    assert "Just a moment..." in result["message"]
    assert all_files(area.allowed) == []


def test_html_served_with_pdf_content_type_is_still_not_pdf(mock, area, allow_loopback):
    result = download(url=mock.url("/html-as-pdf"), filename="page.pdf")

    assert result["status"] == "not_pdf"
    assert result["content_type"] == "application/pdf"
    assert all_files(area.allowed) == []


def test_not_pdf_without_title_reports_start_of_text(mock, area, allow_loopback):
    result = download(url=mock.url("/plain"), filename="x")

    assert result["status"] == "not_pdf"
    assert result["text_snippet"] == "Access denied. Please sign in to continue."
    assert "page_title" not in result


def test_empty_body_is_not_pdf(mock, area, allow_loopback):
    result = download(url=mock.url("/empty"), filename="x")

    assert result["status"] == "not_pdf"
    assert all_files(area.allowed) == []


def test_http_error(mock, area, allow_loopback):
    assert download(url=mock.url("/missing"), filename="x")["http_status"] == 404

    result = download(url=mock.url("/forbidden"), filename="x")

    assert result["status"] == "http_error"
    assert result["http_status"] == 403
    assert result["page_title"] == "Access Denied"
    assert all_files(area.allowed) == []


# --------------------------------------------------------------------------
# Folder selection
# --------------------------------------------------------------------------
def test_saves_into_named_folder_inside_allowed_root(mock, area, allow_loopback):
    result = download(url=mock.url("/ok.pdf"), filename="a.pdf", folder=str(area.second))

    assert result["status"] == "saved"
    assert Path(result["path"]) == area.second / "a.pdf"
    assert all_files(area.default) == []


def test_creates_missing_subfolder(mock, area, allow_loopback):
    target = area.allowed / "new" / "deeper"
    result = download(url=mock.url("/ok.pdf"), filename="a.pdf", folder=str(target))

    assert result["status"] == "saved"
    assert (target / "a.pdf").read_bytes() == PDF_BYTES


def test_missing_subfolder_is_not_created_when_download_fails(mock, area, allow_loopback):
    target = area.allowed / "never"
    result = download(url=mock.url("/html"), filename="a.pdf", folder=str(target))

    assert result["status"] == "not_pdf"
    assert not target.exists()


def test_falls_back_to_default_dir(mock, area, allow_loopback):
    result = download(url=mock.url("/ok.pdf"), filename="a.pdf")

    assert result["status"] == "saved"
    assert Path(result["path"]).parent == area.default


def test_refuses_folder_outside_allowed_roots(mock, area, allow_loopback):
    result = download(url=mock.url("/ok.pdf"), filename="a.pdf", folder=str(area.outside))

    assert result["status"] == "refused"
    assert str(area.allowed) in result["message"]  # the allowed roots are listed
    assert str(area.second) in result["message"]
    assert all_files(area.outside) == []
    assert mock.requests == []  # refused before any network request


def test_refuses_dotdot_escape(mock, area, allow_loopback):
    sneaky = f"{area.allowed}\\sub\\..\\..\\outside"
    result = download(url=mock.url("/ok.pdf"), filename="a.pdf", folder=sneaky)

    assert result["status"] == "refused"
    assert all_files(area.outside) == []
    assert not (area.allowed / "sub").exists()


def test_refuses_relative_folder(mock, area, allow_loopback):
    result = download(url=mock.url("/ok.pdf"), filename="a.pdf", folder="..\\outside")

    assert result["status"] == "refused"


@pytest.mark.skipif(os.name != "nt", reason="junctions are a Windows feature")
def test_refuses_folder_reached_through_junction(mock, area, allow_loopback):
    link = area.allowed / "link"
    made = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(area.outside)], capture_output=True
    )
    assert made.returncode == 0, made.stderr
    try:
        for folder in (link, link / "deeper"):
            result = download(url=mock.url("/ok.pdf"), filename="a.pdf", folder=str(folder))
            assert result["status"] == "refused"
        assert all_files(area.outside) == []
        assert not (area.outside / "deeper").exists()
    finally:
        os.rmdir(link)  # removes the junction only, not its target


def test_refuses_folder_reached_through_symlink(mock, area, allow_loopback):
    link = area.allowed / "symlink"
    try:
        link.symlink_to(area.outside, target_is_directory=True)
    except OSError:
        pytest.skip("creating symlinks needs extra privileges on this machine")
    result = download(url=mock.url("/ok.pdf"), filename="a.pdf", folder=str(link))

    assert result["status"] == "refused"
    assert all_files(area.outside) == []


def test_refuses_everything_when_allowed_dirs_unset(mock, area, allow_loopback, monkeypatch):
    monkeypatch.delenv("PDF_ALLOWED_DIRS")
    result = download(url=mock.url("/ok.pdf"), filename="a.pdf", folder=str(area.allowed))

    assert result["status"] == "refused"
    assert "PDF_ALLOWED_DIRS" in result["message"]
    assert all_files(area.allowed) == []


def test_refuses_default_dir_outside_allowed_roots(mock, area, allow_loopback, monkeypatch):
    monkeypatch.setenv("PDF_DEFAULT_DIR", str(area.outside))
    result = download(url=mock.url("/ok.pdf"), filename="a.pdf")

    assert result["status"] == "refused"
    assert all_files(area.outside) == []


def test_refuses_when_no_folder_and_no_default(mock, area, allow_loopback, monkeypatch):
    monkeypatch.delenv("PDF_DEFAULT_DIR")

    assert download(url=mock.url("/ok.pdf"), filename="a.pdf")["status"] == "refused"


def test_allowed_folders_tool(area, monkeypatch):
    info = server.allowed_folders()
    assert info["allowed_roots"] == [str(area.allowed), str(area.second)]
    assert info["default_dir"] == str(area.default)
    assert info["default_dir_usable"] is True
    assert info["max_mb"] == 50
    assert info["timeout_s"] == 60

    monkeypatch.setenv("PDF_DEFAULT_DIR", str(area.outside))
    assert server.allowed_folders()["default_dir_usable"] is False

    monkeypatch.delenv("PDF_ALLOWED_DIRS")
    info = server.allowed_folders()
    assert info["allowed_roots"] == []
    assert "refused" in info["message"]


def test_tools_are_registered_with_mcp():
    names = {tool.name for tool in run(server.mcp.list_tools())}
    assert names == {"download_pdf", "allowed_folders", "rate_status"}


# --------------------------------------------------------------------------
# Existing files
# --------------------------------------------------------------------------
def test_exists_without_overwrite_then_replaces_with_overwrite(mock, area, allow_loopback):
    existing = area.default / "part.pdf"
    existing.write_bytes(b"%PDF-old contents")

    result = download(url=mock.url("/other.pdf"), filename="part")
    assert result["status"] == "exists"
    assert result["path"] == str(existing)
    assert result["bytes"] == len(b"%PDF-old contents")
    assert result["modified"]
    assert existing.read_bytes() == b"%PDF-old contents"
    assert mock.requests == []  # known name: decided without touching the network

    result = download(url=mock.url("/other.pdf"), filename="part", overwrite=True)
    assert result["status"] == "saved"
    assert existing.read_bytes() == OTHER_PDF_BYTES
    assert result["pages"] == 3
    assert all_files(area.default) == ["part.pdf"]


def test_exists_when_name_comes_from_the_response(mock, area, allow_loopback):
    existing = area.default / "TPS54331 datasheet.pdf"
    existing.write_bytes(b"keep me")

    result = download(url=mock.url("/attachment"))

    assert result["status"] == "exists"
    assert existing.read_bytes() == b"keep me"
    assert all_files(area.default) == ["TPS54331 datasheet.pdf"]


def test_overwrite_with_bad_download_keeps_the_existing_file(mock, area, allow_loopback):
    existing = area.default / "part.pdf"
    existing.write_bytes(b"%PDF-old contents")

    result = download(url=mock.url("/html"), filename="part.pdf", overwrite=True)

    assert result["status"] == "not_pdf"
    assert existing.read_bytes() == b"%PDF-old contents"
    assert all_files(area.default) == ["part.pdf"]


def test_foreign_part_file_is_never_touched(mock, area, allow_loopback):
    foreign = area.default / "part.pdf.part"
    foreign.write_bytes(b"someone else's data")

    result = download(url=mock.url("/ok.pdf"), filename="part.pdf")

    assert result["status"] == "error"
    assert foreign.read_bytes() == b"someone else's data"
    assert all_files(area.default) == ["part.pdf.part"]


def test_other_files_in_the_folder_are_untouched(mock, area, allow_loopback):
    neighbour = area.default / "notes.txt"
    neighbour.write_text("hands off")

    download(url=mock.url("/ok.pdf"), filename="a.pdf")
    download(url=mock.url("/html"), filename="b.pdf")
    download(url=mock.url("/big-declared"), filename="c.pdf")

    assert neighbour.read_text() == "hands off"
    assert all_files(area.default) == ["a.pdf", "notes.txt"]


# --------------------------------------------------------------------------
# Headers and redirects
# --------------------------------------------------------------------------
def assert_browser_headers(headers):
    assert headers["User-Agent"] == server.USER_AGENT
    assert headers["Accept"] == "application/pdf,text/html;q=0.9,*/*;q=0.8"
    assert headers["Accept-Language"] == "en-US,en;q=0.9"


def test_headers_arrive_including_after_redirects(mock, area, allow_loopback):
    result = download(url=mock.url("/redirect"), filename="a.pdf")

    assert result["status"] == "saved"
    assert result["final_url"] == mock.url("/ok.pdf")
    assert [path for path, _ in mock.requests] == ["/redirect", "/hop2", "/ok.pdf"]
    for _, headers in mock.requests:
        assert_browser_headers(headers)


def test_user_agent_constant_is_the_configured_browser_string():
    assert server.USER_AGENT == (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )


def test_gives_up_after_ten_redirects(mock, area, allow_loopback, monkeypatch):
    monkeypatch.setenv("PDF_MAX_PER_MIN", "100")  # 11 requests: over the default per-minute cap
    result = download(url=mock.url("/loop"), filename="a.pdf")

    assert result["status"] == "error"
    assert "redirect" in result["message"]
    assert len(mock.requests) == 11  # the first request plus 10 redirects
    assert all_files(area.allowed) == []


# --------------------------------------------------------------------------
# Size cap
# --------------------------------------------------------------------------
def test_size_cap_trips_mid_stream(mock, area, allow_loopback, monkeypatch):
    monkeypatch.setenv("PDF_MAX_MB", "1")
    result = download(url=mock.url("/big-stream"), filename="big.pdf")

    assert result["status"] == "too_large"
    assert result["bytes"] > 1024 * 1024  # it really was streaming when it stopped
    assert all_files(area.allowed) == []


def test_size_cap_from_declared_length(mock, area, allow_loopback):
    result = download(url=mock.url("/big-declared"), filename="big.pdf")

    assert result["status"] == "too_large"
    assert all_files(area.allowed) == []


# --------------------------------------------------------------------------
# URL rules and the SSRF guard
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "target",
    [
        "http://10.1.2.3/x.pdf",
        "http://192.168.1.10/x.pdf",
        "http://172.16.0.1/x.pdf",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/x.pdf",
        "http://[fe80::1]/x.pdf",
        "http://[fd00::1]/x.pdf",
        "http://[::ffff:10.0.0.1]/x.pdf",
        "http://224.0.0.1/x.pdf",
        "http://localhost/x.pdf",
        "file:///C:/Windows/win.ini",
        "ftp://example.com/x.pdf",
    ],
)
def test_redirect_to_private_address_is_refused(mock, area, allow_loopback, target):
    result = download(url=mock.url(f"/redirect-to?to={target}"), filename="a.pdf")

    assert result["status"] == "refused"
    assert len(mock.requests) == 1  # only the redirecting request was made
    assert all_files(area.allowed) == []


def test_loopback_is_refused_by_the_real_guard(mock, area):
    # No allow_loopback fixture here: this is the guard exactly as it ships.
    result = download(url=mock.url("/ok.pdf"), filename="a.pdf")

    assert result["status"] == "refused"
    assert mock.requests == []
    assert all_files(area.allowed) == []


def test_connect_time_guard_refuses_even_if_the_url_check_is_bypassed(mock, area, monkeypatch):
    # Simulates DNS rebinding: the up-front URL check passes, but the address
    # used for the actual connection is not public.
    async def no_check(url):
        return None

    monkeypatch.setattr(server, "_check_url", no_check)
    result = download(url=mock.url("/ok.pdf"), filename="a.pdf")

    assert result["status"] == "refused"
    assert mock.requests == []


@pytest.mark.parametrize(
    "address, blocked",
    [
        ("127.0.0.1", True),
        ("10.0.0.1", True),
        ("172.31.255.255", True),
        ("192.168.0.1", True),
        ("169.254.1.1", True),
        ("100.64.0.1", True),
        ("0.0.0.0", True),
        ("224.0.0.251", True),
        ("239.255.255.250", True),
        ("::1", True),
        ("::", True),
        ("fe80::1%12", True),
        ("fc00::1", True),
        ("ff02::1", True),
        ("ff0e::1", True),
        ("::ffff:127.0.0.1", True),
        ("::ffff:192.168.1.1", True),
        ("2002:c0a8:0101::1", True),  # 6to4 wrapping 192.168.1.1
        ("64:ff9b::a00:1", True),  # NAT64 wrapping 10.0.0.1
        ("not-an-ip", True),
        ("8.8.8.8", False),
        ("1.1.1.1", False),
        ("2606:4700:4700::1111", False),
    ],
)
def test_blocked_addresses(address, blocked):
    assert server._is_blocked_ip(address) is blocked


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/a.pdf",
        "file:///C:/Windows/win.ini",
        "javascript:alert(1)",
        "example.com/a.pdf",
        "http:///a.pdf",
        "http://user:pw@example.com/a.pdf",
        "",
    ],
)
def test_refuses_urls_that_are_not_plain_http(area, url):
    assert download(url=url, filename="a.pdf")["status"] == "refused"


def test_refuses_overlong_url(area):
    result = download(url="https://example.com/" + "a" * 2048, filename="a.pdf")

    assert result["status"] == "refused"
    assert "2048" in result["message"]


# --------------------------------------------------------------------------
# File names
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "given, expected",
    [
        ("LQH2HPZ150MJRL", "LQH2HPZ150MJRL.pdf"),
        ("LQH2HPZ150MJRL.pdf", "LQH2HPZ150MJRL.pdf"),
        ("part.PDF", "part.pdf"),
        ("VLS3015CX-150M-1", "VLS3015CX-150M-1.pdf"),
        ("MAX3232.rev2", "MAX3232.rev2.pdf"),
        ("page.html", "page.html.pdf"),
        ("payload.exe", "payload.exe.pdf"),
        ("..\\..\\Windows\\evil.pdf", "evil.pdf"),
        ("../../etc/passwd", "passwd.pdf"),
        ("C:\\Users\\x\\a.pdf", "a.pdf"),
        ("sub/dir/name", "name.pdf"),
        ('a<b>c:d"e|f?g*h.pdf', "abcdefgh.pdf"),
        ("tab\tand\nnewline.pdf", "tab and newline.pdf"),
        ("ctrl\x00\x1fchars", "ctrlchars.pdf"),
        ("name:stream.pdf", "namestream.pdf"),
        ("  spaced name . ", "spaced name.pdf"),
        ("trailing.dots...", "trailing.dots.pdf"),
        ("CON", "_CON.pdf"),
        ("nul.pdf", "_nul.pdf"),
        ("COM1.txt", "_COM1.txt.pdf"),
        ("..", "datasheet.pdf"),
        (".", "datasheet.pdf"),
        ("...pdf", "datasheet.pdf"),
        ("", "datasheet.pdf"),
        ("///", "datasheet.pdf"),
        (None, "datasheet.pdf"),
    ],
)
def test_sanitize_filename(given, expected):
    assert server.sanitize_filename(given) == expected


def test_sanitize_filename_limits_length():
    name = server.sanitize_filename("x" * 500)
    assert name.endswith(".pdf")
    assert len(name) <= server.MAX_STEM_CHARS + 4


def test_filename_with_traversal_stays_in_the_target_folder(mock, area, allow_loopback):
    result = download(url=mock.url("/ok.pdf"), filename="..\\..\\outside\\evil.pdf")

    assert result["status"] == "saved"
    assert Path(result["path"]) == area.default / "evil.pdf"
    assert all_files(area.outside) == []


def test_filename_from_content_disposition(mock, area, allow_loopback):
    result = download(url=mock.url("/attachment"))

    assert result["status"] == "saved"
    assert Path(result["path"]).name == "TPS54331 datasheet.pdf"


def test_hostile_content_disposition_is_sanitized(mock, area, allow_loopback):
    result = download(url=mock.url("/attachment-evil"))

    assert result["status"] == "saved"
    assert Path(result["path"]) == area.default / "evil.exe.pdf"


def test_filename_from_last_url_segment(mock, area, allow_loopback):
    result = download(url=mock.url("/files/LM317%20rev%20B.pdf"))
    assert Path(result["path"]).name == "LM317 rev B.pdf"

    result = download(url=mock.url("/download?file=x.pdf"))
    assert Path(result["path"]).name == "download.pdf"


def test_filename_falls_back_to_datasheet(mock, area, allow_loopback):
    result = download(url=mock.url("/"))

    assert result["status"] == "saved"
    assert Path(result["path"]).name == "datasheet.pdf"


def test_content_disposition_parsing():
    parse = server._name_from_content_disposition
    assert parse('attachment; filename="a b.pdf"') == "a b.pdf"
    assert parse("attachment; filename=plain.pdf") == "plain.pdf"
    assert parse("attachment; filename*=UTF-8''na%C3%AFve.pdf") == "naïve.pdf"
    assert parse("inline") is None
    assert parse(None) is None


def test_describe_body():
    assert server.describe_body(HTML_BYTES, "utf-8") == ("Just a moment...", None)
    title, snippet = server.describe_body(b"<html><body><p>" + b"word " * 200 + b"</p></body></html>", None)
    assert title is None
    assert len(snippet) <= 200 and snippet.startswith("word word")
    assert server.describe_body(b"", None) == (None, None)
    assert server.describe_body(b"<title>caf\xe9</title>", "no-such-codec")[0] is not None


# --------------------------------------------------------------------------
# URL rewrites
# --------------------------------------------------------------------------
TDK_A = (
    "https://product.tdk.com/en/system/files?file=dam/doc/product/inductor/inductor/smd/"
    "catalog/inductor_commercial_power_vls3015cx-1_en.pdf"
)
TDK_B = (
    "https://product.tdk.com/en/system/files/dam/doc/product/inductor/inductor/smd/"
    "catalog/inductor_commercial_power_vls3015cx-1_en.pdf"
)


def test_tdk_rule_is_in_the_table():
    assert [(rule.site, rule.host) for rule in server.URL_REWRITES] == [("TDK", "product.tdk.com")]


@pytest.mark.parametrize(
    "url, expected",
    [
        (TDK_A, TDK_B),
        # the scheme, the host as written and the locale prefix are kept
        (
            "http://Product.TDK.com/ja/system/files?file=dam/doc/a.pdf",
            "http://Product.TDK.com/ja/system/files/dam/doc/a.pdf",
        ),
        (
            "https://product.tdk.com/system/files?file=dam/a.pdf",
            "https://product.tdk.com/system/files/dam/a.pdf",
        ),
        # <path> is URL-decoded once, then written back as a path
        (
            "https://product.tdk.com/en/system/files?file=dam%2Fdoc%2Fa%20b.pdf",
            "https://product.tdk.com/en/system/files/dam/doc/a%20b.pdf",
        ),
        # ...and only once: an encoded "%2e%2e" stays text, it does not become ".."
        (
            "https://product.tdk.com/en/system/files?file=dam/%252e%252e/a.pdf",
            "https://product.tdk.com/en/system/files/dam/%252e%252e/a.pdf",
        ),
        # kept relative: a leading slash cannot escape "/system/files/"
        (
            "https://product.tdk.com/en/system/files?file=/dam/a.pdf",
            "https://product.tdk.com/en/system/files/dam/a.pdf",
        ),
        # a fragment is dropped
        (
            "https://product.tdk.com/en/system/files?file=dam/a.pdf#page=2",
            "https://product.tdk.com/en/system/files/dam/a.pdf",
        ),
    ],
)
def test_tdk_rule_rewrites(url, expected):
    assert server.rewrite_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://product.tdk.com/en/system/files?file=../../etc/passwd",
        "https://product.tdk.com/en/system/files?file=dam/../../secret.pdf",
        "https://product.tdk.com/en/system/files?file=dam/doc/..",
        "https://product.tdk.com/en/system/files?file=dam%2F..%2Fa.pdf",
        "https://product.tdk.com/en/system/files?file=dam/%2e%2e/a.pdf",
        "https://product.tdk.com/en/system/files?file=dam%5C..%5Ca.pdf",
    ],
)
def test_dotdot_in_file_parameter_is_refused(area, url):
    with pytest.raises(server.Refused):
        server.rewrite_url(url)

    result = download(url=url, filename="a.pdf")  # refused before any request is made
    assert result["status"] == "refused"
    assert ".." in result["message"]
    assert result["requested_url"] == url
    assert result["rewritten_url"] is None
    assert all_files(area.allowed) == []


@pytest.mark.parametrize(
    "url",
    [
        TDK_B,  # already the direct form
        "https://product.tdk.com/en/system/files",
        "https://product.tdk.com/en/system/files?file=",
        "https://product.tdk.com/en/system/files?file=dam/a.pdf&x=1",
        "https://product.tdk.com/en/system/files?other=dam/a.pdf",
        "https://product.tdk.com/en/system/filesystem?file=dam/a.pdf",
        "https://product.tdk.com/en/search?file=dam/a.pdf",
        "https://www.tdk.com/en/system/files?file=dam/a.pdf",
        "https://product.tdk.com.example.org/en/system/files?file=dam/a.pdf",
        "https://example.com/en/system/files?file=dam/a.pdf",
        "https://pim.murata.com/asset/pim4/inductor/JELF243A-9129_PDF_INDUCTOR",
        "not a url",
        "",
    ],
)
def test_urls_that_match_no_rule_are_not_rewritten(url):
    assert server.rewrite_url(url) is None


def test_non_matching_url_passes_through_unchanged(mock, area, allow_loopback, mock_rule):
    url = mock.url("/download?file=x.pdf")
    result = download(url=url, filename="a.pdf")

    assert result["status"] == "saved"
    assert result["requested_url"] == url
    assert result["rewritten_url"] is None
    assert "attempts" not in result
    assert mock.targets == ["/download?file=x.pdf"]


def test_rewritten_url_is_requested_instead_of_the_original(mock, area, allow_loopback, mock_rule):
    url = mock.url("/en/system/files?file=dam/doc/ok%20file.pdf")
    result = download(url=url, filename="a.pdf")

    assert result["status"] == "saved"
    assert result["requested_url"] == url
    assert result["rewritten_url"] == mock.url("/en/system/files/dam/doc/ok%20file.pdf")
    assert result["final_url"] == result["rewritten_url"]
    assert "attempts" not in result
    assert mock.targets == ["/en/system/files/dam/doc/ok%20file.pdf"]  # the original was never sent
    assert_browser_headers(mock.requests[0][1])
    assert (area.default / "a.pdf").read_bytes() == PDF_BYTES


def test_without_the_rule_the_same_url_is_sent_as_given(mock, area, allow_loopback):
    url = mock.url("/en/system/files?file=dam/doc/ok%20file.pdf")
    result = download(url=url, filename="a.pdf")

    assert result["status"] == "http_error"
    assert result["rewritten_url"] is None
    assert mock.targets == ["/en/system/files?file=dam/doc/ok%20file.pdf"]


def test_falls_back_to_original_url_when_the_rewrite_404s(mock, area, allow_loopback, mock_rule):
    url = mock.url("/fb/system/files?file=dam/gone.pdf")
    result = download(url=url, filename="a.pdf")

    assert result["status"] == "saved"
    assert result["requested_url"] == url
    assert result["rewritten_url"] == mock.url("/fb/system/files/dam/gone.pdf")
    assert result["final_url"] == url
    assert mock.targets == ["/fb/system/files/dam/gone.pdf", "/fb/system/files?file=dam/gone.pdf"]
    assert [(a["url"], a["status"], a["http_status"]) for a in result["attempts"]] == [
        (result["rewritten_url"], "http_error", 404),
        (url, "saved", 200),
    ]
    assert "404" in result["message"] and "original URL" in result["message"]
    assert "\n" not in result["message"]
    assert (area.default / "a.pdf").read_bytes() == OTHER_PDF_BYTES
    assert all_files(area.default) == ["a.pdf"]
    json.dumps(result)


def test_original_is_tried_only_once_and_both_failures_are_reported(mock, area, allow_loopback, mock_rule):
    url = mock.url("/en/system/files?file=dam/missing.pdf")
    result = download(url=url, filename="a.pdf")

    assert result["status"] == "http_error"
    assert result["http_status"] == 403  # the outcome of the original URL
    assert mock.targets == ["/en/system/files/dam/missing.pdf", "/en/system/files?file=dam/missing.pdf"]
    assert [(a["status"], a["http_status"]) for a in result["attempts"]] == [
        ("http_error", 404),
        ("http_error", 403),
    ]
    assert all_files(area.allowed) == []


def test_existing_file_is_reported_without_any_request_even_when_a_rule_matches(
    mock, area, allow_loopback, mock_rule
):
    (area.default / "a.pdf").write_bytes(b"keep me")
    url = mock.url("/en/system/files?file=dam/doc/ok%20file.pdf")
    result = download(url=url, filename="a.pdf")

    assert result["status"] == "exists"
    assert result["requested_url"] == url
    assert result["rewritten_url"] == mock.url("/en/system/files/dam/doc/ok%20file.pdf")
    assert mock.targets == []
    assert (area.default / "a.pdf").read_bytes() == b"keep me"


def test_every_result_carries_requested_and_rewritten_url(mock, area, allow_loopback):
    for url, kwargs in [
        (mock.url("/ok.pdf"), {}),
        (mock.url("/html"), {}),
        (mock.url("/missing"), {}),
        (mock.url("/big-declared"), {}),
        (mock.url("/ok.pdf"), {"folder": str(area.outside)}),
        ("ftp://example.com/a.pdf", {}),
    ]:
        result = download(url=url, filename="fields.pdf", overwrite=True, **kwargs)
        assert result["requested_url"] == url
        assert "rewritten_url" in result and result["rewritten_url"] is None
        assert list(result)[0] == "status"


# --------------------------------------------------------------------------
# Embedded-URL unwrap
# --------------------------------------------------------------------------
TI_WRAPPER = (
    "https://www.ti.com/general/docs/suppproductinfo.tsp?distId=10"
    "&gotoUrl=https%3A%2F%2Fwww.ti.com%2Flit%2Fgpn%2Ftps2552"
)
TI = "https://www.ti.com"


def wrap(outer: str, inner: str, name: str = "gotoUrl") -> str:
    """outer with inner added as a fully URL-encoded query parameter."""
    return f"{outer}{'&' if '?' in outer else '?'}{name}={quote(inner, safe='')}"


def test_ti_wrapper_is_unwrapped():
    assert server.find_rewrite(TI_WRAPPER) == (f"{TI}/lit/gpn/tps2552", "embedded_url")
    assert server.rewrite_url(TI_WRAPPER) == f"{TI}/lit/gpn/tps2552"


@pytest.mark.parametrize(
    "url, expected",
    [
        # other parameters do not matter, before or after
        (f"{TI}/w?a=1&u=https%3A%2F%2Fwww.ti.com%2Fa.pdf&b=2", f"{TI}/a.pdf"),
        # the value may be written without encoding
        (f"{TI}/w?u=https://www.ti.com/a.pdf", f"{TI}/a.pdf"),
        # host names are compared without case
        ("https://WWW.TI.com/w?u=https%3A%2F%2Fwww.ti.com%2Fa.pdf", f"{TI}/a.pdf"),
        # only the host has to match, not the scheme
        (f"{TI}/w?u=http%3A%2F%2Fwww.ti.com%2Fa.pdf", "http://www.ti.com/a.pdf"),
        # the embedded URL keeps its own query
        (f"{TI}/w?u=https%3A%2F%2Fwww.ti.com%2Fa%3Fid%3D7%26v%3D2", f"{TI}/a?id=7&v=2"),
        # ...is URL-decoded once only
        (f"{TI}/w?u=https%3A%2F%2Fwww.ti.com%2Fa%2520b.pdf", f"{TI}/a%20b.pdf"),
        # ...and loses its fragment
        (f"{TI}/w?u=https%3A%2F%2Fwww.ti.com%2Fa.pdf%23page%3D3", f"{TI}/a.pdf"),
    ],
)
def test_embedded_url_is_unwrapped(url, expected):
    assert server.find_rewrite(url) == (expected, "embedded_url")


@pytest.mark.parametrize(
    "url",
    [
        # another host, a sibling subdomain, and two look-alikes
        f"{TI}/w?u=https%3A%2F%2Fexample.com%2Fa.pdf",
        f"{TI}/w?u=https%3A%2F%2Fdownloads.ti.com%2Fa.pdf",
        f"{TI}/w?u=https%3A%2F%2Fwww.ti.com.example.org%2Fa.pdf",
        f"{TI}/w?u=https%3A%2F%2Fwww.ti.com%40example.org%2Fa.pdf",
        # two URL-valued parameters: no way to tell which one is the target
        f"{TI}/w?u=https%3A%2F%2Fwww.ti.com%2Fa.pdf&ref=https%3A%2F%2Fwww.ti.com%2Fb.pdf",
        f"{TI}/w?u=https%3A%2F%2Fwww.ti.com%2Fa.pdf&ref=https%3A%2F%2Fexample.com%2F",
        # the outer link already names a PDF
        f"{TI}/lit/ds/tps2552.pdf?ref=https%3A%2F%2Fwww.ti.com%2Fproduct%2FTPS2552",
        f"{TI}/lit/ds/TPS2552.PDF?ref=https%3A%2F%2Fwww.ti.com%2Fproduct%2FTPS2552",
        # not http(s), credentials, no host
        f"{TI}/w?u=ftp%3A%2F%2Fwww.ti.com%2Fa.pdf",
        f"{TI}/w?u=javascript%3Aalert(1)",
        f"{TI}/w?u=https%3A%2F%2Fuser%3Apw%40www.ti.com%2Fa.pdf",
        f"{TI}/w?u=https%3A%2F%2F%2Fa.pdf",
        # a URL inside a longer value, before or after it
        f"{TI}/w?u=see%20https%3A%2F%2Fwww.ti.com%2Fa.pdf",
        f"{TI}/w?u=https%3A%2F%2Fwww.ti.com%2Fa.pdf%20and%20more",
        f"{TI}/w?u=https%3A%2F%2Fwww.ti.com%2Fa.pdf+more",
        f"{TI}/w?u=https%3A%2F%2Fwww.ti.com%5Ca.pdf",
        # not absolute
        f"{TI}/w?u=%2Flit%2Fa.pdf",
        f"{TI}/w?u=%2F%2Fwww.ti.com%2Fa.pdf",
        f"{TI}/w?u=www.ti.com%2Fa.pdf",
        # in the fragment, not the query
        f"{TI}/w#u=https://www.ti.com/a.pdf",
        # the outer link is not http(s)
        "ftp://www.ti.com/w?u=https%3A%2F%2Fwww.ti.com%2Fa.pdf",
    ],
)
def test_embedded_url_is_not_unwrapped_when_in_doubt(url):
    assert server.find_rewrite(url) is None
    assert server.rewrite_url(url) is None


def test_embedded_url_on_an_allowlisted_host_is_unwrapped(monkeypatch):
    url = f"{TI}/w?u=https%3A%2F%2Fdownloads.ti.com%2Fa.pdf"
    assert server.UNWRAP_ALLOWED_HOSTS == frozenset()  # ships empty
    assert server.find_rewrite(url) is None

    monkeypatch.setattr(server, "UNWRAP_ALLOWED_HOSTS", frozenset({"downloads.ti.com"}))

    assert server.find_rewrite(url) == ("https://downloads.ti.com/a.pdf", "embedded_url")
    assert server.find_rewrite(f"{TI}/w?u=https%3A%2F%2Fexample.com%2Fa.pdf") is None


def test_doubly_wrapped_url_is_unwrapped_once():
    middle = wrap(f"{TI}/w2", f"{TI}/a.pdf")
    outer = wrap(f"{TI}/w1", middle)

    assert server.rewrite_url(outer) == middle
    assert server.rewrite_url(middle) == f"{TI}/a.pdf"  # it could be unwrapped again, but is not


def test_site_rules_come_before_the_embedded_url_rule():
    assert server.find_rewrite(TDK_A) == (TDK_B, "site_rule:TDK")
    # A URL on a rule's host that is not the rule's shape is still open to the generic rule.
    url = "https://product.tdk.com/en/redirect?to=https%3A%2F%2Fproduct.tdk.com%2Fa.pdf"
    assert server.find_rewrite(url) == ("https://product.tdk.com/a.pdf", "embedded_url")


def test_wrapper_alone_is_an_empty_page(mock, area, allow_loopback):
    # What TI's wrapper gives a plain client: nothing to save and nothing to follow.
    result = download(url=mock.url("/wrapper?distId=10"), filename="a.pdf")

    assert result["status"] == "not_pdf"
    assert "empty body" in result["message"]
    assert result["rewritten_url"] is None and result["rewrite_step"] is None


def test_wrapper_link_downloads_the_embedded_url_only(mock, area, allow_loopback):
    inner = mock.url("/ok.pdf")
    url = wrap(mock.url("/wrapper?distId=10"), inner)
    result = download(url=url, filename="a.pdf")

    assert result["status"] == "saved"
    assert result["requested_url"] == url
    assert result["rewritten_url"] == inner
    assert result["rewrite_step"] == "embedded_url"
    assert result["final_url"] == inner
    assert "attempts" not in result
    assert mock.targets == ["/ok.pdf"]  # the wrapper itself was never requested
    assert_browser_headers(mock.requests[0][1])
    assert (area.default / "a.pdf").read_bytes() == PDF_BYTES
    json.dumps(result)


def test_doubly_wrapped_link_is_unwrapped_once_when_downloading(mock, area, allow_loopback):
    middle = wrap(mock.url("/download"), mock.url("/other.pdf"), "u")
    url = wrap(mock.url("/wrapper"), middle, "u")
    result = download(url=url, filename="a.pdf")

    assert result["status"] == "saved"
    assert result["rewritten_url"] == middle
    assert mock.targets == [middle[len(mock.base):]]  # sent as it stands, "/other.pdf" never asked for
    assert (area.default / "a.pdf").read_bytes() == PDF_BYTES


def test_embedded_url_that_is_not_a_pdf_falls_back_to_the_original_once(mock, area, allow_loopback):
    inner = mock.url("/html")
    url = wrap(mock.url("/download"), inner, "next")
    result = download(url=url, filename="a.pdf")

    assert result["status"] == "saved"
    assert result["rewritten_url"] == inner
    assert result["rewrite_step"] == "embedded_url"
    assert result["final_url"] == url
    assert mock.targets == ["/html", url[len(mock.base):]]
    assert [(a["url"], a["step"], a["status"]) for a in result["attempts"]] == [
        (inner, "embedded_url", "not_pdf"),
        (url, "original", "saved"),
    ]
    assert "original URL" in result["message"] and "\n" not in result["message"]
    assert (area.default / "a.pdf").read_bytes() == PDF_BYTES


def test_embedded_url_and_wrapper_both_failing_reports_both(mock, area, allow_loopback):
    url = wrap(mock.url("/wrapper"), mock.url("/html"))
    result = download(url=url, filename="a.pdf")

    assert result["status"] == "not_pdf"
    assert len(mock.targets) == 2  # the embedded URL, then the original once, and no more
    assert [(a["step"], a["status"]) for a in result["attempts"]] == [
        ("embedded_url", "not_pdf"),
        ("original", "not_pdf"),
    ]
    assert all_files(area.allowed) == []


def test_refused_embedded_url_gets_the_same_one_fallback_as_a_site_rule(mock, area, allow_loopback):
    url = wrap(mock.url("/download"), mock.url("/forbidden"))
    result = download(url=url, filename="a.pdf")

    assert result["status"] == "saved"
    assert [(a["step"], a["http_status"]) for a in result["attempts"]] == [
        ("embedded_url", 403),
        ("original", 200),
    ]
    assert len(mock.targets) == 2
    # The host is in cooldown afterwards, wrapper links included.
    again = download(url=wrap(mock.url("/wrapper"), mock.url("/ok.pdf")), filename="b.pdf")
    assert again["status"] == "cooldown"
    assert again["rewrite_step"] == "embedded_url"
    assert "attempts" not in again
    assert len(mock.targets) == 2


def test_embedded_url_on_another_host_is_not_followed(mock, area, allow_loopback, fake_dns, monkeypatch):
    inner = mock.at("files.test", "/other.pdf")
    url = wrap(mock.url("/download"), inner)

    result = download(url=url, filename="a.pdf")

    assert result["status"] == "saved"
    assert result["rewritten_url"] is None and result["rewrite_step"] is None
    assert mock.targets == [url[len(mock.base):]]  # sent as given
    assert (area.default / "a.pdf").read_bytes() == PDF_BYTES

    monkeypatch.setattr(server, "UNWRAP_ALLOWED_HOSTS", frozenset({"files.test"}))
    result = download(url=url, filename="b.pdf")

    assert result["rewritten_url"] == inner
    assert mock.targets[-1] == "/other.pdf"
    assert (area.default / "b.pdf").read_bytes() == OTHER_PDF_BYTES


def test_site_rule_results_name_their_step(mock, area, allow_loopback, mock_rule):
    saved = download(url=mock.url("/en/system/files?file=dam/doc/ok%20file.pdf"), filename="a.pdf")
    assert saved["rewrite_step"] == "site_rule:mock"

    fallback = download(url=mock.url("/fb/system/files?file=dam/gone.pdf"), filename="b.pdf")
    assert fallback["rewrite_step"] == "site_rule:mock"
    assert [a["step"] for a in fallback["attempts"]] == ["site_rule:mock", "original"]


# --------------------------------------------------------------------------
# Response headers in failures
# --------------------------------------------------------------------------
def test_not_pdf_reports_headers_and_never_follows_refresh(mock, area, allow_loopback):
    result = download(url=mock.url("/refresh"), filename="a.pdf")

    assert result["status"] == "not_pdf"
    headers = result["response_headers"]
    assert headers["Refresh"] == "0; url=/ok.pdf"
    assert headers["Content-Length"] == "0"
    assert headers["Server"].startswith("BaseHTTP")
    assert set(headers) == {"Server", "Refresh", "Content-Length"}
    assert mock.targets == ["/refresh"]  # reported only
    assert all_files(area.allowed) == []
    json.dumps(result)


def test_http_error_reports_headers(mock, area, allow_loopback):
    result = download(url=mock.url("/forbidden"), filename="a.pdf")

    assert result["status"] == "http_error"
    assert set(result["response_headers"]) == {"Server", "Content-Length"}


def test_saved_result_has_no_response_headers(mock, area, allow_loopback):
    assert "response_headers" not in download(url=mock.url("/ok.pdf"), filename="a.pdf")


def test_failed_attempts_keep_their_response_headers(mock, area, allow_loopback):
    result = download(url=wrap(mock.url("/download"), mock.url("/refresh")), filename="a.pdf")

    first, second = result["attempts"]
    assert first["response_headers"]["Refresh"] == "0; url=/ok.pdf"
    assert "response_headers" not in second  # that one was saved


def test_reported_headers_are_short_single_lines():
    response = httpx.Response(
        200, headers={"Server": "edge \t one" + "x" * 500, "Refresh": "  ", "X-Other": "no"}
    )
    headers = server._reported_headers(response)

    assert set(headers) == {"Server"}  # blank and unlisted headers are left out
    assert headers["Server"].startswith("edge one") and len(headers["Server"]) == 200
    assert server._reported_headers(httpx.Response(200)) is None
