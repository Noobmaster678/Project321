"""Tests for image listing, detail, and upload endpoints."""
import asyncio
import io
import json
import shutil
import tempfile
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.app.config import settings
from backend.app.db.base import Base
from backend.app.db.session import get_db
from backend.app.main import app
from backend.app.models.camera import Camera
from backend.app.models.collection import Collection
from backend.app.models.deployment import Deployment
from backend.app.models.image import Image
from backend.app.models.individual import Individual
from backend.app.models.user import User
from backend.app.utils.auth_utils import hash_password
from backend.tests.conftest import auth_header


@pytest.mark.asyncio
async def test_list_images_empty(client: AsyncClient):
    resp = await client.get("/api/images/")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 0
    assert data["items"] == []


@pytest.mark.asyncio
async def test_list_images_with_data(client: AsyncClient, sample_data):
    resp = await client.get("/api/images/")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 5


@pytest.mark.asyncio
async def test_list_images_filter_processed(client: AsyncClient, sample_data):
    resp = await client.get("/api/images/", params={"processed": True})
    data = resp.json()
    assert data["total"] == 5  # all are processed in sample_data


@pytest.mark.asyncio
async def test_list_images_filter_has_animal(client: AsyncClient, sample_data):
    resp = await client.get("/api/images/", params={"has_animal": True})
    data = resp.json()
    assert data["total"] == 3


@pytest.mark.asyncio
async def test_list_images_pagination(client: AsyncClient, sample_data):
    resp = await client.get("/api/images/", params={"per_page": 2, "page": 1})
    data = resp.json()
    assert len(data["items"]) == 2
    assert data["pages"] == 3


