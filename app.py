"""
Myntra Mobile Image Scraper — FastAPI + Playwright
===================================================
Upload Style IDs (Excel/CSV/TXT), scrape mobile-only rich PDP images
from Myntra product pages, and export results to Excel.

⚠  Educational / personal-use only. Scraping may violate Myntra's ToS.
"""

from __future__ import annotations

import asyncio
import logging
import os
import traceback
import random
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
from fastapi import FastAPI, File, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from playwright.async_api import async_playwright

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------
app = FastAPI(title="Myntra Mobile Image Scraper")
templates = Jinja2Templates(directory="templates")

DOWNLOADS_DIR = Path("downloads")
DOWNLOADS_DIR.mkdir(exist_ok=True)

UPLOADS_DIR = Path("uploads")
UPLOADS_DIR.mkdir(exist_ok=True)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("myntra_image_scraper")

# ---------------------------------------------------------------------------
# Global scraper state
# ---------------------------------------------------------------------------
scraper_state: dict[str, Any] = {
    "running": False,
    "stop_event": asyncio.Event(),
    "logs": [],
    "products": [],
    "total_items": 0,
    "scraped_count": 0,
    "failed_count": 0,
    "output_file": None,
    "task": None,
}

MAX_CONCURRENCY = 5  # concurrent browser tabs

