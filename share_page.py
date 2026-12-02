"""
分享页面渲染服务
用于微信等社交平台分享时显示预览卡片

页面会：
1. 返回带有 Open Graph 标签的 HTML（微信爬虫抓取预览用）
2. 不登录、不装 App 也能看完整内容
3. 用户点「打开逐风 App」按钮后才尝试唤起 App / 提示在浏览器打开

安全 / 合规约定（改这个文件时请保持）：
- 所有来自数据库或 URL 的文字，进 HTML 之前一律走 _e()（html.escape）；
  进 <script> 的值一律走 _js()。不要直接用 f-string 拼用户内容。
- 帖子被举报隐藏（is_reported）或已取消（cancelled）时不展示内容，返回「该信息已下线」。
- 不查询、不展示联系方式（contact_value）和车辆信息（car_info）。
- 微信外链规范：不强制「打开 App 看全文」、不做分享解锁 / 分享奖励；
  「在浏览器打开」的提示只能在用户点了打开 App 按钮之后出现。
"""

import os
import re
import json
import requests
from datetime import datetime
from html import escape
from flask import Blueprint, Response, jsonify
from dotenv import load_dotenv

load_dotenv()

# 创建 Blueprint
share_bp = Blueprint('share', __name__)

# Supabase 配置
SUPABASE_URL = os.getenv('SUPABASE_URL')
SUPABASE_SERVICE_KEY = os.getenv('SUPABASE_SERVICE_KEY')

# App 下载链接
APP_STORE_URL = "https://apps.apple.com/app/%E9%80%90%E9%A3%8E/id6754859759"
PLAY_STORE_URL = "https://play.google.com/store/apps/details?id=com.snowresort.snow_resort_app"
LOGO_URL = "https://steponsnow.com/assets/logo-1024x1024.jpg"

# 分享页对外的地址前缀。必须和 App 里 ShareService._shareBaseUrl 的域名一致，
# 这样 og:url、二维码、分享出去的链接是同一个地址。
SHARE_BASE_URL = os.getenv('SHARE_BASE_URL', 'https://api.steponsnow.com').rstrip('/')

# Universal Links / App Links
IOS_APP_ID = "9W97UAQQ82.com.steponsnow.snowapp"
ANDROID_PACKAGE = "com.snowresort.snow_resort_app"
# Android 发布签名证书的 SHA-256 指纹（逗号分隔可填多个）。没配置时不提供 assetlinks.json。
ANDROID_CERT_SHA256 = os.getenv('ANDROID_CERT_SHA256', '')

# 帖子 / 新闻 ID 只允许这些字符（UUID、数字 ID 都满足）。
# ID 来自 URL，会进 PostgREST 过滤条件、og:url 和页面脚本，先在入口卡死。
_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
# 拼车 / 拼房的 id 是 uuid：不是 uuid 的直接 404（否则 PostgREST 回 400，页面变成 500）
_UUID_RE = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')

# 分享页用到的列（刻意不含 contact_value / car_info / notes）
CARPOOL_COLUMNS = (
    'id,user_id,resort_id,departure_location,destination_location,'
    'departure_date,departure_time,return_date,seats_total,seats_available,'
    'price_per_seat,currency,status,is_reported'
)
ACCOMMODATION_COLUMNS = (
    'id,user_id,resort_id,accommodation_type,accommodation_name,'
    'check_in_date,check_out_date,beds_total,beds_available,'
    'price_per_bed,currency,status,is_reported'
)


def _e(value) -> str:
    """HTML 转义（正文和属性值都适用）。None → 空字符串。"""
    if value is None:
        return ''
    return escape(str(value), quote=True)


def _js(value) -> str:
    """把字符串变成可以安全放进 <script> 的 JS 字面量（带引号）。"""
    return (
        json.dumps('' if value is None else str(value))
        .replace('<', '\\u003c')
        .replace('>', '\\u003e')
        .replace('&', '\\u0026')
        .replace('\u2028', '\\u2028')
        .replace('\u2029', '\\u2029')
    )


def is_valid_id(item_id: str) -> bool:
    return bool(item_id) and bool(_ID_RE.match(item_id))


def is_valid_uuid(item_id: str) -> bool:
    return bool(item_id) and bool(_UUID_RE.match(item_id))


def _cn_date(d) -> str:
    """拼车 / 拼房日期：带年份，例如 2026年12月6日"""
    return f'{d.year}年{d.month}月{d.day}日'


