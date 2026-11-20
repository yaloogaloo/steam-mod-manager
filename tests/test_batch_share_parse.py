"""Unit tests for smart share-text Mod ID parsing (no network / no production DB)."""
from __future__ import annotations

from services.batch_share_parse import (
    SOURCE_NEXUS,
    SOURCE_STEAM,
    build_nexus_url,
    build_steam_url,
    nexus_slug_for_app,
    parse_share_text,
)

STARDEW_SAMPLE = """
谢谢大家喜欢！分享一下我用的n网美化

（45720）意大利乡村城镇美化
（49397）sdv光影
（20972）树木美化
（23095）地图着色
（26030）野草美化

【35943】猎人与世界花店家具
【35049】猎人×W森林咖啡馆
【36273】猎人×世界户外花卉家具
【32162】猎人×世界酒庄家具
【26892】猎人×W 万物目录
"""

EXPECTED_STARDEW = [
    "45720",
    "49397",
    "20972",
    "23095",
    "26030",
    "35943",
    "35049",
    "36273",
    "32162",
    "26892",
]


def test_stardew_share_sample_full_set_and_order():
    items = parse_share_text(STARDEW_SAMPLE, default_source=SOURCE_NEXUS, nexus_slug="stardewvalley")
    assert [i.external_id for i in items] == EXPECTED_STARDEW
    assert all(i.source == SOURCE_NEXUS for i in items)
    assert items[0].url == "https://www.nexusmods.com/stardewvalley/mods/45720"


def test_single_and_multi_bare_ids():
    one = parse_share_text("45720", default_source=SOURCE_NEXUS, nexus_slug="stardewvalley")
    assert [i.external_id for i in one] == ["45720"]
    many = parse_share_text(
        "45720 49397 20972",
        default_source=SOURCE_NEXUS,
        nexus_slug="stardewvalley",
    )
    assert [i.external_id for i in many] == ["45720", "49397", "20972"]


def test_comma_variants_and_wrappers():
    text = "45720，49397、20972;23095；（26030）野草 [35943]家具"
    items = parse_share_text(text, default_source=SOURCE_NEXUS, nexus_slug="stardewvalley")
    # Wrapped IDs are claimed first; bare tokens follow in remainder order.
    assert [i.external_id for i in items] == [
        "26030",
        "35943",
        "45720",
        "49397",
        "20972",
        "23095",
    ]


def test_nexus_and_steam_urls_mixed_ignore_default_source():
    text = """
    https://www.nexusmods.com/stardewvalley/mods/45720
    https://steamcommunity.com/sharedfiles/filedetails/?id=1234567890
    99999
    """
    items = parse_share_text(text, default_source=SOURCE_STEAM, nexus_slug="stardewvalley")
    assert items[0].source == SOURCE_NEXUS and items[0].external_id == "45720"
    assert items[1].source == SOURCE_STEAM and items[1].external_id == "1234567890"
    assert items[2].source == SOURCE_STEAM and items[2].url.endswith("id=99999")


def test_dedupe_keeps_first():
    items = parse_share_text(
        "（45720）a\n45720\nhttps://www.nexusmods.com/stardewvalley/mods/45720",
        default_source=SOURCE_NEXUS,
        nexus_slug="stardewvalley",
    )
    assert len(items) == 1
    assert items[0].external_id == "45720"


def test_does_not_treat_dates_and_versions_as_ids():
    items = parse_share_text(
        "更新于 2024-11-09 版本 1.2.3 很好用",
        default_source=SOURCE_NEXUS,
        nexus_slug="stardewvalley",
    )
    assert items == []


def test_unsupported_url_marked():
    items = parse_share_text(
        "https://example.com/mods/1 https://www.nexusmods.com/stardewvalley/mods/45720",
        default_source=SOURCE_NEXUS,
        nexus_slug="stardewvalley",
    )
    bad = next(i for i in items if i.kind == "unsupported_url")
    good = next(i for i in items if i.external_id == "45720")
    assert bad.conflict and "example.com" in (bad.note or bad.raw)
    assert good.source == SOURCE_NEXUS


def test_nexus_slug_and_builders():
    assert nexus_slug_for_app(413150) == "stardewvalley"
    assert build_nexus_url(slug="stardewvalley", mod_id="45720").endswith("/mods/45720")
    assert "id=123" in build_steam_url("123")


def test_game_path_mismatch_note_on_foreign_nexus_url():
    items = parse_share_text(
        "https://www.nexusmods.com/cyberpunk2077/mods/12",
        default_source=SOURCE_NEXUS,
        nexus_slug="stardewvalley",
    )
    assert items[0].conflict
    assert "不匹配" in items[0].note
