"""The one-shot content migration: 125ml→130ml, domain emails, alcohol-free guide, real-photo promise icons."""
from sqlalchemy import select

from app.db.init_db import apply_content_updates
from app.db.session import SessionLocal
from app.models import BlogPost, Page, ProductVariant


async def test_upgrade_old_database(client):
    async with SessionLocal() as db:
        v = (await db.execute(select(ProductVariant).where(ProductVariant.size_label == "130ml"))).scalars().first()
        v.size_label, v.label, v.sku = "125ml", "125ml · Pack of 20", "SR-GP-TUR-125ML"
        about = (await db.execute(select(Page).where(Page.slug == "about-us"))).scalar_one()
        blocks = [dict(b) for b in about.blocks]
        for b in blocks:
            if b.get("type") == "cards":
                b["items"] = [{k: x for k, x in it.items() if k != "image"} for it in b["items"]]
        about.blocks = blocks
        ship = (await db.execute(select(Page).where(Page.slug == "shipping-returns"))).scalar_one()
        ship.blocks = [{"type": "richtext", "body": "Email: southernrose.enueshike@gmail.com"}]
        priv = (await db.execute(select(Page).where(Page.slug == "privacy-policy"))).scalar_one()
        priv.blocks = [{"type": "richtext", "body": "Write to Southernrose.enueshike@Gmail.com"}]
        post = (await db.execute(select(BlogPost).where(BlogPost.title.like("How to Enjoy Southern%")))).scalar_one()
        post.body = "## 4. Cocktail and bar mixing\nHoney Mule. Vodka"
        await db.commit()

    async with SessionLocal() as db:
        await apply_content_updates(db)
        await apply_content_updates(db)  # idempotent
        await db.commit()

    async with SessionLocal() as db:
        v = (await db.execute(select(ProductVariant).where(ProductVariant.sku == "SR-GP-TUR-130ML"))).scalar_one()
        assert v.size_label == "130ml" and v.label.startswith("130ml")
        about = (await db.execute(select(Page).where(Page.slug == "about-us"))).scalar_one()
        promise = next(b for b in about.blocks if b.get("heading") == "Our Promise")
        assert all(it["image"].startswith("/images/icons/") for it in promise["items"])
        ship = (await db.execute(select(Page).where(Page.slug == "shipping-returns"))).scalar_one()
        assert "support@gingerplus.ng" in ship.blocks[0]["body"] and "gmail" not in ship.blocks[0]["body"]
        priv = (await db.execute(select(Page).where(Page.slug == "privacy-policy"))).scalar_one()
        assert "info@gingerplus.ng" in priv.blocks[0]["body"]
        post = (await db.execute(select(BlogPost).where(BlogPost.title.like("How to Enjoy Southern%")))).scalar_one()
        assert "Vodka" not in post.body and "130ml" in post.body


async def test_no_old_size_or_gmail_in_fresh_seed(client):
    async with SessionLocal() as db:
        text = " ".join(str(p.blocks) for p in (await db.execute(select(Page))).scalars())
    assert "125ml" not in text and "gmail" not in text.lower()