# ---------------------------------------------------------------------------
# JavaScript — extract images from expanded "View More" gallery only
# ---------------------------------------------------------------------------
VIEW_MORE_EXTRACT_JS = r"""
() => {
    const result = { images: [], found_view_more: false };
    const seen = new Set();

    // Get unique base filename from myntassets URL for dedup
    const getBaseFilename = (url) => {
        try {
            const match = url.match(/\/assets\/images\/(.+)$/);
            if (match) return match[1];
            return url.split('/').pop();
        } catch { return url; }
    };

    // Get highest-resolution URL from an <img> element's srcset
    const getBestImgUrl = (img) => {
        const srcset = img.getAttribute('srcset');
        if (srcset) {
            const entries = srcset.split(',').map(s => s.trim()).filter(Boolean);
            let bestUrl = '';
            let bestWidth = 0;
            for (const entry of entries) {
                const parts = entry.split(/\s+/);
                const url = parts[0];
                const width = parseInt((parts[1] || '0').replace('w', ''));
                if (width > bestWidth) {
                    bestWidth = width;
                    bestUrl = url;
                }
            }
            if (bestUrl) return bestUrl;
        }
        return img.getAttribute('src');
    };

    // Extract images from the expanded gallery (after clicking View More)
    // Look for images with /assets/images/ path - these are the gallery images
    document.querySelectorAll('picture').forEach(picture => {
        const img = picture.querySelector('img');
        if (!img) return;
        const src = img.getAttribute('src') || '';
        // Only grab myntassets images from /assets/images/ (expanded gallery content)
        if (src.includes('myntassets.com') && src.includes('/assets/images/')) {
            const url = getBestImgUrl(img) || src;
            const base = getBaseFilename(url);
            if (!seen.has(base)) {
                seen.add(base);
                result.images.push(url.trim());
            }
        }
    });

    // Also check standalone img elements
    document.querySelectorAll('img[src*="myntassets.com"][src*="/assets/images/"]').forEach(img => {
        const url = getBestImgUrl(img) || img.getAttribute('src');
        if (url) {
            const base = getBaseFilename(url);
            if (!seen.has(base)) {
                seen.add(base);
                result.images.push(url.trim());
            }
        }
    });

    return result;
}
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _log(msg: str) -> None:
    line = f"{_ts()} | {msg}"
    scraper_state["logs"].append(line)
    logger.info(msg)


def _read_style_ids(file_path: Path, filename: str) -> list[str]:
    """Read style IDs from uploaded file (Excel / CSV / TXT)."""
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""

    if ext in ("xlsx", "xls"):
        df = pd.read_excel(file_path)
    elif ext == "csv":
        df = pd.read_csv(file_path)
    elif ext == "txt":
        with open(file_path, "r") as f:
            lines = [line.strip() for line in f if line.strip()]
        all_ids: list[str] = []
        for line in lines:
            parts = re.split(r"[,\t;]+", line)
            all_ids.extend(p.strip() for p in parts if p.strip())
        return [
            sid.replace(".0", "")
            for sid in all_ids
            if sid and sid.lower() not in ("style id", "styleid", "style_id")
        ]
    else:
        raise ValueError(f"Unsupported file type: .{ext}")

    # Find the style-ID column (case-insensitive)
    style_col = None
    for col in df.columns:
        col_lower = str(col).lower().strip()
        if "style" in col_lower and "id" in col_lower:
            style_col = col
            break
    if style_col is None:
        for col in df.columns:
            if str(col).strip().lower() in ("id", "styleid", "style_id", "style id"):
                style_col = col
                break
    if style_col is None:
        style_col = df.columns[0]  # fallback to first column

    ids = df[style_col].dropna().astype(str).str.strip().tolist()
    return [sid.replace(".0", "") for sid in ids if sid and sid != "nan"]


# ---------------------------------------------------------------------------
# Core scraping
# ---------------------------------------------------------------------------

async def _scrape_one(
    context, style_id: str, semaphore: asyncio.Semaphore
) -> None:
    """Scrape images from 'View More' expanded gallery on Myntra mobile page.
    
    Only extracts images if 'View More' button exists and is clicked.
    If no 'View More' button is present, returns empty/blank.
    """
    state = scraper_state

    if state["stop_event"].is_set():
        return

    async with semaphore:
        if state["stop_event"].is_set():
            return

        await asyncio.sleep(random.uniform(0.3, 1.0))

        url = f"https://www.myntra.com/{style_id}"
        images: list[str] = []
        view_more_found = False

        for attempt in range(3):
            page = None
            try:
                page = await context.new_page()

                # Block heavy non-essential resources for speed
                await page.route(
                    "**/*.{woff,woff2,ttf,eot}",
                    lambda route: route.abort(),
                )
                await page.route("**/analytics**", lambda route: route.abort())
                await page.route("**/tracker**", lambda route: route.abort())

                resp = await page.goto(
                    url, wait_until="domcontentloaded", timeout=25000
                )
                if resp and resp.status == 200:
                    # Wait for JS to render the mobile PDP
                    await page.wait_for_timeout(random.randint(2000, 3000))

                    # Scroll down to make richPdp visible (lazy-loaded content)
                    await page.evaluate("window.scrollBy(0, 800)")
                    await page.wait_for_timeout(1000)
                    await page.evaluate("window.scrollBy(0, 600)")
                    await page.wait_for_timeout(1000)

                    # Look for "View More" button - ONLY scrape if it exists
                    try:
                        # Try multiple selectors for View More button
                        view_more = page.locator("text=View More").first
                        if await view_more.is_visible(timeout=3000):
                            view_more_found = True
                            _log(f"✓ Found 'View More' for {style_id}, clicking...")
                            await view_more.click()
                            
                            # Wait for expanded content to load
                            await page.wait_for_timeout(
                                random.randint(2000, 3500)
                            )
                            
                            # Scroll through expanded content to trigger lazy loads
                            for _ in range(5):
                                await page.evaluate("window.scrollBy(0, 600)")
                                await page.wait_for_timeout(500)
                            
                            # Now extract images from the expanded gallery
                            try:
                                gallery_data = await page.evaluate(VIEW_MORE_EXTRACT_JS)
                                images = gallery_data.get("images", [])
                            except Exception as e:
                                _log(f"⚠ JS extract failed for {style_id}: {e}")
                        else:
                            _log(f"⚠ No 'View More' button for {style_id} — skipping")
                    except Exception:
                        _log(f"⚠ No 'View More' button for {style_id} — skipping")

                    break  # success — exit retry loop

                http_status = resp.status if resp else "no response"
                _log(
                    f"⚠ HTTP {http_status} for {style_id} "
                    f"(attempt {attempt + 1})"
                )
                if resp and resp.status in (403, 429):
                    await asyncio.sleep(
                        random.uniform(3, 6) * (attempt + 1)
                    )
            except Exception as exc:
                _log(
                    f"⚠ Attempt {attempt + 1} error for {style_id}: {exc}"
                )
            finally:
                if page:
                    try:
                        await page.close()
                    except Exception:
                        pass
            await asyncio.sleep(random.uniform(1, 2))

        # Record results
        # If no View More button was found, images stays empty (blank)
        product: dict[str, Any] = {
            "style_id": style_id,
            "url": url,
            "status": "success" if images else ("no_view_more" if not view_more_found else "no_images"),
            "images": images,
        }

        if not images:
            state["failed_count"] += 1

        state["products"].append(product)
        state["scraped_count"] += 1
        count = state["scraped_count"]
        total = state["total_items"]

        if images:
            _log(f"→ [{count}/{total}] {style_id} | 📸 {len(images)} images")
        elif not view_more_found:
            _log(f"→ [{count}/{total}] {style_id} | (no View More button)")
        else:
            _log(f"→ [{count}/{total}] {style_id} | (no images in expanded gallery)")


async def scrape_task(style_ids: list[str]) -> None:
    """Main background scraping coroutine."""
    state = scraper_state
    state["running"] = True
    state["stop_event"].clear()
    state["logs"].clear()
    state["products"].clear()
    state["scraped_count"] = 0
    state["failed_count"] = 0
    state["total_items"] = len(style_ids)
    state["output_file"] = None

    _log(f"🔍 Starting scrape for {len(style_ids)} style IDs…")

    BATCH_SIZE = MAX_CONCURRENCY * 3
    CONTEXT_REFRESH_EVERY = 4
    total_batches = (len(style_ids) + BATCH_SIZE - 1) // BATCH_SIZE

    playwright_obj = None
    browser = None

    try:
        # Step 1: Start Playwright
        _log("⏳ Starting Playwright…")
        playwright_obj = await async_playwright().start()
        _log("✓ Playwright started")

        # Step 2: Launch browser
        _log("⏳ Launching Chromium (headed mode)…")
        browser = await playwright_obj.chromium.launch(
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-extensions",
                "--disable-background-networking",
                "--disable-http2",
            ],
        )
        _log("✓ Browser launched")

        async def _create_mobile_context():
            """Create a mobile browser context mimicking an iPhone."""
            ctx = await browser.new_context(
                viewport={"width": 390, "height": 844},
                device_scale_factor=2,
                is_mobile=True,
                has_touch=True,
                user_agent=(
                    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
                    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                    "Version/17.5 Mobile/15E148 Safari/604.1"
                ),
                locale="en-US",
                timezone_id="Asia/Kolkata",
                extra_http_headers={
                    "Accept": (
                        "text/html,application/xhtml+xml,application/xml;"
                        "q=0.9,*/*;q=0.8"
                    ),
                    "Accept-Language": "en-US,en;q=0.9",
                    "Accept-Encoding": "gzip, deflate, br",
                    "Sec-Fetch-Dest": "document",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Site": "none",
                },
            )
            await ctx.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', {
                    get: () => false
                });
                Object.defineProperty(navigator, 'maxTouchPoints', {
                    get: () => 5
                });
                Object.defineProperty(navigator, 'platform', {
                    get: () => 'iPhone'
                });
                window.ontouchstart = null;
            """)
            # Warm up — visit homepage to acquire cookies
            warm = await ctx.new_page()
            try:
                await warm.goto(
                    "https://www.myntra.com",
                    wait_until="domcontentloaded",
                    timeout=15000,
                )
                await warm.wait_for_timeout(1000)
            except Exception:
                pass
            finally:
                await warm.close()
            return ctx

        # Step 3: Create mobile context
        _log("⏳ Initializing mobile session…")
        context = await _create_mobile_context()
        _log("📱 Mobile session initialized")

        semaphore = asyncio.Semaphore(MAX_CONCURRENCY)

        for batch_num, batch_start in enumerate(
            range(0, len(style_ids), BATCH_SIZE), 1
        ):
            if state["stop_event"].is_set():
                break

            # Periodically refresh context to avoid detection
            if (
                batch_num > 1
                and (batch_num - 1) % CONTEXT_REFRESH_EVERY == 0
            ):
                try:
                    await context.close()
                except Exception:
                    pass
                context = await _create_mobile_context()
                _log("🔄 Browser context refreshed")

            batch = style_ids[batch_start : batch_start + BATCH_SIZE]
            _log(
                f"📦 Batch {batch_num}/{total_batches} — "
                f"{len(batch)} items"
            )

            tasks = [
                asyncio.create_task(
                    _scrape_one(context, sid, semaphore)
                )
                for sid in batch
            ]
            await asyncio.gather(*tasks)

            if batch_start + BATCH_SIZE < len(style_ids):
                await asyncio.sleep(0.5)

        try:
            await context.close()
        except Exception:
            pass

    except Exception as exc:
        tb = traceback.format_exc()
        _log(f"❌ Browser error: {type(exc).__name__}: {exc}")
        _log(f"📋 {tb}")
        logger.error(f"Browser error traceback:\n{tb}")

    finally:
        # Cleanup
        if browser:
            try:
                await browser.close()
            except Exception:
                pass
        if playwright_obj:
            try:
                await playwright_obj.stop()
            except Exception:
                pass

    # -----------------------------------------------------------------------
    # Save Excel — each image in a separate column
    # -----------------------------------------------------------------------
    if state["products"]:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = DOWNLOADS_DIR / f"myntra_images_{ts}.xlsx"

        max_images = max(
            (len(p.get("images", [])) for p in state["products"]),
            default=0,
        )

        rows: list[dict[str, Any]] = []
        for prod in state["products"]:
            row: dict[str, Any] = {
                "Style ID": prod["style_id"],
                "URL": prod["url"],
                "Status": prod["status"],
                "Image Count": len(prod.get("images", [])),
            }
            img_list = prod.get("images", [])
            for i in range(max_images):
                row[f"image_{i + 1}"] = (
                    img_list[i] if i < len(img_list) else ""
                )
            rows.append(row)

        df = pd.DataFrame(rows)
        df.to_excel(filename, index=False, engine="openpyxl")
        state["output_file"] = str(filename)
        _log(f"✅ Saved {len(state['products'])} products → {filename.name}")
        if state["failed_count"] > 0:
            _log(
                f"⚠ {state['failed_count']} style IDs had no images."
            )
    else:
        _log("⚠ No products scraped — nothing to save.")

    if state["stop_event"].is_set():
        _log("🛑 STOPPED by user.")
    else:
        _log("🏁 DONE")

    state["running"] = False


