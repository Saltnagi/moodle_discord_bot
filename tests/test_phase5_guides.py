import pytest

import bot
import config


def test_guide_pages_structure():
    assert hasattr(config, "GUIDE_IMAGE_BASE_URL")
    assert len(bot.GUIDE_PAGES) >= 3
    for page in bot.GUIDE_PAGES:
        assert "title" in page and isinstance(page["title"], str)
        assert "text" in page and isinstance(page["text"], str)
        assert "image_url" in page


def test_build_guide_embed_with_and_without_image():
    pages = [
        {"title": "P1", "text": "Text 1", "image_url": None},
        {"title": "P2", "text": "Text 2", "image_url": "https://example.com/img.png"},
    ]
    e1 = bot.build_guide_embed(pages, 0)
    assert e1.title == "P1"
    assert e1.description == "Text 1"
    assert e1.image.url is None
    assert "1 / 2" in e1.footer.text

    e2 = bot.build_guide_embed(pages, 1)
    assert e2.image.url == "https://example.com/img.png"


@pytest.mark.asyncio
async def test_guide_pager_view_buttons():
    view = bot.GuidePagerView(bot.GUIDE_PAGES, user_id=101, page_idx=0)
    assert len(view.children) == 2
    assert view.children[0].label == "前へ"
    assert view.children[0].disabled is True
    assert view.children[1].label == "次へ"
    assert view.children[1].disabled is False
