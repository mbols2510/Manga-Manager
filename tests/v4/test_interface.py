"""Regressions for shared navigation and its public branding asset."""
import io

from bs4 import BeautifulSoup
from PIL import Image

from .test_ui import ui  # noqa: F401


async def test_branding_is_a_decodable_public_image(anon, ui):
    page = BeautifulSoup((await ui.get('/updates')).text, 'html.parser')
    logo = page.select_one('.brand img')
    response = await anon.get(logo['src'])
    assert response.status_code == 200
    assert response.headers['content-type'] == 'image/png'
    with Image.open(io.BytesIO(response.content)) as image:
        image.verify()
    login = (await anon.get('/login')).text
    assert 'brand-logo.png' in login
    worker = (await anon.get('/service-worker.js')).text
    assert 'brand-logo.png' in worker and 'royal.css' in worker and 'interface.js' in worker


async def test_navigation_badge_does_not_reload_itself_continuously(ui):
    page = BeautifulSoup((await ui.get('/libraries')).text, 'html.parser')
    initial = page.select_one('.primary-nav .badge')
    assert 'load delay:200ms' in initial['hx-trigger']
    refreshed = BeautifulSoup((await ui.get('/ui/badge')).text, 'html.parser').select_one('.badge')
    assert 'load' not in refreshed['hx-trigger']
    assert 'every 120s' in refreshed['hx-trigger']
    assert 'libraries-changed from:body' in refreshed['hx-trigger']
