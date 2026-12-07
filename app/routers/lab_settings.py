"""Lab dashboard → Tests & prices, and the service settings that came from the application
(pincodes covered, opening hours, home collection, bookings per slot). Scoped by lab_id from the token."""
from fastapi import APIRouter, Depends, HTTPException, status
from pymongo.errors import DuplicateKeyError

from app.db import get_db
from app.deps import Principal, current_lab
from app.schemas import LabSettingsPatch, LabTestIn, LabTestPatch, OpeningHoursUpdate, ServiceAreasUpdate
from app.security import now
from app.services.common import audit, new_id

router = APIRouter(prefix="/lab", tags=["Lab: tests & settings"])


def _test_out(t: dict) -> dict:
    out = {k: v for k, v in t.items() if k not in {"_id", "lab_id"}}
    out["id"] = t["_id"]
    return out


# ---------- Tests & prices ----------

@router.get("/tests")
async def list_tests(lab: Principal = Depends(current_lab)):
    return [_test_out(t) async for t in get_db().lab_tests.find({"lab_id": lab.lab_id}).sort("name", 1)]


@router.post("/tests", status_code=status.HTTP_201_CREATED)
async def add_test(body: LabTestIn, lab: Principal = Depends(current_lab)):
    t = now()
    doc = {"_id": new_id(), "lab_id": lab.lab_id, **body.model_dump(), "created_at": t, "updated_at": t}
    try:
        await get_db().lab_tests.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(status.HTTP_409_CONFLICT, f"You already have a test with code {body.code}")
    await audit(get_db(), f"lab_user:{lab.id}", "lab_test.added", doc["_id"], {"code": body.code, "price": body.price})
    return _test_out(doc)


@router.patch("/tests/{test_id}")
async def edit_test(test_id: str, body: LabTestPatch, lab: Principal = Depends(current_lab)):
    db = get_db()
    current = await db.lab_tests.find_one({"_id": test_id, "lab_id": lab.lab_id})
    if not current:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Test not found")
    changes = body.model_dump(exclude_unset=True)
    if "mrp" in changes and changes["mrp"] is None:
        pass  # clearing MRP is allowed
    elif any(v is None for v in changes.values()):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Fields can't be set to null (except mrp)")
    price, mrp = changes.get("price", current["price"]), changes.get("mrp", current.get("mrp"))
    if mrp is not None and mrp < price:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "mrp cannot be lower than price")
    if changes:
        await db.lab_tests.update_one({"_id": test_id}, {"$set": {**changes, "updated_at": now()}})
        await audit(db, f"lab_user:{lab.id}", "lab_test.edited", test_id, changes)
    return _test_out(await db.lab_tests.find_one({"_id": test_id}))


@router.post("/tests/import-catalog")
async def import_catalog(lab: Principal = Depends(current_lab)):
    """Adds any SuppAI catalogue tests the lab doesn't have yet, at catalogue prices (inactive, to review first)."""
    db = get_db()
    have = {t["code"] async for t in db.lab_tests.find({"lab_id": lab.lab_id}, {"code": 1})}
    t = now()
    added = []
    async for c in db.catalog_tests.find({"active": True}):
        if c["_id"] in have:
            continue
        doc = {"_id": new_id(), "lab_id": lab.lab_id, "code": c["_id"], "name": c["name"],
               "parameters": c.get("parameters", 1), "price": c["price"], "mrp": c.get("mrp"),
               "fasting": c.get("fasting", False), "sample_type": c.get("sample_type", "blood"),
               "report_hours": c.get("report_hours", 24), "home_collection": c.get("home_collection", True),
               "active": False, "created_at": t, "updated_at": t}
        try:
            await db.lab_tests.insert_one(doc)
            added.append(c["_id"])
        except DuplicateKeyError:
            pass
    return {"added": added}


# ---------- Service settings ----------

@router.get("/settings")
async def get_service_settings(lab: Principal = Depends(current_lab)):
    db = get_db()
    doc = await db.labs.find_one({"_id": lab.lab_id}, {"home_collection": 1, "opening_hours": 1, "slot_capacity": 1})
    pincodes = sorted([a["pincode"] async for a in db.lab_service_areas.find({"lab_id": lab.lab_id})])
    from app.services.orders import slot_capacity

    return {"home_collection": doc.get("home_collection", False), "opening_hours": doc.get("opening_hours", []),
            "slot_capacity": slot_capacity(doc), "pincodes_covered": pincodes}


@router.put("/service-areas")
async def set_service_areas(body: ServiceAreasUpdate, lab: Principal = Depends(current_lab)):
    """Replaces the pincodes the lab covers. Existing bookings are not affected."""
    db = get_db()
    current = {a["pincode"] async for a in db.lab_service_areas.find({"lab_id": lab.lab_id})}
    new = set(body.pincodes)
    if removed := current - new:
        await db.lab_service_areas.delete_many({"lab_id": lab.lab_id, "pincode": {"$in": list(removed)}})
    for p in new - current:
        try:
            await db.lab_service_areas.insert_one({"_id": new_id(), "lab_id": lab.lab_id, "pincode": p})
        except DuplicateKeyError:
            pass
    await audit(db, f"lab_user:{lab.id}", "lab.service_areas_changed", lab.lab_id,
                {"added": sorted(new - current), "removed": sorted(removed)})
    return {"pincodes_covered": body.pincodes}


@router.put("/opening-hours")
async def set_opening_hours(body: OpeningHoursUpdate, lab: Principal = Depends(current_lab)):
    """New hours apply to new bookings; existing bookings keep their slot."""
    hours = [h.model_dump() for h in sorted(body.opening_hours, key=lambda h: (h.day, h.opens))]
    await get_db().labs.update_one({"_id": lab.lab_id}, {"$set": {"opening_hours": hours, "updated_at": now()}})
    await audit(get_db(), f"lab_user:{lab.id}", "lab.opening_hours_changed", lab.lab_id)
    return {"opening_hours": hours}


@router.patch("/settings")
async def patch_settings(body: LabSettingsPatch, lab: Principal = Depends(current_lab)):
    changes = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    if changes:
        await get_db().labs.update_one({"_id": lab.lab_id}, {"$set": {**changes, "updated_at": now()}})
        await audit(get_db(), f"lab_user:{lab.id}", "lab.settings_changed", lab.lab_id, changes)
    return await get_service_settings(lab)