def is_offline(post: dict) -> bool:
    """帖子是否不该再对外展示：被举报隐藏，或发布者已取消。"""
    return bool(post.get('is_reported')) or post.get('status') == 'cancelled'


def _html_response(html: str, status: int = 200) -> Response:
    return Response(html, status=status, mimetype='text/html; charset=utf-8')


def supabase_get(table: str, select: str = "*", filters: dict = None):
    """
    调用 Supabase REST API 查询数据
    
    Args:
        table: 表名
        select: 选择字段（支持关联查询）
        filters: 过滤条件，如 {"id": "eq.123"}
    
    Returns:
        查询结果列表
    """
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        raise Exception("Supabase 配置缺失")
    
    url = f"{SUPABASE_URL}/rest/v1/{table}"
    headers = {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
    }
    params = {"select": select}
    
    if filters:
        params.update(filters)
    
    response = requests.get(url, headers=headers, params=params, timeout=10)
    
    # 只记状态码，不打印响应内容（里面是用户数据）
    print(f"📡 Supabase GET {table}: {response.status_code}")
    
    response.raise_for_status()
    return response.json()


def _lookup_resort_name(resort_id) -> str:
    if not resort_id:
        return "雪场"
    resorts = supabase_get(
        table='resorts',
        select='name',
        filters={'id': f"eq.{resort_id}"}
    )
    if resorts:
        return resorts[0].get('name') or '雪场'
    return "雪场"


def _lookup_nickname(user_id):
    """发布者昵称；查不到返回 None（不影响页面）。"""
    if not user_id:
        return None
    try:
        users = supabase_get(
            table='user_profiles',
            select='nickname',
            filters={'user_id': f'eq.{user_id}'}
        )
        if users and users[0].get('nickname'):
            return users[0]['nickname']
    except Exception as e:
        print(f"⚠️ 获取用户信息失败: {e}")
    return None


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _price_text(price, currency) -> str:
    """'$30' / 'C$30'；没有价格返回空串。"""
    try:
        amount = float(price)
    except (TypeError, ValueError):
        return ''
    if amount <= 0:
        return ''
    symbol = 'C$' if currency == 'CAD' else '$'
    return f"{symbol}{int(amount)}"


