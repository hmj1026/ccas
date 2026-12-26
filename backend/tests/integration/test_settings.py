"""Settings API 測試（銀行設定 CRUD、分類關鍵字 CRUD）。"""

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.storage.models import (
    BankConfig,
    BankSettings,
    Category,
    UserClassificationRule,
)
from tests.integration.conftest import auth_headers, make_ctbc_bank_config

# -- Banks --


async def test_list_banks(client: AsyncClient, db_session: AsyncSession):
    """取得銀行設定清單。"""
    bank = BankConfig(
        bank_code="CTBC",
        bank_name="中國信託",
        gmail_filter="from:ctbc",
        pdf_password_rule="ID+birthday",
    )
    db_session.add(bank)
    await db_session.commit()

    response = await client.get("/api/settings/banks", headers=auth_headers())
    assert response.status_code == 200
    data = response.json()["data"]
    assert len(data) == 1
    assert data[0]["bank_code"] == "CTBC"
    # 不應包含 pdf_password_rule
    assert "pdf_password_rule" not in data[0]


async def test_bank_settings_override_name_only(
    client: AsyncClient, db_session: AsyncSession
):
    db_session.add_all(
        [
            BankSettings(code="CTBC", enabled=False, display_name=" 中信 "),
            BankSettings(code="ESUN", enabled=True, display_name="玉山"),
        ]
    )
    await db_session.commit()

    url = "/api/settings/banks"
    created = await client.post(
        url,
        json={
            "bank_code": "CTBC",
            "bank_name": "中國信託",
            "gmail_filter": "from:ctbc",
        },
        headers=auth_headers(),
    )
    assert created.status_code == 201
    bank = created.json()["data"]

    listed = await client.get(url, headers=auth_headers())
    assert listed.status_code == 200
    (item,) = listed.json()["data"]

    updated = await client.patch(
        f"{url}/{bank['id']}",
        json={"active_parser_version": "v2"},
        headers=auth_headers(),
    )
    assert updated.status_code == 200
    for result in (bank, item, updated.json()["data"]):
        assert result["bank_code"] == "CTBC"
        assert result["bank_name"] == "中信"
        assert result["is_active"] is True


async def test_create_bank(client: AsyncClient, db_session: AsyncSession):
    """新增銀行設定。"""
    response = await client.post(
        "/api/settings/banks",
        json={
            "bank_code": "ESUN",
            "bank_name": "玉山銀行",
            "gmail_filter": "from:esun",
        },
        headers=auth_headers(),
    )
    assert response.status_code == 201
    data = response.json()["data"]
    assert data["bank_code"] == "ESUN"
    assert data["is_active"] is True


async def test_create_bank_duplicate(client: AsyncClient, db_session: AsyncSession):
    """重複銀行代碼回傳 409。"""
    bank = make_ctbc_bank_config()
    db_session.add(bank)
    await db_session.commit()

    response = await client.post(
        "/api/settings/banks",
        json={
            "bank_code": "CTBC",
            "bank_name": "中國信託",
            "gmail_filter": "from:ctbc",
        },
        headers=auth_headers(),
    )
    assert response.status_code == 409


async def test_update_bank(client: AsyncClient, db_session: AsyncSession):
    """更新銀行設定。"""
    bank = make_ctbc_bank_config()
    db_session.add(bank)
    await db_session.commit()

    response = await client.patch(
        f"/api/settings/banks/{bank.id}",
        json={"is_active": False, "active_parser_version": "v2"},
        headers=auth_headers(),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["is_active"] is False
    assert data["active_parser_version"] == "v2"


# -- Categories --


async def test_list_categories(client: AsyncClient, db_session: AsyncSession):
    """取得分類關鍵字清單。"""
    cat = Category(keyword="星巴克", category="餐飲")
    db_session.add(cat)
    await db_session.commit()

    response = await client.get("/api/settings/categories", headers=auth_headers())
    assert response.status_code == 200
    data = response.json()["data"]
    assert len(data) == 1
    assert data[0]["keyword"] == "星巴克"


async def test_create_category(client: AsyncClient, db_session: AsyncSession):
    """新增分類關鍵字。"""
    response = await client.post(
        "/api/settings/categories",
        json={"keyword": "全聯", "category": "日用"},
        headers=auth_headers(),
    )
    assert response.status_code == 201
    data = response.json()["data"]
    assert data["keyword"] == "全聯"
    assert data["category"] == "日用"


async def test_create_category_duplicate(client: AsyncClient, db_session: AsyncSession):
    """重複關鍵字回傳 409。"""
    cat = Category(keyword="星巴克", category="餐飲")
    db_session.add(cat)
    await db_session.commit()

    response = await client.post(
        "/api/settings/categories",
        json={"keyword": "星巴克", "category": "飲料"},
        headers=auth_headers(),
    )
    assert response.status_code == 409


async def test_update_category(client: AsyncClient, db_session: AsyncSession):
    """更新分類關鍵字。"""
    cat = Category(keyword="星巴克", category="餐飲")
    db_session.add(cat)
    await db_session.commit()

    response = await client.patch(
        f"/api/settings/categories/{cat.id}",
        json={"category": "飲料"},
        headers=auth_headers(),
    )
    assert response.status_code == 200
    assert response.json()["data"]["category"] == "飲料"


async def test_delete_category(client: AsyncClient, db_session: AsyncSession):
    """刪除分類關鍵字。"""
    cat = Category(keyword="星巴克", category="餐飲")
    db_session.add(cat)
    await db_session.commit()
    cat_id = cat.id

    response = await client.delete(
        f"/api/settings/categories/{cat_id}", headers=auth_headers()
    )
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["data"] == {"deleted_id": cat_id}

    # 確認已刪除
    response = await client.get("/api/settings/categories", headers=auth_headers())
    assert len(response.json()["data"]) == 0


async def test_delete_category_not_found(client: AsyncClient, db_session: AsyncSession):
    """刪除不存在的分類回傳 404。"""
    response = await client.delete(
        "/api/settings/categories/999", headers=auth_headers()
    )
    assert response.status_code == 404


async def test_delete_category_with_rules_returns_409(
    client: AsyncClient, db_session: AsyncSession
):
    """刪除仍被分類規則引用的分類回傳 409（FK 完整性）。"""
    cat = Category(keyword="星巴克", category="餐飲")
    db_session.add(cat)
    await db_session.commit()
    cat_id = cat.id

    rule = UserClassificationRule(pattern="STARBUCKS", category_id=cat_id)
    db_session.add(rule)
    await db_session.commit()

    response = await client.delete(
        f"/api/settings/categories/{cat_id}", headers=auth_headers()
    )
    assert response.status_code == 409
    assert response.json()["success"] is False

    # 分類未被刪除，引用仍完整
    response = await client.get("/api/settings/categories", headers=auth_headers())
    assert len(response.json()["data"]) == 1