# ---------------------------------------------------------------------------
# FastAPI routes
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})


@app.post("/upload")
async def upload_and_start(file: UploadFile = File(...)):
    """Upload a file with Style IDs and start scraping."""
    if scraper_state["running"]:
        return {
            "status": "error",
            "message": "A scraping task is already running.",
        }

    fname = file.filename or ""
    ext = fname.lower().rsplit(".", 1)[-1] if "." in fname else ""
    if ext not in ("xlsx", "xls", "csv", "txt"):
        return {
            "status": "error",
            "message": "Please upload an .xlsx, .xls, .csv, or .txt file.",
        }

    # Save uploaded file
    save_path = UPLOADS_DIR / fname
    contents = await file.read()
    with open(save_path, "wb") as f:
        f.write(contents)

    # Parse style IDs
    try:
        style_ids = _read_style_ids(save_path, fname)
    except Exception as e:
        return {"status": "error", "message": f"Could not read file: {e}"}

    if not style_ids:
        return {
            "status": "error",
            "message": "No style IDs found in the uploaded file.",
        }

    # Launch background task
    loop = asyncio.get_event_loop()
    scraper_state["task"] = loop.create_task(scrape_task(style_ids))

    return {
        "status": "started",
        "message": f"Found {len(style_ids)} style IDs. Scraping started!",
        "total": len(style_ids),
    }


