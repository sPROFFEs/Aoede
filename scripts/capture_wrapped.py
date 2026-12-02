#!/usr/bin/env python3
"""Capture the loopback Wrapped fixture and check browser playback and export."""

import argparse
from pathlib import Path

from PIL import Image
from playwright.sync_api import expect, sync_playwright

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("output", type=Path)
out = parser.parse_args().output.resolve()
out.mkdir(parents=True, exist_ok=True)
base = "http://127.0.0.1:8765"
with sync_playwright() as pw:
    browser = pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
    ctx = browser.new_context(
        viewport={"width": 390, "height": 844},
        accept_downloads=True,
        record_video_dir=out,
        record_video_size={"width": 390, "height": 844},
    )
    errors = []
    page = ctx.new_page()
    page.add_init_script("""(() => {
        const AudioElement = window.Audio;
        window.wrappedAudios = [];
        window.Audio = function (...args) {
            const audio = new AudioElement(...args);
            window.wrappedAudios.push(audio);
            return audio;
        };
    })()""")
    page.on("pageerror", lambda error: errors.append(str(error)))
    ctx.route(lambda url: not url.startswith(base), lambda route: route.abort())
    page.goto(base + "/wrapped/story/2026")
    stage = page.locator("#story-stage")
    page.locator(".story-slide").wait_for()
    page.wait_for_timeout(1450)
    for i in range(10):
        article = page.locator(f'article[data-slide="{i}"]')
        expect(article).to_be_visible()
        page.wait_for_timeout(4100 if i == 5 else 2350 if i in (1, 2) else 1250)
        assert article.evaluate("(element) => element.scrollWidth <= element.clientWidth + 2"), i
        if i == 2:
            page.wait_for_function("""() => wrappedAudios.some(a =>
              a.src.endsWith('/api/stream/1') && !a.paused && a.currentTime > .1 && a.volume > 0)""")
            page.locator("#story-pause").click()
            assert page.evaluate("wrappedAudios.every(a => a.paused)")
            page.locator("#story-pause").click()
        if i == 5:
            expect(page.locator(".story-race-row").first).to_be_visible()
        page.screenshot(path=out / f"{i + 1:02}.png")
        if i < 9:
            page.locator("#story-next").click()
    for id_, height in [("portrait", 1920), ("square", 1080)]:
        with page.expect_download() as downloaded:
            page.locator("#story-share-" + id_).click()
        file = out / (id_ + ".png")
        downloaded.value.save_as(file)
        with Image.open(file) as bitmap:
            assert bitmap.size == (1080, height)
    page.locator("#story-prev").click()
    page.locator("#story-pause").click()
    page.reload()
    expect(page.locator('article[data-slide="8"]')).to_be_visible()
    expect(page.locator("#story-pause")).to_have_attribute("aria-label", "Play story")
    page.locator("#story-pause").click()
    x = stage.bounding_box()["width"] - 10
    page.mouse.move(x, 270)
    page.mouse.down()
    page.wait_for_timeout(600)
    expect(page.locator("#story-pause")).to_have_attribute("aria-label", "Play story")
    page.mouse.up()
    expect(page.locator('article[data-slide="8"]')).to_be_visible()
    page.mouse.click(x, 270)
    expect(page.locator('article[data-slide="9"]')).to_be_visible()
    assert errors == [], errors
    video = page.video
    ctx.close()
    video.save_as(out / "navigation.webm")
    Path(video.path()).unlink()
    small = browser.new_context(viewport={"width": 320, "height": 568}, reduced_motion="reduce")
    page = small.new_page()
    page.goto(base + "/wrapped/story/2026")
    for i in range(10):
        article = page.locator(f'article[data-slide="{i}"]')
        expect(article).to_be_visible()
        assert article.evaluate("(el) => el.scrollWidth <= el.clientWidth + 2"), i
        if i < 9:
            page.get_by_role("button", name="Next slide").click()
    desktop = browser.new_context(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    page = desktop.new_page()
    page.goto(base + "/wrapped/story/2026")
    for i in range(10):
        article = page.locator(f'article[data-slide="{i}"]')
        expect(article).to_be_visible()
        assert article.evaluate("(el) => el.scrollWidth <= el.clientWidth + 2"), i
        page.screenshot(path=out / f"desktop-{i + 1:02}.png")
        if i < 9:
            page.get_by_role("button", name="Next slide").click()
    print("Three viewport sizes, ten scenes, preview audio, resume, edge gestures, and both PNG sizes passed")
