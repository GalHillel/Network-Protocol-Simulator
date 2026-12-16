"""The page in a real browser. Skipped where Playwright is not installed."""

import os
import threading

import pytest

from netlab.web.server import Lab, LabServer

playwright = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed")


@pytest.fixture(scope="module")
def browser():
    with playwright.sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel=os.environ.get("NETLAB_BROWSER"))
        except playwright.Error as error:
            pytest.skip(f"no browser: {error}")
        yield browser
        browser.close()


@pytest.fixture(scope="module")
def url(tmp_path_factory):
    lab = Lab(home=tmp_path_factory.mktemp("home"))
    server = LabServer(0, lab)
    lab.services.start_all()
    thread = threading.Thread(target=server.serve_forever, args=(0.05,))
    thread.start()
    yield server.url
    server.stopping.set()
    server.shutdown()
    server.server_close()
    thread.join(5)
    lab.close()


@pytest.fixture
def nothing_left_behind():
    """The shared server keeps its threads between tests."""


@pytest.fixture
def page(browser, url):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    problems = []
    page.on("pageerror", lambda error: problems.append(str(error)))
    # The browser logs every answer over 399. Those the page explains by itself.
    page.on(
        "console",
        lambda m: (
            problems.append(m.text) if m.type == "error" and "status of 4" not in m.text else None
        ),
    )
    page.goto(url)
    page.wait_for_selector("html[data-ready]")
    yield page
    context.close()
    assert problems == []


def slide(page, name, value):
    page.locator(f"[name={name}]").evaluate(
        "(e, v) => { e.value = v; e.dispatchEvent(new Event('input', {bubbles: true})); }", value
    )


def test_run_watch_and_inspect(page):
    page.select_option("[name=preset]", "perfect")
    page.check("[name=method][value=n]")
    page.select_option("#speed", "1")
    page.click("#run")
    page.wait_for_selector("#verdict:not([hidden])", timeout=20_000)
    assert "Identical to the original" in page.inner_text("#verdict")
    assert page.inner_text("#pieces-text") == "91 of 91 pieces in place"
    # The picture was drawn from the bytes that arrived: its last pixel is not empty.
    alpha = "(c) => c.getContext('2d').getImageData(239, 149, 1, 1).data[3]"
    assert page.locator("#picture").evaluate(alpha) == 255

    page.click("#tab-log")
    page.fill("#log-search", "crosses data")
    page.locator(".log-row").first.click()
    page.wait_for_selector("#packet[open]")
    assert "DATA (3)" in page.inner_text("#packet-fields")
    assert page.inner_text("#packet-hex").startswith("0000  52 55 02 03")
    page.keyboard.press("Escape")


def test_player_controls(page):
    page.select_option("[name=preset]", "perfect")
    slide(page, "latency_ms", 4)  # so that each step changes the clock
    page.click("#run")
    page.wait_for_selector("#run.strong")
    page.click("#play")
    for _ in range(3):
        page.click("#step-back")
    page.wait_for_timeout(200)
    before = page.inner_text("#clock")
    page.click("#step-next")
    page.wait_for_timeout(200)
    assert page.inner_text("#clock") != before
    page.locator("#scrub").evaluate("(e) => { e.value = 0; e.dispatchEvent(new Event('input')); }")
    page.wait_for_timeout(200)
    assert page.inner_text("#clock").startswith("0.000 s")


def test_compare_leaves_tcp_out_when_packets_are_lost(page):
    slide(page, "latency_ms", 1)
    slide(page, "jitter_ms", 0)
    slide(page, "loss", 5)
    slide(page, "ack_loss", 0)
    page.click("nav >> text=Runs")
    page.click("#race")
    page.locator(".bars .track").nth(2).wait_for(timeout=30_000)
    assert "HTTP over TCP is not here" in page.inner_text("#compare")
    assert page.locator(".bars > div").count() == 3


def test_services(page):
    page.click("nav >> text=Services")
    page.click("text=Look up")
    page.wait_for_selector("#dns-result >> text=10.77.0.20")
    page.click("text=Look up")
    page.wait_for_selector("#dns-ladder >> text=Found in the cache")
    page.click("#dhcp-join")
    page.wait_for_selector("#dhcp-ladder >> text=Ack 10.77.0.100")
    page.click("#dhcp-ladder >> text=Offer 10.77.0.100")
    page.wait_for_selector("#packet[open] >> text=Magic cookie")
    page.keyboard.press("Escape")
    page.click("text=Release")
    page.wait_for_selector("#leases >> text=No client has an address")
    page.click("[aria-label='DHCP server']")
    page.wait_for_selector("[aria-label='DHCP server'][aria-checked=false]")
    page.click("#dhcp-join")
    page.wait_for_selector("#toast >> text=the DHCP server is stopped")
    page.click("[aria-label='DHCP server']")
    page.wait_for_selector("[aria-label='DHCP server'][aria-checked=true]")


def test_demo_can_be_walked_through(page):
    page.click("#demo-start")
    page.wait_for_selector("#caption >> text=A calm link")
    page.click("#demo-next")
    page.wait_for_selector("#caption >> text=Chosen losses")
    page.keyboard.press("Escape")
    page.wait_for_selector("#setup")
    assert page.locator("#caption").is_hidden()


@pytest.mark.parametrize("width", [390, 820, 1180])
def test_no_sideways_scrolling(browser, url, width):
    context = browser.new_context(viewport={"width": width, "height": 800})
    page = context.new_page()
    for view in ("lab", "runs", "services"):
        page.goto(f"{url}#{view}")
        page.wait_for_selector("html[data-ready]")
        assert page.evaluate("() => document.documentElement.scrollWidth") <= width
    context.close()
