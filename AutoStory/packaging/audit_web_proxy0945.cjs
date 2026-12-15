const fs = require('fs');
const path = require('path');
const { chromium } = require('playwright');

const ROOT = path.resolve(__dirname, '..');
const OUT = path.join(ROOT, 'output', 'playwright', 'proxy0945');
const URL = 'http://127.0.0.1:18945/';

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const fixture = JSON.parse(fs.readFileSync(path.join(ROOT, 'runtime', 'web090-preview', 'dashboard.json'), 'utf8'));
  const state = JSON.parse(JSON.stringify(fixture));
  state.state = Object.assign({}, state.state, { running: false, status: { state: 'idle' }, workflow: {} });
  const rows = state.coverage.rows;
  const normal = rows.find(row => row.state === 'cleared' && row.mode === 'normal');
  const raid = rows.find(row => row.state === 'cleared' && row.mode !== 'normal');
  if (!normal || !raid) throw new Error('fixture needs cleared normal and non-normal rows');
  const posts = [];
  const errors = [];
  const checks = [];
  const check = (name, value) => { if (!value) throw new Error(name); checks.push(name); };
  const browser = await chromium.launch({ headless: true });
  try {
    const context = await browser.newContext({ viewport: { width: 1180, height: 780 } });
    const page = await context.newPage();
    page.on('pageerror', error => errors.push(String(error)));
    await context.route('**/api/**', async route => {
      const request = route.request();
      if (request.method() === 'POST') {
        posts.push(request.postDataJSON());
        return route.fulfill({ json: { message: '代理作战请求已接收（隔离测试）' } });
      }
      if (request.url().includes('/api/health')) {
        return route.fulfill({ json: { version: '0.9.45', application: 'MAA-AutoStory', pid: 0 } });
      }
      return route.fulfill({ json: state });
    });
    await context.route(URL, route => route.fulfill({
      body: fs.readFileSync(path.join(ROOT, 'web', 'index.html'), 'utf8').replace('__TOKEN__', 'proxy0945-token'),
      contentType: 'text/html'
    }));
    await page.goto(URL);
    await page.waitForFunction(() => window.AutoStoryUI && AutoStoryUI.getCoverage());
    await page.evaluate(code => { AutoStoryUI.resetFilters(); AutoStoryUI.setQuery(code); }, normal.code);
    await page.evaluate(({code: wanted}) => { const row = AutoStoryUI.getVisibleRows().find(item => item.code === wanted && item.mode === 'normal'); AutoStoryUI.selectRow(row.key); }, normal);
    await page.waitForTimeout(80);
    check('cleared_normal_enables_proxy', !(await page.locator('#proxyFightBtn').isDisabled()));
    const help = await page.locator('#proxyHelp').innerText();
    check('proxy_explains_limits', help.includes('不吃药') && help.includes('不碎石'));
    await page.locator('#proxyTimes').fill('3');
    await page.screenshot({ path: path.join(OUT, 'proxy-control-enabled.png'), fullPage: true });
    const before = posts.length;
    await page.locator('#proxyFightBtn').click();
    await page.waitForTimeout(100);
    check('proxy_posts_exact_request', posts.length === before + 1 && JSON.stringify(posts.at(-1)) === JSON.stringify({ action: 'fight', chapter: normal.code, mode: 'normal', times: 3 }));
    await page.evaluate(code => AutoStoryUI.setQuery(code), raid.code);
    await page.evaluate(({code: wanted, mode: wantedMode}) => { const row = AutoStoryUI.getVisibleRows().find(item => item.code === wanted && item.mode === wantedMode); AutoStoryUI.selectRow(row.key); }, raid);
    await page.waitForTimeout(80);
    check('non_normal_proxy_disabled', await page.locator('#proxyFightBtn').isDisabled());
    check('non_normal_reason_visible', (await page.locator('#proxyHelp').innerText()).includes('普通难度'));
    await page.evaluate(() => AutoStoryUI.setQuery('no-cleared-normal-stage-zzzz'));
    await page.waitForTimeout(100);
    check('no_selection_disables_proxy', await page.locator('#proxyFightBtn').isDisabled());
    check('no_script_errors', errors.length === 0);
    await page.screenshot({ path: path.join(OUT, 'proxy-control.png'), fullPage: true });
  } finally {
    await browser.close();
  }
  const report = { ok: true, passed: checks.length, checks, errors, post_scope: 'intercepted only' };
  fs.writeFileSync(path.join(ROOT, 'runtime', 'web-proxy0945-audit.json'), JSON.stringify(report, null, 2), 'utf8');
  process.stdout.write(JSON.stringify({ ok: true, passed: checks.length, errors }) + '\n');
})().catch(error => { console.error(error); process.exit(1); });
