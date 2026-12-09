"""gesture automation via Playwright's pointer API.

Wraps Playwright's mouse operations with configurable parameters for
sustained pointer actions, movement paths, and click sequences.


import asyncio
import random


async def hold(page, selector: str, *, duration_ms: float = 500,
               move_steps: int = 5, entropy_seed: int = 0) -> None:
    """Press and hold on an element for ``duration_ms`` using Playwright's
    mouse API. Moves to the element, presses, waits, releases."""
    locator = page.locator(selector)
    box = await locator.bounding_box()
    if box is None:
        raise ValueError(f"Element {selector!r} not found or not visible.")
    cx = box["x"] + box["width"] / 2
    cy = box["y"] + box["height"] / 2
    rng = random.Random(entropy_seed)

    await page.mouse.move(cx, cy, steps=move_steps)
    await page.mouse.down()
    jitter_x = cx + rng.uniform(-1, 1)
    jitter_y = cy + rng.uniform(-1, 1)
    await page.mouse.move(jitter_x, jitter_y, steps=1)
    await asyncio.sleep(duration_ms / 1000)
    await page.mouse.up()


async def drag(page, from_selector: str, to_selector: str, *,
               steps: int = 10, hold_ms: float = 100) -> None:
    """Drag from one element to another."""
    source = page.locator(from_selector)
    target = page.locator(to_selector)
    sbox = await source.bounding_box()
    tbox = await target.bounding_box()
    if not sbox or not tbox:
        raise ValueError("Source or target element not found.")
    sx = sbox["x"] + sbox["width"] / 2
    sy = sbox["y"] + sbox["height"] / 2
    tx = tbox["x"] + tbox["width"] / 2
    ty = tbox["y"] + tbox["height"] / 2

    await page.mouse.move(sx, sy)
    await page.mouse.down()
    for i in range(1, steps + 1):
        t = i / steps
        await page.mouse.move(sx + (tx - sx) * t, sy + (ty - sy) * t)
        await asyncio.sleep(hold_ms / 1000 / steps)
    await page.mouse.up()


async def move_path(page, points: list, *, interval_ms: float = 16) -> None:
    """Move the mouse through a sequence of (x, y) points."""
    if not points:
        return
    await page.mouse.move(*points[0])
    for point in points[1:]:
        await page.mouse.move(*point)
        await asyncio.sleep(interval_ms / 1000)