def render_share_page(
    page_type: str,
    item_id: str,
    title: str,
    description: str,
    detail_lines: list,
    status_text: str = None,
    status_color: str = "#10B981",
    type_label: str = None,
    highlight_text: str = None,
    highlight_muted: bool = False,
    footnote: str = None,
) -> str:
    """
    渲染分享页面 HTML
    
    Args:
        page_type: 'carpool' / 'accommodation' / 'news'
        item_id: 帖子 ID
        title: 页面标题（用于 OG 标签）
        description: 页面描述（用于 OG 标签）
        detail_lines: 详情行列表，每行是 (icon, text) 元组
        status_text: 状态文本（如"招募中"）
        status_color: 状态颜色
        type_label: 可选，覆盖左上角类型标签（如新闻页传雪场名，不传则用默认）
        highlight_text: 可选，卡片里最醒目的一行（如"还剩 2 座"）
        highlight_muted: highlight 用灰色（已满 / 已结束）
        footnote: 可选，卡片底部的小字说明

    所有文字参数传【原始文本】即可，这里统一转义；不要传拼好的 HTML。
    """
    
    # 构建 Deep Link
    app_scheme_url = f"steponsnow://{page_type}/{item_id}"
    page_url = f"{SHARE_BASE_URL}/share/{page_type}/{item_id}"

    # 下面进模板的值全部先转义
    title = _e(title)
    description = _e(description)
    page_url = _e(page_url)
    if status_color not in ("#10B981", "#6B7280", "#EF4444"):
        status_color = "#6B7280"
    
    # 构建详情 HTML（新闻类型第一行加 content-title 样式）
    detail_html = ""
    for i, (icon, text) in enumerate(detail_lines):
        row_class = " info-row-title" if (page_type == "news" and i == 0) else ""
        detail_html += f'''
            <div class="info-row{row_class}">
                <span class="info-icon">{_e(icon)}</span>
                <span>{_e(text)}</span>
            </div>
        '''
    
    # 状态标签 HTML
    status_html = ""
    if status_text:
        status_html = f'''
            <div class="status-badge" style="background: {status_color}20; color: {status_color};">
                {_e(status_text)}
            </div>
        '''

    highlight_html = ""
    if highlight_text:
        muted_class = " muted" if highlight_muted else ""
        highlight_html = f'<div class="highlight{muted_class}">{_e(highlight_text)}</div>'

    footnote_html = f'<div class="footnote">{_e(footnote)}</div>' if footnote else ""
    
    type_map = {"carpool": "拼车信息", "accommodation": "拼房信息", "news": "雪场新闻"}
    type_text = type_label if type_label is not None else type_map.get(page_type, "详情")
    content_type_html = f'<div class="content-type"><span>{_e(type_text)}</span></div>' if type_text else ''

    html = f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <title>{title} - 逐风</title>
    <meta name="description" content="{description}">
    
    <!-- Open Graph / 微信分享 -->
    <meta property="og:type" content="website">
    <meta property="og:url" content="{page_url}">
    <meta property="og:title" content="{title}">
    <meta property="og:description" content="{description}">
    <meta property="og:image" content="{LOGO_URL}">
    <meta property="og:site_name" content="逐风 Step On">
    
    <!-- Twitter -->
    <meta property="twitter:card" content="summary">
    <meta property="twitter:url" content="{page_url}">
    <meta property="twitter:title" content="{title}">
    <meta property="twitter:description" content="{description}">
    <meta property="twitter:image" content="{LOGO_URL}">
    
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', sans-serif;
            background: linear-gradient(135deg, #1a1f2e 0%, #0f1419 100%);
            min-height: 100vh;
            display: flex;
            flex-direction: column;
            align-items: center;
            padding: 20px;
            color: white;
        }}
        
        .container {{
            max-width: 420px;
            width: 100%;
        }}
        
        .header {{
            text-align: center;
            padding: 20px 0;
        }}
        
        .logo {{
            width: 72px;
            height: 72px;
            border-radius: 16px;
            margin-bottom: 12px;
            box-shadow: 0 8px 32px rgba(139, 92, 246, 0.3);
        }}
        
        .app-name {{
            font-size: 22px;
            font-weight: 700;
            color: rgba(255,255,255,0.95);
            margin-bottom: 4px;
        }}
        
        .app-subtitle {{
            font-size: 13px;
            color: rgba(255,255,255,0.6);
            font-weight: 400;
        }}
        
        .card {{
            background: rgba(42, 49, 66, 0.95);
            border-radius: 20px;
            padding: 24px;
            margin: 16px 0;
            backdrop-filter: blur(10px);
            border: 1px solid rgba(255, 255, 255, 0.1);
        }}
        
        .content-type {{
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 6px 12px;
            background: rgba(139, 92, 246, 0.2);
            color: #8B5CF6;
            border-radius: 20px;
            font-size: 13px;
            margin-bottom: 16px;
        }}
        
        .status-badge {{
            display: inline-block;
            padding: 4px 10px;
            border-radius: 12px;
            font-size: 12px;
            font-weight: 600;
            margin-left: 8px;
        }}
        
        .content-title {{
            font-size: 20px;
            font-weight: 700;
            margin-bottom: 20px;
            line-height: 1.4;
        }}
        
        .highlight {{
            font-size: 28px;
            font-weight: 800;
            color: #10B981;
            background: rgba(16, 185, 129, 0.12);
            border-radius: 12px;
            padding: 14px 16px;
            margin-bottom: 14px;
            text-align: center;
        }}

        .highlight.muted {{
            color: #9CA3AF;
            background: rgba(156, 163, 175, 0.12);
        }}

        .footnote {{
            margin-top: 14px;
            font-size: 13px;
            color: rgba(255, 255, 255, 0.55);
            text-align: center;
            line-height: 1.5;
        }}

        .content-info {{
            background: rgba(0, 0, 0, 0.2);
            border-radius: 12px;
            padding: 16px;
        }}
        
        .info-row {{
            display: flex;
            align-items: flex-start;
            gap: 12px;
            margin-bottom: 14px;
            color: rgba(255, 255, 255, 0.85);
            font-size: 15px;
            line-height: 1.5;
        }}
        
        .info-row:last-child {{ margin-bottom: 0; }}
        .info-row.info-row-title {{ font-size: 18px; font-weight: 700; color: rgba(255,255,255,0.95); margin-bottom: 12px; }}
        
        .info-icon {{
            font-size: 16px;
            flex-shrink: 0;
            width: 0px;
            text-align: center;
            display: none;
        }}
        
        .open-app-btn {{
            width: 100%;
            padding: 16px;
            background: linear-gradient(135deg, #8B5CF6, #6366F1);
            color: white;
            border: none;
            border-radius: 12px;
            font-size: 17px;
            font-weight: 600;
            cursor: pointer;
            margin-top: 20px;
            transition: all 0.3s ease;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 8px;
            text-decoration: none;
            box-sizing: border-box;
        }}
        
        .open-app-btn:active {{
            transform: scale(0.98);
        }}
        
        .open-app-btn:visited {{
            color: white;
        }}
        
        .download-section {{
            margin-top: 24px;
            text-align: center;
        }}
        
        .download-title {{
            font-size: 14px;
            color: rgba(255,255,255,0.6);
            margin-bottom: 16px;
        }}
        
        .download-buttons {{
            display: flex;
            gap: 12px;
            justify-content: center;
        }}
        
        .download-btn {{
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 8px;
            padding: 12px 20px;
            border-radius: 10px;
            text-decoration: none;
            font-size: 14px;
            font-weight: 500;
            transition: all 0.3s ease;
            flex: 1;
            max-width: 160px;
        }}
        
        .download-btn img {{
            width: 20px;
            height: 20px;
        }}
        
        .download-btn.ios {{
            background: rgba(255,255,255,0.1);
            color: white;
            border: 1px solid rgba(255,255,255,0.2);
        }}
        
        .download-btn.android {{
            background: rgba(16, 185, 129, 0.15);
            color: #10B981;
            border: 1px solid rgba(16, 185, 129, 0.3);
        }}
        
        .footer {{
            margin-top: 32px;
            text-align: center;
            color: rgba(255, 255, 255, 0.4);
            font-size: 12px;
        }}
        
        .wechat-tip {{
            background: rgba(255, 159, 10, 0.1);
            border: 1px solid rgba(255, 159, 10, 0.3);
            border-radius: 12px;
            padding: 12px;
            margin-top: 16px;
            color: rgba(255, 159, 10, 0.9);
            font-size: 14px;
            text-align: center;
            line-height: 1.6;
        }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <img src="{LOGO_URL}" alt="逐风" class="logo">
            <div class="app-name">逐风</div>
            <div class="app-subtitle">北美滑雪人的必备app</div>
        </div>
        
        <div class="card">
            <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 16px;">
                {content_type_html}
                {status_html}
            </div>
            
            {highlight_html}

            <div class="content-info">
                {detail_html}
            </div>

            {footnote_html}
            
            <a href="javascript:void(0)" class="open-app-btn" id="open-app-btn" onclick="openApp()">
                <span>打开逐风 App</span>
            </a>
        </div>
        
        <!-- 微信里不能直接唤起 App：只有用户点了上面的按钮之后才显示这段提示 -->
        <div id="wechat-tip" class="wechat-tip" style="display: none;">
            微信里无法直接打开 App<br>
            请点击右上角 <strong>···</strong>，选择 <strong>"在浏览器中打开"</strong>
        </div>
        
        <div class="download-section">
            <div class="download-title">还没有安装？立即下载逐风 App</div>
            <div class="download-buttons">
                <a href="{APP_STORE_URL}" class="download-btn ios" id="ios-download">
                    <img src="https://developer.apple.com/assets/elements/icons/app-store/app-store-128x128.png" alt="App Store">
                    <span>App Store</span>
                </a>
                <a href="{PLAY_STORE_URL}" class="download-btn android" id="android-download">
                    <img src="https://www.gstatic.com/android/market_images/web/play_prism_hlock_2x.png" alt="Google Play" style="height: 20px; width: auto;">
                </a>
            </div>
        </div>
        
        <div class="footer">
            © 2025 逐风 Step On. All rights reserved.
        </div>
    </div>
    
    <script>
        var appSchemeUrl = {_js(app_scheme_url)};
        var isIOS = /iPad|iPhone|iPod/.test(navigator.userAgent);
        var appStoreUrl = {_js(APP_STORE_URL)};
        var playStoreUrl = {_js(PLAY_STORE_URL)};

        function isWeChat() {{
            return navigator.userAgent.toLowerCase().indexOf('micromessenger') !== -1;
        }}

        // 只在用户点击按钮时调用；页面加载时不做任何自动跳转
        function openApp() {{
            if (isWeChat()) {{
                var tip = document.getElementById('wechat-tip');
                if (tip) {{
                    tip.style.display = 'block';
                    tip.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
                }}
                return;
            }}

            var start = Date.now();

            // 用 iframe 尝试打开自定义 scheme（避免 Safari 报错页面）
            var iframe = document.createElement('iframe');
            iframe.style.display = 'none';
            iframe.src = appSchemeUrl;
            document.body.appendChild(iframe);

            setTimeout(function() {{
                document.body.removeChild(iframe);
                // 如果超过 1.5 秒还在页面上，说明 App 没打开，跳转应用商店
                if (Date.now() - start < 2000) {{
                    window.location.href = isIOS ? appStoreUrl : playStoreUrl;
                }}
            }}, 1500);
        }}
    </script>
</body>
</html>'''
    
    return html


def _render_message_page(heading: str, message: str) -> str:
    """渲染只有一句话的提示页（不存在 / 已下线）。参数传原始文本，这里转义。"""
    heading = _e(heading)
    message = _e(message)
    return f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{heading} - 逐风</title>
    <meta name="robots" content="noindex">
    <meta property="og:title" content="{heading} - 逐风">
    <meta property="og:description" content="{message}">
    <meta property="og:image" content="{LOGO_URL}">
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, sans-serif;
            background: linear-gradient(135deg, #1a1f2e 0%, #0f1419 100%);
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            color: white;
            text-align: center;
            padding: 20px;
        }}
        .container {{ max-width: 400px; }}
        .icon {{ font-size: 64px; margin-bottom: 20px; }}
        h1 {{ font-size: 24px; margin-bottom: 12px; }}
        p {{ color: rgba(255,255,255,0.6); margin-bottom: 24px; }}
        a {{
            display: inline-block;
            padding: 12px 24px;
            background: linear-gradient(135deg, #8B5CF6, #6366F1);
            color: white;
            text-decoration: none;
            border-radius: 10px;
            font-weight: 500;
        }}
    </style>
</head>
<body>
    <div class="container">
        <h1>{heading}</h1>
        <p>{message}</p>
        <a href="https://steponsnow.com">返回首页</a>
    </div>
</body>
</html>'''


def render_not_found_page(page_type: str) -> str:
    """渲染 404 页面"""
    not_found_map = {"carpool": "拼车", "accommodation": "拼房", "news": "新闻"}
    type_text = not_found_map.get(page_type, "相关")
    return _render_message_page("信息不存在", f"该{type_text}信息已不存在或已被删除")


def render_offline_page(page_type: str) -> str:
    """帖子被举报隐藏 / 已取消时的中性提示页，不透露任何帖子内容和下线原因。"""
    return _render_message_page("该信息已下线", "这条信息已下线，暂时无法查看")


_STATUS_MAP = {
    'open': ('招募中', '#10B981'),
    'full': ('已满员', '#6B7280'),
    'cancelled': ('已取消', '#EF4444'),
    'completed': ('已完成', '#6B7280'),
}

_CONTACT_FOOTNOTE = "想加入？在逐风 App 里私信发布者或直接报名。"


def _parse_date(value):
    return datetime.fromisoformat(str(value).replace('Z', '+00:00'))


def _short_time(value) -> str:
    """'07:30:00' → '07:30'"""
    if not value:
        return ''
    text = str(value)
    return text[:5] if len(text) >= 5 else text


@share_bp.route('/share/carpool/<carpool_id>')
def share_carpool(carpool_id: str):
    """拼车分享页面"""
    if not is_valid_uuid(carpool_id):
        return _html_response(render_not_found_page('carpool'), 404)

    try:
        carpools = supabase_get(
            table='carpool_posts',
            select=CARPOOL_COLUMNS,
            filters={'id': f'eq.{carpool_id}'}
        )
        
        if not carpools:
            return _html_response(render_not_found_page('carpool'), 404)
        
        carpool = carpools[0]

        # 被举报隐藏 / 已取消：不展示任何内容
        if is_offline(carpool):
            return _html_response(render_offline_page('carpool'), 410)
        
        resort_name = _lookup_resort_name(carpool.get('resort_id'))
        
        # 解析数据
        date_str = _cn_date(_parse_date(carpool['departure_date']))
        departure_time = _short_time(carpool.get('departure_time'))
        time_str = f" {departure_time}" if departure_time else ""
        
        # 状态
        status = carpool.get('status', 'open')
        status_text, status_color = _STATUS_MAP.get(status, ('', '#6B7280'))
        
        departure = carpool.get('departure_location') or ''
        destination = carpool.get('destination_location') or resort_name
        seats = _int(carpool.get('seats_available'))
        price_text = _price_text(carpool.get('price_per_seat'), carpool.get('currency'))

        # 醒目的一行：还剩 N 座
        if status == 'completed':
            highlight, muted = '已结束', True
        elif status == 'full' or seats <= 0:
            highlight, muted = '已满员', True
        else:
            highlight, muted = f"还剩 {seats} 座", False
        
        # 标题和描述（微信卡片预览用）
        title = f"拼车去{resort_name} - {date_str}"
        description = f"{departure} → {destination} | {date_str}{time_str} | {highlight}"
        if price_text:
            description += f" | {price_text}/座"
        
        # 详情行（不使用emoji）
        detail_lines = [
            ('', f"路线: {departure} → {destination}"),
            ('', f"出发: {date_str}{time_str}"),
        ]
        if carpool.get('return_date'):
            try:
                detail_lines.append(
                    ('', f"返程: {_cn_date(_parse_date(carpool['return_date']))}")
                )
            except ValueError:
                pass
        seats_total = _int(carpool.get('seats_total'))
        if seats_total > 0:
            detail_lines.append(('', f"座位: 剩余 {seats} / 共 {seats_total}"))
        detail_lines.append(('', f"费用: {price_text}/座" if price_text else "费用: 可商量"))
        
        nickname = _lookup_nickname(carpool.get('user_id'))
        if nickname:
            detail_lines.append(('', f"发布者: {nickname}"))
        
        html = render_share_page(
            page_type='carpool',
            item_id=carpool_id,
            title=title,
            description=description,
            detail_lines=detail_lines,
            status_text=status_text,
            status_color=status_color,
            highlight_text=highlight,
            highlight_muted=muted,
            footnote=_CONTACT_FOOTNOTE,
        )
        
        return _html_response(html)
        
    except Exception as e:
        print(f"❌ 获取拼车信息失败: {type(e).__name__}: {e}")
        return _html_response(render_not_found_page('carpool'), 500)


@share_bp.route('/share/accommodation/<accommodation_id>')
def share_accommodation(accommodation_id: str):
    """拼房分享页面"""
    if not is_valid_uuid(accommodation_id):
        return _html_response(render_not_found_page('accommodation'), 404)

    try:
        accommodations = supabase_get(
            table='accommodation_posts',
            select=ACCOMMODATION_COLUMNS,
            filters={'id': f'eq.{accommodation_id}'}
        )
        
        if not accommodations:
            return _html_response(render_not_found_page('accommodation'), 404)
        
        accommodation = accommodations[0]

        # 被举报隐藏 / 已取消：不展示任何内容
        if is_offline(accommodation):
            return _html_response(render_offline_page('accommodation'), 410)
        
        resort_name = _lookup_resort_name(accommodation.get('resort_id'))
        
        # 解析数据
        check_in_str = _cn_date(_parse_date(accommodation['check_in_date']))
        date_range = check_in_str
        if accommodation.get('check_out_date'):
            check_out = _parse_date(accommodation['check_out_date'])
            date_range = f"{check_in_str} - {_cn_date(check_out)}"
        
        # 住宿类型
        type_map = {
            'hotel': '酒店',
            'hostel': '青旅',
            'apartment': '公寓',
            'house': '民宿',
            'other': '住宿'
        }
        type_text = type_map.get(accommodation.get('accommodation_type', 'other'), '住宿')
        
        # 状态
        status = accommodation.get('status', 'open')
        status_text, status_color = _STATUS_MAP.get(status, ('', '#6B7280'))
        
        beds = _int(accommodation.get('beds_available'))
        acc_name = accommodation.get('accommodation_name') or ''
        price_text = _price_text(accommodation.get('price_per_bed'), accommodation.get('currency'))

        # 醒目的一行：还剩 N 个床位
        if status == 'completed':
            highlight, muted = '已结束', True
        elif status == 'full' or beds <= 0:
            highlight, muted = '已满员', True
        else:
            highlight, muted = f"还剩 {beds} 个床位", False
        
        acc_info = type_text
        if acc_name:
            acc_info += f" - {acc_name}"

        # 标题和描述（微信卡片预览用）
        title = f"拼房@{resort_name} - {check_in_str}"
        description = f"{acc_info} | {date_range} | {highlight}"
        if price_text:
            description += f" | {price_text}/床位"
        
        # 详情行（不使用emoji）
        detail_lines = [
            ('', acc_info),
            ('', f"入住: {date_range}"),
        ]
        beds_total = _int(accommodation.get('beds_total'))
        if beds_total > 0:
            detail_lines.append(('', f"床位: 剩余 {beds} / 共 {beds_total}"))
        detail_lines.append(('', f"费用: {price_text}/床位" if price_text else "费用: 可商量"))
        
        nickname = _lookup_nickname(accommodation.get('user_id'))
        if nickname:
            detail_lines.append(('', f"发布者: {nickname}"))
        
        html = render_share_page(
            page_type='accommodation',
            item_id=accommodation_id,
            title=title,
            description=description,
            detail_lines=detail_lines,
            status_text=status_text,
            status_color=status_color,
            highlight_text=highlight,
            highlight_muted=muted,
            footnote=_CONTACT_FOOTNOTE,
        )
        
        return _html_response(html)
        
    except Exception as e:
        print(f"❌ 获取拼房信息失败: {type(e).__name__}: {e}")
        return _html_response(render_not_found_page('accommodation'), 500)


@share_bp.route('/share/news/<news_id>')
def share_news(news_id: str):
    """新闻分享页面"""
    if not is_valid_id(news_id):
        return _html_response(render_not_found_page('news'), 404)

    try:
        news_list = supabase_get(
            table='resort_news',
            select='*',
            filters={'id': f'eq.{news_id}', 'is_enabled': 'eq.true'}
        )

        if not news_list:
            return _html_response(render_not_found_page('news'), 404)

        news = news_list[0]

        resort_name = None
        resort_id = news.get('resort_id')
        if resort_id:
            try:
                resorts = supabase_get(
                    table='resorts',
                    select='name',
                    filters={'id': f'eq.{resort_id}'}
                )
                if resorts:
                    resort_name = resorts[0].get('name')
            except Exception:
                pass

        news_title = news.get('title') or ''
        content = news.get('content') or ''

        title = f"{resort_name} - {news_title}" if resort_name else news_title
        description = content[:150].replace('\n', ' ')

        # 前面显示雪场名（type_label），正文区显示标题 + 详情
        detail_lines = [('', news_title), ('', content[:500])]

        html = render_share_page(
            page_type='news',
            item_id=news_id,
            title=title,
            description=description,
            detail_lines=detail_lines,
            type_label=resort_name or '',
        )

        return _html_response(html)

    except Exception as e:
        print(f"获取新闻信息失败: {type(e).__name__}: {e}")
        return _html_response(render_not_found_page('news'), 500)


# ---------------------------------------------------------------------------
# Universal Links (iOS) / App Links (Android) 的域名校验文件。
#
# 系统只认「链接所在域名」上的校验文件。分享链接在 api 域名上，所以这里也提供一份
# （steponsnow.com 上的那份在 website 仓库的 .well-known/ 里）。
# 是否真的能被访问到取决于 API Gateway / CloudFront 是否把 /.well-known/* 转给这个服务。
# ---------------------------------------------------------------------------

@share_bp.route('/.well-known/apple-app-site-association')
def apple_app_site_association():
    return jsonify({
        "applinks": {
            "apps": [],
            "details": [
                {
                    "appID": IOS_APP_ID,
                    "paths": [
                        "/share/carpool/*",
                        "/share/accommodation/*",
                        "/share/news/*",
                    ],
                }
            ],
        }
    })


@share_bp.route('/.well-known/assetlinks.json')
def android_asset_links():
    fingerprints = [f.strip() for f in ANDROID_CERT_SHA256.split(',') if f.strip()]
    if not fingerprints:
        # 还没配置签名指纹：宁可 404，也不要发一份占位内容出去
        return jsonify({"error": "not configured"}), 404
    return jsonify([
        {
            "relation": ["delegate_permission/common.handle_all_urls"],
            "target": {
                "namespace": "android_app",
                "package_name": ANDROID_PACKAGE,
                "sha256_cert_fingerprints": fingerprints,
            },
        }
    ])
