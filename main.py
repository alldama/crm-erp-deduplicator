import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set

import httpx
from dateutil import parser as date_parser
from fastapi import FastAPI

app = FastAPI(title="CRM + 1C Deduplicator")

CRM_URL = "https://test.ooobs.ru/api/v3/crm"
ERP_URL = "https://test.ooobs.ru/api/v3/erp"
TOKEN = os.getenv("SOURCE_API_TOKEN", "ooobs-task-2026")


def normalize_phone(raw: Any) -> Optional[str]:
    if not raw:
        return None
    digits = re.sub(r"\D+", "", str(raw))
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    if len(digits) == 11 and digits.startswith("7"):
        return f"+{digits}"
    return None


def normalize_email(raw: Any) -> Optional[str]:
    if not raw:
        return None
    val = str(raw).strip().lower()
    if "@" not in val or "." not in val.split("@")[-1]:
        return None
    return val


def parse_dt(val: Any) -> datetime:
    if not val:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        dt = date_parser.parse(str(val))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


def to_float(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    try:
        return float(str(val).replace(" ", "").replace(",", "."))
    except Exception:
        return 0.0


async def fetch_all_pages(client: httpx.AsyncClient, base_url: str) -> List[Dict[str, Any]]:
    page = 1
    total_pages = 1
    all_items: List[Dict[str, Any]] = []
    headers = {"X-Auth-Token": TOKEN}

    while page <= total_pages:
        resp = await client.get(
            base_url,
            params={"page": page, "token": TOKEN},
            headers=headers,
            timeout=30.0,
        )
        resp.raise_for_status()
        data = resp.json()

        items = data.get("items") or []
        all_items.extend(items)

        tp = data.get("total_pages")
        if isinstance(tp, int) and tp >= 1:
            total_pages = tp
        else:
            break
        page += 1

    return all_items


class UnionFind:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


async def process_deduplication() -> Dict[str, Any]:
    async with httpx.AsyncClient() as client:
        crm_raw = await fetch_all_pages(client, CRM_URL)
        erp_raw = await fetch_all_pages(client, ERP_URL)

    crm_fetched = len(crm_raw)
    erp_fetched = len(erp_raw)
    records_dropped = 0

    candidates: List[Dict[str, Any]] = []

    for rec in crm_raw:
        status = str(rec.get("status") or "").strip().lower()
        if status == "spam":
            records_dropped += 1
            continue
        phone = normalize_phone(rec.get("phone"))
        email = normalize_email(rec.get("email"))
        if not phone and not email:
            records_dropped += 1
            continue
        candidates.append({
            "source": "crm",
            "name": (rec.get("name") or "").strip(),
            "phones": {phone} if phone else set(),
            "emails": {email} if email else set(),
            "amount": to_float(rec.get("amount")),
            "dt": parse_dt(rec.get("updated_at")),
        })

    for rec in erp_raw:
        status = str(rec.get("status") or "").strip().lower()
        if status == "spam":
            records_dropped += 1
            continue
        contacts = rec.get("contacts") or {}
        raw_phones = contacts.get("phones") or []
        raw_emails = contacts.get("emails") or []
        phones = {p for p in (normalize_phone(x) for x in raw_phones) if p}
        emails = {e for e in (normalize_email(x) for x in raw_emails) if e}
        if not phones and not emails:
            records_dropped += 1
            continue
        candidates.append({
            "source": "1c",
            "name": (rec.get("full_name") or "").strip(),
            "phones": phones,
            "emails": emails,
            "amount": to_float(rec.get("balance")),
            "dt": parse_dt(rec.get("changed")),
        })

    phone_rec_count: Counter[str] = Counter()
    email_rec_count: Counter[str] = Counter()
    for c in candidates:
        for p in c["phones"]:
            phone_rec_count[p] += 1
        for e in c["emails"]:
            email_rec_count[e] += 1

    service_phones: Set[str] = {p for p, cnt in phone_rec_count.items() if cnt >= 3}
    service_emails: Set[str] = {e for e, cnt in email_rec_count.items() if cnt >= 3}

    for c in candidates:
        c["clean_phones"] = c["phones"] - service_phones
        c["clean_emails"] = c["emails"] - service_emails

    n = len(candidates)
    uf = UnionFind(n)

    phone_to_indices: Dict[str, List[int]] = defaultdict(list)
    email_to_indices: Dict[str, List[int]] = defaultdict(list)

    for idx, c in enumerate(candidates):
        for p in c["clean_phones"]:
            phone_to_indices[p].append(idx)
        for e in c["clean_emails"]:
            email_to_indices[e].append(idx)

    for idxs in phone_to_indices.values():
        for i in range(1, len(idxs)):
            uf.union(idxs[0], idxs[i])

    for idxs in email_to_indices.values():
        for i in range(1, len(idxs)):
            uf.union(idxs[0], idxs[i])

    groups: Dict[int, List[int]] = defaultdict(list)
    for idx in range(n):
        groups[uf.find(idx)].append(idx)

    clients_out: List[Dict[str, Any]] = []
    duplicates_merged = 0

    for idxs in groups.values():
        if len(idxs) > 1:
            duplicates_merged += len(idxs) - 1

        total_amount = sum(candidates[i]["amount"] for i in idxs)
        best_rec = max(
            (candidates[i] for i in idxs if candidates[i]["name"]),
            key=lambda x: x["dt"],
            default=candidates[idxs[0]],
        )

        all_phones = sorted({p for i in idxs for p in candidates[i]["clean_phones"]})
        all_emails = sorted({e for i in idxs for e in candidates[i]["clean_emails"]})
        sources = sorted({candidates[i]["source"] for i in idxs})

        amount_val = int(total_amount) if total_amount.is_integer() else round(total_amount, 2)

        clients_out.append({
            "name": best_rec["name"],
            "phones": all_phones,
            "emails": all_emails,
            "amount": amount_val,
            "sources": sources,
        })

    service_contacts_list = sorted(service_phones) + sorted(service_emails)

    return {
        "clients": clients_out,
        "stats": {
            "crm_fetched": crm_fetched,
            "erp_fetched": erp_fetched,
            "records_dropped": records_dropped,
            "duplicates_merged": duplicates_merged,
            "unique_clients": len(clients_out),
        },
        "_debug_service_contacts": service_contacts_list,
    }


@app.get("/")
@app.get("/result")
async def get_result() -> Dict[str, Any]:
    return await process_deduplication()
