"""One-time upgrade for a database that was running the earlier version. Safe to run more than once.

    python -m scripts.upgrade_existing_data

- gives every lab that has no tests yet the SuppAI catalogue at catalogue prices (Tests & prices)
- sets a bookings-per-slot limit on labs that have none
- rebuilds slot booking counts from the existing, not-cancelled orders
- creates any new indexes
"""
import asyncio
from collections import Counter

from app.config import get_settings
from app.db import ensure_indexes, get_db
from app.security import now
from app.services.common import new_id


async def main() -> None:
    db = get_db()
    await ensure_indexes(db)
    t = now()
    catalogue = [c async for c in db.catalog_tests.find({"active": True})]

    labs_seeded = 0
    async for lab in db.labs.find({}):
        if not await db.lab_tests.find_one({"lab_id": lab["_id"]}) and catalogue:
            await db.lab_tests.insert_many([
                {"_id": new_id(), "lab_id": lab["_id"], "code": c["_id"], "name": c["name"],
                 "parameters": c.get("parameters", 1), "price": c["price"], "mrp": c.get("mrp"),
                 "fasting": c.get("fasting", False), "sample_type": c.get("sample_type", "blood"),
                 "report_hours": c.get("report_hours", 24), "home_collection": c.get("home_collection", True),
                 "active": True, "created_at": t, "updated_at": t}
                for c in catalogue
            ])
            labs_seeded += 1
    r = await db.labs.update_many({"slot_capacity": {"$exists": False}},
                                  {"$set": {"slot_capacity": get_settings().default_slot_capacity}})

    counts: Counter = Counter()
    async for o in db.orders.find({"status": {"$ne": "cancelled"}}, {"lab_id": 1, "slot_date": 1, "slot_time": 1}):
        counts[(o["lab_id"], o["slot_date"], o["slot_time"])] += 1
    await db.slot_counts.delete_many({})
    if counts:
        await db.slot_counts.insert_many([
            {"_id": f"{lab}:{day}:{time}", "lab_id": lab, "date": day, "time": time, "count": n}
            for (lab, day, time), n in counts.items()
        ])

    print(f"Tests added for {labs_seeded} lab(s); slot limit set on {r.modified_count} lab(s); "
          f"{len(counts)} booked slot(s) counted.")


if __name__ == "__main__":
    asyncio.run(main())
