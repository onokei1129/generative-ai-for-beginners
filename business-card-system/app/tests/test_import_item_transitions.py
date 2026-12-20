"""取込明細の登録・再処理が、並行実行や古い画面でも状態を壊さないこと。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi import HTTPException
from starlette.datastructures import FormData
from starlette.requests import Request

from conftest import csrf_of, login, sample_card_image
from bcards.db import SessionLocal
from bcards.models import (
    ITEM_ERROR, ITEM_OCR, ITEM_QUEUED, ITEM_REGISTERED, ITEM_REVIEW,
    BusinessCard, CardImage, ImportItem, ImportJob, OcrResult, Person, User,
)
from bcards.routers import imports
from bcards.services import importer, storage


def make_item(status=ITEM_REVIEW):
    with SessionLocal() as db:
        user = db.query(User).filter_by(login_id="member").one()
        job = ImportJob(created_by=user.user_id, file_count=1)
        db.add(job)
        db.flush()
        item = ImportItem(import_job_id=job.import_job_id, source_file_name="card.jpg", status=status)
        db.add(item)
        db.flush()
        db.add(CardImage(
            import_item_id=item.import_item_id, variant="original",
            storage_key=storage.put_bytes(sample_card_image(), suffix=".jpg"),
        ))
        db.commit()
        return item.import_item_id


class FormRequest(Request):
    def __init__(self, payload, barrier=None):
        super().__init__({"type": "http", "method": "POST", "path": "/imports",
                          "headers": [], "client": ("127.0.0.1", 1234)})
        self.state.session = {"csrf": "transition-test"}
        self.payload = FormData({"csrf_token": "transition-test", **payload})
        self.barrier = barrier

    async def form(self):
        if self.barrier is not None:
            self.barrier.wait(timeout=10)
        return self.payload


def register(item_id, db, barrier=None):
    user = db.query(User).filter_by(login_id="member").one()
    request = FormRequest({"action": "new_person", "last_name": "山田", "first_name": "太郎"}, barrier)
    return asyncio.run(imports.register_item(item_id, request, db, user))


def test_concurrent_registration_creates_one_card_and_keeps_images():
    item_id = make_item()
    barrier = Barrier(2)

    def submit():
        with SessionLocal() as db:
            # 両方が同じ古い状態を読み込んでから登録する。単なる逐次再送ではない。
            cached = db.get(ImportItem, item_id)
            assert cached.status == ITEM_REVIEW
            return register(item_id, db, barrier)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: submit(), range(2)))
    assert all(r.status_code == 303 for r in responses)
    with SessionLocal() as db:
        item = db.get(ImportItem, item_id)
        assert item.status == ITEM_REGISTERED
        assert db.query(BusinessCard).count() == 1
        assert db.query(Person).count() == 1
        assert db.query(CardImage).one().card_id == item.card_id
        assert all(r.headers["location"].startswith(f"/cards/{item.card_id}?") for r in responses)


def test_failed_registration_releases_claim(monkeypatch):
    item_id = make_item()
    original = imports.register_card

    def reject(*args, **kwargs):
        raise ValueError("登録を中止")

    monkeypatch.setattr(imports, "register_card", reject)
    with SessionLocal() as db:
        response = register(item_id, db)
        assert response.status_code == 303
    monkeypatch.setattr(imports, "register_card", original)
    with SessionLocal() as db:
        assert db.get(ImportItem, item_id).status == ITEM_REVIEW
        register(item_id, db)
    with SessionLocal() as db:
        assert db.query(BusinessCard).count() == 1


@pytest.mark.parametrize("status", [ITEM_REGISTERED, ITEM_REVIEW, ITEM_OCR, ITEM_QUEUED])
def test_retry_rejects_non_error_states_without_running_ocr(client, monkeypatch, status):
    login(client)
    token = csrf_of(client)
    item_id = make_item(ITEM_REVIEW if status == ITEM_REGISTERED else status)
    card_id = None
    with SessionLocal() as db:
        if status == ITEM_REGISTERED:
            register(item_id, db)
            card_id = db.get(ImportItem, item_id).card_id

    calls = []

    def unexpected_ocr(*args, **kwargs):
        calls.append(True)
        raise RuntimeError("状態を拒否するときにOCRを呼んではいけない")

    monkeypatch.setattr(importer, "run_ocr", unexpected_ocr)
    response = client.post(f"/imports/items/{item_id}/retry", data={"csrf_token": token}, follow_redirects=False)
    assert response.status_code == 409
    assert not calls
    # 再送されても既存の名刺と画像を変えない。
    if status == ITEM_REGISTERED:
        client.post(f"/imports/items/{item_id}/register", data={"csrf_token": token, "action": "new_person"})
    with SessionLocal() as db:
        item = db.get(ImportItem, item_id)
        assert item.status == status
        assert item.card_id == card_id
        assert db.query(BusinessCard).count() == (1 if card_id else 0)
        assert db.query(CardImage).one().card_id == card_id
        assert db.query(OcrResult).count() == 0


def test_retry_rechecks_database_instead_of_cached_error():
    item_id = make_item(ITEM_ERROR)
    with SessionLocal() as stale:
        cached = stale.get(ImportItem, item_id)
        with SessionLocal() as db:
            db.get(ImportItem, item_id).status = ITEM_REVIEW
            db.commit()
            register(item_id, db)
        assert cached.status == ITEM_ERROR
        with pytest.raises(ValueError):
            importer.retry_item(stale, cached)
    with SessionLocal() as db:
        assert db.get(ImportItem, item_id).status == ITEM_REGISTERED
        assert db.query(BusinessCard).count() == 1


def test_retry_only_processes_unregistered_errors(client):
    login(client)
    token = csrf_of(client)
    item_id = make_item(ITEM_ERROR)
    response = client.post(f"/imports/items/{item_id}/retry", data={"csrf_token": token}, follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        assert db.get(ImportItem, item_id).status == ITEM_REVIEW
        assert db.get(ImportItem, item_id).card_id is None
        assert db.query(OcrResult).count() == 1


def test_retry_rejects_error_with_existing_card(client):
    login(client)
    token = csrf_of(client)
    item_id = make_item()
    with SessionLocal() as db:
        register(item_id, db)
        item = db.get(ImportItem, item_id)
        card_id = item.card_id
        item.status = ITEM_ERROR
        db.commit()
    response = client.post(f"/imports/items/{item_id}/retry", data={"csrf_token": token}, follow_redirects=False)
    assert response.status_code == 409
    with SessionLocal() as db:
        assert db.get(ImportItem, item_id).card_id == card_id
        assert db.query(CardImage).one().card_id == card_id
        assert db.query(OcrResult).count() == 0


def test_concurrent_retries_run_ocr_once(monkeypatch):
    item_id = make_item(ITEM_ERROR)
    barrier = Barrier(2)
    calls = []
    original = importer.run_ocr

    def counted_ocr(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(importer, "run_ocr", counted_ocr)

    def submit():
        with SessionLocal() as db:
            cached = db.get(ImportItem, item_id)
            assert cached.status == ITEM_ERROR
            user = db.query(User).filter_by(login_id="member").one()
            try:
                return asyncio.run(imports.retry(item_id, FormRequest({}, barrier), db, user)).status_code
            except HTTPException as exc:
                return exc.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(lambda _: submit(), range(2)))
    assert sorted(statuses) == [303, 409]
    assert len(calls) == 1
    with SessionLocal() as db:
        assert db.get(ImportItem, item_id).status == ITEM_REVIEW
        assert db.query(OcrResult).count() == 1
        assert db.query(BusinessCard).count() == 0
