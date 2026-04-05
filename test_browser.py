import asyncio
from playwright.async_api import async_playwright
import traceback

RICH_PDP_EXTRACT_JS = r"""
() => {
    const result = { images: [], found_rich_pdp: false };
    const seen = new Set();

    const getBaseFilename = (url) => {
        try {
            const match = url.match(/\/assets\/images\/(.+)$/);
            if (match) return match[1];
            return url.split('/').pop();
        } catch { return url; }
    };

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

    const addImageFromPicture = (picture) => {
        const img = picture.querySelector('img');
        let url = null;
        if (img) {
            url = getBestImgUrl(img);
        }
        if (!url) {
            const source = picture.querySelector('source');
            if (source) url = source.getAttribute('srcset');
        }
        if (url && url.includes('myntassets.com')) {
            const base = getBaseFilename(url);
            if (!seen.has(base)) {
                seen.add(base);
                result.images.push(url.trim());
            }
        }
    };

    const richPdp = document.querySelector('[aria-label="richPdp"]');
    if (richPdp) {
        result.found_rich_pdp = true;
        richPdp.querySelectorAll('picture').forEach(addImageFromPicture);
        richPdp.querySelectorAll('img[src*="myntassets.com"]').forEach(img => {
            const url = getBestImgUrl(img) || img.getAttribute('src');
            if (url) {
                const base = getBaseFilename(url);
                if (!seen.has(base)) {
                    seen.add(base);
                    result.images.push(url.trim());
                }
            }
        });
    }

    document.querySelectorAll('picture').forEach(picture => {
        const img = picture.querySelector('img');
        if (!img) return;
        const src = img.getAttribute('src') || '';
        if (src.includes('myntassets.com') && src.includes('/assets/images/')) {
            const url = getBestImgUrl(img) || src;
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

async def test():
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=False,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-http2",
                ]
            )
            print("Browser launched")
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
            )
            await ctx.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', { get: () => false });"
            )

            # Visit homepage first
            page = await ctx.new_page()
            await page.goto("https://www.myntra.com", wait_until="domcontentloaded", timeout=20000)
            await page.wait_for_timeout(1500)
            print("Homepage loaded")

            # Navigate to product
            resp = await page.goto("https://www.myntra.com/15637646", wait_until="domcontentloaded", timeout=30000)
            print(f"Product page status: {resp.status}")
            await page.wait_for_timeout(3000)

            # Scroll down to richPdp
            await page.evaluate("window.scrollBy(0, 800)")
            await page.wait_for_timeout(1000)
            await page.evaluate("window.scrollBy(0, 600)")
            await page.wait_for_timeout(1000)

            # Try clicking View More
            try:
                view_more = page.locator('[aria-label="richPdp"]').locator("text=View More").first
                if await view_more.is_visible(timeout=3000):
                    print("Found 'View More' — clicking...")
                    await view_more.click()
                    await page.wait_for_timeout(3000)
                    # Scroll to load lazy images
                    for _ in range(5):
                        await page.evaluate("window.scrollBy(0, 600)")
                        await page.wait_for_timeout(500)
                    print("View More expanded")
                else:
                    print("View More not visible")
            except Exception as e:
                print(f"View More click error: {e}")

            # Extract images
            gallery_data = await page.evaluate(RICH_PDP_EXTRACT_JS)
            print(f"\nFound richPdp: {gallery_data['found_rich_pdp']}")
            print(f"Image count: {len(gallery_data['images'])}")
            for i, url in enumerate(gallery_data["images"]):
                print(f"  Image {i+1}: {url[:100]}...")

            await page.close()
            await ctx.close()
            await browser.close()
            print("\nDone!")
    except Exception as e:
        print(f"ERROR: {e}")
        traceback.print_exc()

asyncio.run(test())
