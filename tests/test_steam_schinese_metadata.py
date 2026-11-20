"""Steam Workshop metadata prefers author Simplified Chinese via community ``l=schinese``."""
from __future__ import annotations

from core.models import ModMetadata
from core.scraper import WorkshopPageScraper
from core.steam_api import SteamWorkshopClient


def test_workshop_scraper_requests_schinese_language(monkeypatch):
    seen = {}

    class FakeResponse:
        text = '<html><div class="workshopItemTitle">中文标题</div><div class="workshopItemDescription">中文描述</div></html>'

        def raise_for_status(self):
            return None

    def fake_get(url, timeout=None, proxies=None):
        seen["url"] = url
        return FakeResponse()

    scraper = WorkshopPageScraper()
    monkeypatch.setattr(scraper._session, "get", fake_get)
    meta = scraper.fetch("12345")
    assert "id=12345" in seen["url"]
    assert "l=schinese" in seen["url"]
    assert meta.title == "中文标题"
    assert meta.description == "中文描述"
    scraper.close()


def test_prefer_schinese_overlays_api_english(monkeypatch, tmp_path):
    from core.db_manager import DatabaseManager

    db = DatabaseManager(tmp_path / "t.db")
    client = SteamWorkshopClient(db=db, enable_scrape_fallback=False, request_interval=0)

    def fake_fetch(self, published_file_id, *, language=None):
        assert language == "schinese"
        return ModMetadata(
            published_file_id=str(published_file_id),
            title="中文名",
            description="中文说明",
        )

    monkeypatch.setattr(WorkshopPageScraper, "fetch", fake_fetch)
    batch = [
        ModMetadata(published_file_id="99", title="English Name", description="English desc"),
        ModMetadata(published_file_id="100", title="", fetch_error="fail"),
    ]
    out = client._prefer_schinese_text(batch)
    assert out[0].title == "中文名"
    assert out[0].description == "中文说明"
    assert out[1].title == ""
    client.close()
    db.close()


def test_prefer_schinese_keeps_api_when_page_fails(monkeypatch, tmp_path):
    from core.db_manager import DatabaseManager

    db = DatabaseManager(tmp_path / "t.db")
    client = SteamWorkshopClient(db=db, enable_scrape_fallback=False, request_interval=0)

    def fake_fetch(self, published_file_id, *, language=None):
        return ModMetadata(published_file_id=str(published_file_id), fetch_error="missing")

    monkeypatch.setattr(WorkshopPageScraper, "fetch", fake_fetch)
    batch = [ModMetadata(published_file_id="7", title="Keep Me", description="API")]
    out = client._prefer_schinese_text(batch)
    assert out[0].title == "Keep Me"
    assert out[0].description == "API"
    client.close()
    db.close()