@app.post("/stop")
async def stop_scraping():
    if not scraper_state["running"]:
        return {"status": "info", "message": "No active task."}
    scraper_state["stop_event"].set()
    return {"status": "stopped", "message": "Stop signal sent."}


@app.get("/progress")
async def progress():
    """SSE endpoint streaming log lines."""

    async def event_generator():
        last_index = 0
        while True:
            logs = scraper_state["logs"]
            while last_index < len(logs):
                yield f"data: {logs[last_index]}\n\n"
                last_index += 1

            if not scraper_state["running"] and last_index >= len(logs):
                if scraper_state.get("output_file"):
                    yield "data: __FILE_READY__\n\n"
                yield "data: __END__\n\n"
                break

            await asyncio.sleep(0.4)

    return StreamingResponse(
        event_generator(), media_type="text/event-stream"
    )


@app.get("/download")
async def download():
    filepath = scraper_state.get("output_file")
    if not filepath or not os.path.isfile(filepath):
        return {
            "status": "error",
            "message": "No file available for download.",
        }
    return FileResponse(
        filepath,
        media_type=(
            "application/vnd.openxmlformats-officedocument"
            ".spreadsheetml.sheet"
        ),
        filename=os.path.basename(filepath),
    )


@app.get("/status")
async def status():
    return {
        "running": scraper_state["running"],
        "scraped": scraper_state["scraped_count"],
        "total": scraper_state["total_items"],
        "failed": scraper_state["failed_count"],
        "has_file": scraper_state.get("output_file") is not None,
    }


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8002))
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=False)
