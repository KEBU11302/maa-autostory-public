"""0.9.46 browser acceptance for the Auto Jobs view; all APIs are intercepted."""
import copy
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'output/playwright'
URL = 'http://127.0.0.1:18930/'


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    fixture = json.loads((ROOT / 'runtime/web090-preview/dashboard.json').read_text('utf-8'))
    current = copy.deepcopy(fixture)
    current['state'].update(running=False, status={'state': 'idle'}, workflow={})
    config = {
        'schema': 1,
        'jobs': [
            {'type': 'Award', 'enabled': True},
            {'type': 'Infrast', 'enabled': True},
            {'type': 'Mall', 'enabled': True},
            {'type': 'Recruit', 'enabled': False, 'times': 4},
        ],
        'push': 'none',
    }
    current['state']['auto_jobs'] = {'config': config, 'result': {}}
    posts, errors, checks = [], [], []

    def check(name, condition):
        assert condition, name
        checks.append(name)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={'width': 1152, 'height': 768})
        context.add_init_script("window.AutoStoryConfig={baseUrl:'http://127.0.0.1:18930',token:'preview-token'};")
        page = context.new_page()
        page.on('pageerror', lambda error: errors.append(str(error)))

        def api(route):
            request = route.request
            url = request.url
            if '/api/health' in url:
                return route.fulfill(json={'application': 'MAA-AutoStory', 'version': '0.9.46', 'pid': 0})
            if url.endswith('/api/auto-jobs') and request.method == 'GET':
                return route.fulfill(json={'config': config, 'result': current['state'].get('auto_jobs', {}).get('result', {})})
            if request.method == 'POST':
                posts.append({'path': url.split('/api/')[1], 'data': request.post_data_json,
                              'token': request.headers.get('x-autostory-token')})
                if url.endswith('/api/auto-jobs'):
                    payload = request.post_data_json
                    return route.fulfill(json={'message': '自动作业设置已保存', 'config': payload})
                return route.fulfill(json={'message': '后台任务已启动', 'pid': 4242})
            if '/api/dashboard' in url:
                return route.fulfill(json={'state': current['state'], 'revision': 'auto-jobs-proof',
                                           'coverage': current.get('coverage')})
            if '/api/coverage' in url:
                return route.fulfill(json=current.get('coverage'))
            return route.fulfill(json=current['state'])

        context.route('**/api/**', api)
        context.route(URL, lambda route: route.fulfill(
            body=(ROOT / 'web/index.html').read_text('utf-8').replace('__TOKEN__', 'preview-token'),
            content_type='text/html'))
        page.goto(URL)
        page.wait_for_function('window.AutoStoryUI && window.AutoStoryUI.getCoverage()')
        page.locator('#navAutoJobs').click()
        page.wait_for_timeout(120)
        check('auto_view_visible', page.locator('#autoJobsView').is_visible())
        check('four_native_jobs', page.locator('#autoJobList .auto-job').count() == 4)
        check('safe_defaults', page.locator('#autoJobAward').is_checked() and
              page.locator('#autoJobInfrast').is_checked() and
              page.locator('#autoJobMall').is_checked() and not page.locator('#autoJobRecruit').is_checked())
        check('recruit_times_disabled_by_default', page.locator('#autoRecruitTimes').is_disabled())
        page.locator('#autoJobRecruit').check()
        page.locator('#autoRecruitTimes').fill('3')
        page.locator('#autoPushMode').select_option('smart')
        check('recruit_times_enabled_after_check', page.locator('#autoRecruitTimes').is_enabled())
        page.locator('#autoRunBtn').click()
        page.wait_for_function('window.AutoStoryUI && true')
        page.wait_for_timeout(180)
        check('save_then_start_two_posts', [item['path'] for item in posts] == ['auto-jobs', 'action'])
        saved = posts[0]['data']
        check('fixed_job_order', [item['type'] for item in saved['jobs']] == ['Award', 'Infrast', 'Mall', 'Recruit'])
        check('recruit_times_persisted', saved['jobs'][-1]['times'] == 3 and saved['jobs'][-1]['enabled'] is True)
        check('smart_push_persisted', saved['push'] == 'smart')
        check('action_payload', posts[1]['data'] == {'action': 'auto-jobs', 'chapter': 'ALL'})
        check('token_present', all(item['token'] == 'preview-token' for item in posts))
        result = {
            'schema': 1, 'run_id': 'auto-proof', 'state': 'done', 'push': 'smart',
            'started': '2026-11-19T09:00:00+08:00', 'finished': '2026-11-19T09:01:00+08:00',
            'completed': ['Award', 'Infrast', 'Mall', 'Recruit'],
            'jobs': [
                {'type': 'Award', 'label': '领取奖励', 'state': 'done'},
                {'type': 'Infrast', 'label': '基建换班', 'state': 'done'},
                {'type': 'Mall', 'label': '信用商店', 'state': 'done'},
                {'type': 'Recruit', 'label': '自动公招', 'state': 'done'},
            ],
        }
        current['state']['auto_jobs']['result'] = result
        current['state']['status'] = {'state': 'done', 'run_id': 'auto-proof', 'action': 'auto-jobs', 'chapter': 'ALL'}
        page.evaluate('AutoStoryUI.refresh()')
        page.wait_for_timeout(160)
        check('all_results_rendered', page.locator('#autoJobResults .auto-result').count() == 4)
        check('result_state_done', page.locator('#autoStatusText').inner_text() == '完成')
        check('completion_message_visible', '已完成 4 项' in page.locator('#autoStatusMessage').inner_text())
        page.screenshot(path=str(OUT / 'auto-jobs0946-desktop.png'))
        for width, height in ((1050, 720), (820, 680), (700, 640)):
            page.set_viewport_size({'width': width, 'height': height})
            page.wait_for_timeout(80)
            box = page.locator('#autoJobsView').bounding_box()
            check('layout_' + str(width), box is not None and box['width'] <= width and box['height'] > 0)
        page.screenshot(path=str(OUT / 'auto-jobs0946.png'), full_page=True)
        check('no_script_errors', not errors)
        browser.close()
    report = {'ok': True, 'passed': len(checks), 'checks': checks, 'errors': errors,
              'post_test_scope': 'Both POST requests were browser-intercepted; no worker or game action ran.'}
    (ROOT / 'runtime/auto-jobs0946-browser-audit.json').write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'ok': True, 'passed': len(checks), 'errors': errors}, ensure_ascii=False))


if __name__ == '__main__':
    main()