@pytest.mark.asyncio
async def test_get_image_detail(client: AsyncClient, sample_data):
    img_id = sample_data["images"][0].id
    resp = await client.get(f"/api/images/{img_id}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["filename"] == "RCNX0000.JPG"
    assert data["camera"] is not None
    assert data["camera"]["name"] == "1A"


@pytest.mark.asyncio
async def test_get_image_detail_includes_detection_annotations(client: AsyncClient, test_user, sample_data, db: AsyncSession):
    det = sample_data["detections"][0]
    img_id = det.image_id
    # Seed the individual first — assignment to an unknown profile is rejected.
    db.add(Individual(individual_id="01Q1", species="Dasyurus sp | Quoll sp"))
    await db.commit()
    await client.post("/api/annotations/", json={
        "detection_id": det.id,
        "is_correct": True,
        "individual_id": "01Q1",
    }, headers=auth_header(test_user))

    resp = await client.get(f"/api/images/{img_id}")
    assert resp.status_code == 200
    data = resp.json()
    assert "detections" in data
    found = next((d for d in data["detections"] if d["id"] == det.id), None)
    assert found is not None
    assert "annotations" in found
    assert any(a.get("individual_id") == "01Q1" for a in (found["annotations"] or []))


@pytest.mark.asyncio
async def test_get_image_not_found(client: AsyncClient):
    resp = await client.get("/api/images/9999")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_images_by_species(client: AsyncClient, sample_data):
    resp = await client.get("/api/images/by-species/quoll")
    data = resp.json()
    assert data["total"] >= 1


@pytest.mark.asyncio
async def test_upload_requires_auth(client: AsyncClient):
    resp = await client.post("/api/images/upload", files={"file": ("test.jpg", b"fake", "image/jpeg")})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_upload_single(client: AsyncClient, test_user):
    fake_jpg = io.BytesIO(b"\xff\xd8\xff\xe0" + b"\x00" * 100)
    resp = await client.post(
        "/api/images/upload",
        files={"file": ("test_img.jpg", fake_jpg, "image/jpeg")},
        headers=auth_header(test_user),
    )
    assert resp.status_code == 200
    assert resp.json()["filename"] == "test_img.jpg"


@pytest.mark.asyncio
async def test_upload_single_duplicate_filename_gets_suffix(client: AsyncClient, test_user):
    fake_jpg_a = io.BytesIO(b"\xff\xd8\xff\xe0" + b"\x00" * 100)
    fake_jpg_b = io.BytesIO(b"\xff\xd8\xff\xe0" + b"\x01" * 100)

    resp1 = await client.post(
        "/api/images/upload",
        files={"file": ("same_name.jpg", fake_jpg_a, "image/jpeg")},
        headers=auth_header(test_user),
    )
    resp2 = await client.post(
        "/api/images/upload",
        files={"file": ("same_name.jpg", fake_jpg_b, "image/jpeg")},
        headers=auth_header(test_user),
    )

    assert resp1.status_code == 200
    assert resp2.status_code == 200
    assert resp1.json()["file_path"] != resp2.json()["file_path"]
    assert resp2.json()["filename"].startswith("same_name_")


@pytest.mark.asyncio
async def test_upload_bad_format(client: AsyncClient, test_user):
    resp = await client.post(
        "/api/images/upload",
        files={"file": ("test.txt", b"not an image", "text/plain")},
        headers=auth_header(test_user),
    )
    assert resp.status_code == 400


def _jpeg_bytes() -> io.BytesIO:
    return io.BytesIO(b"\xff\xd8\xff\xe0" + b"\x00" * 100)


async def _upload_camera_folder(
    client: AsyncClient,
    user,
    collection: str,
    camera: str,
    filename: str,
):
    return await client.post(
        "/api/images/upload-batch",
        files=[("files", (filename, _jpeg_bytes(), "image/jpeg"))],
        data={
            "relative_paths": json.dumps([f"{collection}/{camera}/{filename}"]),
            "camera_coordinates": json.dumps({camera: {"latitude": -35.0, "longitude": 150.0}}),
        },
        headers=auth_header(user),
    )


def _cleanup_upload_tree(collection: str) -> None:
    path = Path(settings.STORAGE_ROOT) / "uploads" / collection
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


@pytest.mark.asyncio
async def test_upload_batch_creates_one_deployment(client: AsyncClient, test_user, db: AsyncSession):
    collection = "DeployOnceCollection"
    camera = "DeployCam1"
    try:
        resp = await _upload_camera_folder(client, test_user, collection, camera, "one.jpg")
        assert resp.status_code == 200
        await db.commit()
        cam = (await db.execute(select(Camera).where(Camera.name == camera))).scalar_one()
        coll = (await db.execute(select(Collection).where(Collection.name == collection))).scalar_one()
        count = (
            await db.execute(
                select(func.count(Deployment.id)).where(
                    Deployment.camera_id == cam.id,
                    Deployment.collection_id == coll.id,
                )
            )
        ).scalar()
        assert count == 1
    finally:
        _cleanup_upload_tree(collection)


@pytest.mark.asyncio
async def test_upload_batch_survives_duplicate_deployments(client: AsyncClient, test_user, db: AsyncSession):
    """Leftover duplicate deployments must not crash later uploads for that camera."""
    collection = "DupDeployCollection"
    camera = "DupDeployCam"
    try:
        first = await _upload_camera_folder(client, test_user, collection, camera, "first.jpg")
        assert first.status_code == 200
        await db.commit()

        cam = (await db.execute(select(Camera).where(Camera.name == camera))).scalar_one()
        coll = (await db.execute(select(Collection).where(Collection.name == collection))).scalar_one()
        await db.execute(text("DROP INDEX IF EXISTS uq_deployments_camera_collection"))
        db.add(Deployment(camera_id=cam.id, collection_id=coll.id, latitude=-35.0, longitude=150.0))
        await db.commit()

        second = await _upload_camera_folder(client, test_user, collection, camera, "second.jpg")
        assert second.status_code == 200
        await db.commit()
        images = (
            await db.execute(select(func.count(Image.id)).where(Image.camera_id == cam.id))
        ).scalar()
        assert images == 2
    finally:
        _cleanup_upload_tree(collection)


@pytest.mark.asyncio
async def test_concurrent_batch_uploads_share_one_deployment():
    """File-backed SQLite is required: in-memory StaticPool cannot host two writers."""
    collection = "ConcurrentDeployCollection"
    camera = "ConcurrentDeployCam"
    tmp = tempfile.mkdtemp(prefix="deploy-race-")
    db_path = Path(tmp) / "race.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}", echo=False)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with Session() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise
            finally:
                await session.close()

    previous_override = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = override_get_db
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with Session() as db:
            user = User(
                email="race@example.com",
                hashed_password=hash_password("password123"),
                role="reviewer",
            )
            db.add_all([user, Camera(name=camera), Collection(name=collection, folder_path=collection)])
            await db.commit()
            await db.refresh(user)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            first, second = await asyncio.gather(
                _upload_camera_folder(client, user, collection, camera, "a.jpg"),
                _upload_camera_folder(client, user, collection, camera, "b.jpg"),
            )
            assert first.status_code == 200, first.text
            assert second.status_code == 200, second.text
            follow = await _upload_camera_folder(client, user, collection, camera, "c.jpg")
            assert follow.status_code == 200, follow.text

        async with Session() as db:
            cam = (await db.execute(select(Camera).where(Camera.name == camera))).scalar_one()
            coll = (await db.execute(select(Collection).where(Collection.name == collection))).scalar_one()
            dep_count = (
                await db.execute(
                    select(func.count(Deployment.id)).where(
                        Deployment.camera_id == cam.id,
                        Deployment.collection_id == coll.id,
                    )
                )
            ).scalar()
            assert dep_count == 1
    finally:
        if previous_override is not None:
            app.dependency_overrides[get_db] = previous_override
        else:
            app.dependency_overrides.pop(get_db, None)
        await engine.dispose()
        shutil.rmtree(tmp, ignore_errors=True)
        _cleanup_upload_tree(collection)
