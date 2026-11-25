const { chromium } = require('d:/코딩/R/.agents/skills/playwright-skill/node_modules/playwright');

(async () => {
    console.log('[TEST] Launching browser...');
    const browser = await chromium.launch({ headless: true });
    const page = await browser.newPage();

    page.on('console', msg => {
        console.log(`[PAGE ${msg.type()}] ${msg.text()}`);
    });
    page.on('pageerror', err => {
        console.log('[PAGE ERROR]', err);
    });

    console.log('[TEST] Navigating to http://127.0.0.1:8000/ ...');
    await page.goto('http://127.0.0.1:8000/', { waitUntil: 'networkidle' });
    await page.waitForTimeout(2000);

    const initialTicker = await page.$eval('#curTicker', el => el.textContent.trim());
    console.log('[TEST] Initial curTicker:', initialTicker);

    // Click specifically on the TER card
    console.log('[TEST] Clicking on TER card header...');
    const terCard = page.locator('.top-pick-card', { hasText: 'TER' });
    const tickerSpan = terCard.locator('span', { hasText: 'TER' });
    await tickerSpan.first().click();
    await page.waitForTimeout(3000);

    const curTicker = await page.$eval('#curTicker', el => el.textContent.trim());
    const curPrice = await page.$eval('#curPrice', el => el.textContent.trim());
    console.log(`[TEST] After clicking TER: curTicker = "${curTicker}", curPrice = "${curPrice}"`);

    // Verify chart container has rendered canvas
    const canvasCount = await page.$$eval('#chartContainer canvas', canvases => canvases.length);
    console.log(`[TEST] #chartContainer canvas count: ${canvasCount}`);

    // Check decoder card contents
    const decoderText = await page.$$eval('.decoder-card', cards => cards.map(c => c.textContent).join(' '));
    console.log(`[TEST] Decoder card snippet: ${decoderText.substring(0, 150)}...`);

    // Take screenshot for visual verification
    await page.screenshot({ path: 'd:/코딩/R/tools_and_tests/dashboard_ter_clicked.png', fullPage: true });
    console.log('[TEST] Screenshot saved to tools_and_tests/dashboard_ter_clicked.png');

    if (curTicker !== 'TER') {
        console.error('[FAIL] Expected curTicker to be TER, but got:', curTicker);
        process.exit(1);
    }
    if (curPrice.includes('FAIL') || curPrice.includes('TIMEOUT') || curPrice === '$0.00') {
        console.error('[FAIL] Price indicates chart load error:', curPrice);
        process.exit(1);
    }
    if (canvasCount === 0) {
        console.error('[FAIL] No canvas found in #chartContainer');
        process.exit(1);
    }

    console.log('[SUCCESS] TER chart loaded and rendered flawlessly in the UI!');
    await browser.close();
})();
