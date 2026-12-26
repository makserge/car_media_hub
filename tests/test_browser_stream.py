"""The picture stream of the embedded browser: HiDPI viewers, repeated frames, slow links, very large windows."""
import asyncio
import base64

from car_media_hub import browser as br
from tests.test_browser_blank_viewer import SESSION, make


def jpeg(width: int, height: int, tag: int = 0) -> bytes:
    """The smallest thing with a readable JPEG size; ``tag`` makes the content differ."""
    sof = b"\xff\xc0\x00\x0b\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x01\x01\x11\x00"
    return b"\xff\xd8" + sof + bytes([tag]) + b"\xff\xd9"


def cast(browser, data: bytes) -> None:
    browser._on_event("Page.screencastFrame",
                      {"data": base64.b64encode(data).decode(), "sessionId": 1, "metadata": {"offsetTop": 0}}, SESSION)


def stop(browser) -> None:
    if browser._sharp_timer:
        browser._sharp_timer.cancel()


async def test_a_hidpi_page_shows_frames_in_css_pixels_and_a_repeated_frame_is_dropped(tmp_path):
    browser, calls, _ = make(tmp_path)
    viewer = br._Viewer()
    browser._viewers.add(viewer)
    browser._size = (390, 700, 2.0)
    cast(browser, jpeg(390, 700))
    assert viewer.frame == jpeg(390, 700)
    viewer.frame = None
    seq = browser._frame_seq
    cast(browser, jpeg(390, 700))  # the unchanged page again (a screenshot causes this)
    assert viewer.frame is None and browser._frame_seq == seq
    cast(browser, jpeg(390, 700, tag=1))
    assert viewer.frame == jpeg(390, 700, tag=1) and browser._frame_seq == seq + 1
    stop(browser)
    await asyncio.sleep(0.1)
    assert not any(m == "Page.captureScreenshot" for m, _ in calls)  # no moving frame was taken for a wrong one


async def test_pictures_wait_for_a_viewer_that_does_not_confirm_them():
    sent = []

    class Ws:
        async def send_str(self, text):
            sent.append(text)

        async def send_bytes(self, data):
            sent.append(data)

    viewer = br._Viewer()
    viewer.ack()  # the page says it confirms pictures
    pump = asyncio.ensure_future(br._pump(Ws(), viewer))
    try:
        for i in range(br.FRAMES_IN_FLIGHT + 2):
            viewer.push_frame(bytes([i]))
            await asyncio.sleep(0.01)
        assert sent == [bytes([i]) for i in range(br.FRAMES_IN_FLIGHT)]
        viewer.push_text("state")  # texts are never held back
        await asyncio.sleep(0.01)
        assert sent[-1] == "state"
        viewer.ack()
        await asyncio.sleep(0.01)
        assert sent[-1] == bytes([br.FRAMES_IN_FLIGHT + 1])  # only the newest one
    finally:
        pump.cancel()


async def test_a_very_large_window_gets_a_lower_pixel_ratio(tmp_path):
    browser, _, _ = make(tmp_path)
    await browser.resize(2560, 1440, 2.0)
    width, height, ratio = browser._size
    assert (width, height) == (2560, 1440) and 1.0 <= ratio < 2.0
    assert width * height * ratio * ratio <= br.MAX_DEVICE_PIXELS * 1.001
    await browser.resize(390, 700, 2.0)
    assert browser._size == (390, 700, 2.0)
