"""分享页的离线测试（mock 掉 Supabase REST）。

运行：python3 tests/test_share_page.py   （需要已安装 flask / requests / python-dotenv）
"""
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.update(SUPABASE_URL='https://sb.test', SUPABASE_SERVICE_KEY='k')

from flask import Flask  # noqa: E402
import share_page as sp  # noqa: E402

app = Flask(__name__)
app.register_blueprint(sp.share_bp)
client = app.test_client()

XSS = '<script>alert(1)</script>'
ATTR = '"><img src=x onerror=alert(2)>'
CID = '11111111-2222-3333-4444-555555555555'


def carpool(**over):
    row = {
        'id': CID, 'user_id': 'u1', 'resort_id': 7,
        'departure_location': 'Vancouver', 'destination_location': None,
        'departure_date': '2026-12-20', 'departure_time': '07:30:00',
        'return_date': None, 'seats_total': 3, 'seats_available': 2,
        'price_per_seat': 30, 'currency': 'CAD',
        'status': 'open', 'is_reported': False,
    }
    row.update(over)
    return row


def accommodation(**over):
    row = {
        'id': CID, 'user_id': 'u1', 'resort_id': 7,
        'accommodation_type': 'hotel', 'accommodation_name': 'Pan Pacific',
        'check_in_date': '2026-12-20', 'check_out_date': '2026-12-23',
        'beds_total': 4, 'beds_available': 1,
        'price_per_bed': 80, 'currency': 'USD',
        'status': 'open', 'is_reported': False,
    }
    row.update(over)
    return row


def fake_supabase(tables, calls=None):
    def _get(table, select='*', filters=None):
        if calls is not None:
            calls.append((table, select, filters))
        return tables.get(table, [])
    return _get


def get(path, tables, calls=None):
    with mock.patch.object(sp, 'supabase_get', fake_supabase(tables, calls)):
        resp = client.get(path)
    return resp.status_code, resp.get_data(as_text=True)


BASE = {'resorts': [{'name': 'Whistler'}], 'user_profiles': [{'nickname': '小雪'}]}

# ---- 正常拼车页：内容完整、余座醒目、og:url 和分享出去的链接一致 ----
calls = []
code, html = get(f'/share/carpool/{CID}', {**BASE, 'carpool_posts': [carpool()]}, calls)
assert code == 200, code
assert '<div class="highlight">还剩 2 座</div>' in html
assert 'Vancouver → Whistler' in html and '2026年12月20日 07:30' in html
assert 'C$30/座' in html and '发布者: 小雪' in html
assert f'<meta property="og:url" content="https://api.steponsnow.com/share/carpool/{CID}">' in html
assert 'steponsnow.com/share/carpool' not in html.replace('api.steponsnow.com', '')
# 不查联系方式 / 车辆信息 / 备注
post_select = [c[1] for c in calls if c[0] == 'carpool_posts'][0]
for col in ('contact_value', 'car_info', 'notes', '*'):
    assert col not in post_select.split(','), col

# ---- XSS：用户填的每个文本字段都必须被转义 ----
code, html = get(
    f'/share/carpool/{CID}',
    {
        'resorts': [{'name': XSS}],
        'user_profiles': [{'nickname': XSS}],
        'carpool_posts': [carpool(departure_location=XSS, destination_location=ATTR,
                                  departure_time=XSS)],
    },
)
assert code == 200
assert '<script>alert(1)' not in html, 'unescaped <script> in carpool page'
assert '<img src=x' not in html, 'unescaped attribute breakout in carpool page'
assert '&lt;script&gt;alert(1)&lt;/script&gt;' in html
assert '&quot;&gt;&lt;img' in html

code, html = get(
    f'/share/accommodation/{CID}',
    {
        'resorts': [{'name': XSS}],
        'user_profiles': [{'nickname': ATTR}],
        'accommodation_posts': [accommodation(accommodation_name=XSS)],
    },
)
assert code == 200
assert '<script>alert(1)' not in html and '<img src=x' not in html
assert '&lt;script&gt;alert(1)&lt;/script&gt;' in html

code, html = get(
    '/share/news/42',
    {'resorts': [{'name': XSS}],
     'resort_news': [{'id': 42, 'resort_id': 7, 'title': XSS, 'content': XSS + ATTR}]},
)
assert code == 200
assert '<script>alert(1)' not in html and '<img src=x' not in html

# ---- 页面里唯一的 <script> 是我们自己的那一段 ----
assert html.count('<script>') == 1 and html.count('</script>') == 1

# ---- URL 里的 ID 不合法：直接 404，不查库、不回显 ----
calls = []
for bad in ("abc'%3Balert(1)%2F%2F", 'a%22%3E%3Cscript%3E', 'x' * 65, 'id.eq.1,or', 'abc', '123'):
    code, html = get(f'/share/carpool/{bad}', {**BASE, 'carpool_posts': [carpool()]}, calls)
    assert code == 404, (bad, code)
    assert 'alert(1)' not in html and '<script>' not in html
assert calls == [], calls

# ---- 被举报 / 已取消：中性的「已下线」页，不带任何帖子内容 ----
for over in ({'is_reported': True}, {'status': 'cancelled'}):
    for path, table, row in (
        (f'/share/carpool/{CID}', 'carpool_posts', carpool(**over)),
        (f'/share/accommodation/{CID}', 'accommodation_posts', accommodation(**over)),
    ):
        code, html = get(path, {**BASE, table: [row]})
        assert code == 410, (over, code)
        assert '该信息已下线' in html
        for leak in ('Vancouver', 'Pan Pacific', '小雪', 'Whistler', '举报', '取消'):
            assert leak not in html, (over, leak)

# ---- 不存在 ----
code, html = get(f'/share/carpool/{CID}', BASE)
assert code == 404 and '信息不存在' in html

# ---- 满员 / 床位 ----
code, html = get(f'/share/carpool/{CID}',
                 {**BASE, 'carpool_posts': [carpool(seats_available=0, status='full')]})
assert '<div class="highlight muted">已满员</div>' in html
code, html = get(f'/share/accommodation/{CID}', {**BASE, 'accommodation_posts': [accommodation()]})
assert code == 200 and '<div class="highlight">还剩 1 个床位</div>' in html
assert '$80/床位' in html and '酒店 - Pan Pacific' in html
assert f'content="https://api.steponsnow.com/share/accommodation/{CID}"' in html

# ---- 微信外链规范 ----
# 「在浏览器打开」提示默认隐藏，只在 openApp()（按钮点击）里显示；页面加载时没有自动逻辑
assert 'id="wechat-tip" class="wechat-tip" style="display: none;"' in html
assert 'DOMContentLoaded' not in html and 'window.onload' not in html
script = html[html.index('<script>'):html.index('</script>')]
assert script.count("tip.style.display = 'block'") == 1
assert script.index('function openApp()') < script.index("tip.style.display = 'block'")
assert 'onclick="openApp()"' in html
for banned in ('查看全文', '分享后', '分享解锁', '奖励', '红包', '在 App 中查看详情'):
    assert banned not in html, banned

# ---- 域名校验文件 ----
resp = client.get('/.well-known/apple-app-site-association')
assert resp.status_code == 200 and resp.is_json
assert '/share/carpool/*' in resp.get_json()['applinks']['details'][0]['paths']
assert client.get('/.well-known/assetlinks.json').status_code == 404  # 没配指纹时不提供
with mock.patch.object(sp, 'ANDROID_CERT_SHA256', 'AA:BB'):
    resp = client.get('/.well-known/assetlinks.json')
    assert resp.get_json()[0]['target']['sha256_cert_fingerprints'] == ['AA:BB']

print('share_page tests OK')
