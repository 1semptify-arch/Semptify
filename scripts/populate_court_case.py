"""
Populate a realistic eviction case for court presentation.
Run this to set up a complete case with timeline and defenses.

NOTE (vault-index teardown, 2026-12-12): document seeding was removed — the
server-side documents table no longer exists. Demo documents must go through
the real vault upload flow (VaultUploadService) into the user's own vault.
"""

import asyncio
import sys
from datetime import datetime
from pathlib import Path

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.models import Base, CalendarEvent, TimelineEvent

DATABASE_URL = "sqlite+aiosqlite:///data/semptify.db"

# Realistic eviction case timeline
CASE_DATA = {
    "tenant_name": "Demo Tenant",
    "landlord_name": "ABC Property Management",
    "property_address": "1234 Main Street, Apt 5B, Minneapolis, MN 55401",
    "monthly_rent": 1450.00,
    "lease_start": "2023-06-01",
    "case_number": "27-CV-HC-24-5847",
}

TIMELINE_EVENTS = [
    {
        "event_type": "lease",
        "title": "Lease Signed",
        "description": f"12-month lease signed with {CASE_DATA['landlord_name']} for {CASE_DATA['property_address']}. Monthly rent: ${CASE_DATA['monthly_rent']}",
        "event_date": "2023-06-01",
        "is_evidence": True,
    },
    {
        "event_type": "maintenance",
        "title": "Maintenance Request - HVAC Not Working",
        "description": "Submitted written maintenance request for broken heating system. Temperature in unit dropping below 60°F. No response from landlord.",
        "event_date": "2024-10-15",
        "is_evidence": True,
    },
    {
        "event_type": "maintenance",
        "title": "Follow-up Maintenance Request",
        "description": "Second written request for HVAC repair. Included photos of thermostat showing 55°F. Sent via email and certified mail.",
        "event_date": "2024-10-22",
        "is_evidence": True,
    },
    {
        "event_type": "communication",
        "title": "Landlord Response - Denied Repair",
        "description": "Landlord responded claiming HVAC is 'working fine' despite documented evidence. Refused to send technician.",
        "event_date": "2024-10-25",
        "is_evidence": True,
    },
    {
        "event_type": "payment",
        "title": "November Rent Paid - With Deduction",
        "description": "Paid rent minus $200 for portable heater purchase. Sent letter explaining rent deduction under MN Stat 504B.385 (tenant remedies).",
        "event_date": "2024-11-01",
        "is_evidence": True,
    },
    {
        "event_type": "notice",
        "title": "14-Day Notice to Pay or Quit",
        "description": "Received 14-day notice claiming $200 unpaid rent. Notice did NOT include required statutory language about tenant rights.",
        "event_date": "2024-11-05",
        "is_evidence": True,
    },
    {
        "event_type": "communication",
        "title": "Response to Notice - Disputed Amount",
        "description": "Sent written response disputing notice. Explained rent deduction was lawful under habitability statute. Requested meeting to resolve.",
        "event_date": "2024-11-08",
        "is_evidence": True,
    },
    {
        "event_type": "court",
        "title": "Eviction Summons Filed",
        "description": f"Landlord filed eviction complaint. Case number: {CASE_DATA['case_number']}. Claiming non-payment of $200.",
        "event_date": "2024-11-15",
        "is_evidence": True,
    },
    {
        "event_type": "court",
        "title": "Summons Received",
        "description": "Received summons and complaint via personal service. 7-day deadline to appear and answer.",
        "event_date": "2024-11-18",
        "is_evidence": True,
    },
    {
        "event_type": "court",
        "title": "Answer Filed",
        "description": "Filed Answer with affirmative defenses: (1) Improper notice - missing required language, (2) Habitability defense - rent deduction was lawful, (3) Retaliation - eviction filed within 90 days of maintenance complaints.",
        "event_date": "2024-11-22",
        "is_evidence": True,
    },
    {
        "event_type": "court",
        "title": "Court Hearing Scheduled",
        "description": "Initial hearing scheduled. Judge: Hon. Sarah Mitchell. Courtroom 1856, Hennepin County Government Center.",
        "event_date": "2024-12-02",
        "is_evidence": False,
    },
]

CALENDAR_EVENTS = [
    {
        "title": "🏛️ EVICTION HEARING",
        "description": f"Case: {CASE_DATA['case_number']}\nCourtroom 1856\nHennepin County Government Center\n300 S 6th St, Minneapolis\n\nBring: All evidence, timeline printout, ID",
        "event_date": "2024-12-02",
        "event_time": "09:00",
        "event_type": "court",
        "reminder_sent": False,
    },
    {
        "title": "Prepare Court Documents",
        "description": "Print timeline, organize evidence binder, prepare opening statement",
        "event_date": "2024-12-01",
        "event_time": "18:00",
        "event_type": "deadline",
        "reminder_sent": False,
    },
]



async def populate_database():
    """Populate database with court-ready case data."""
    engine = create_async_engine(DATABASE_URL, echo=False)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with async_session() as session:
        user_id = "open-mode-user"

        # Add timeline events
        print("📅 Adding timeline events...")
        for event_data in TIMELINE_EVENTS:
            event_id = str(uuid.uuid4())
            event = TimelineEvent(
                id=event_id,
                user_id=user_id,
                event_type=event_data["event_type"],
                title=event_data["title"],
                description=event_data["description"],
                event_date=datetime.strptime(event_data["event_date"], "%Y-%m-%d"),
                is_evidence=event_data["is_evidence"],
            )
            session.add(event)

        # Add calendar events
        print("📆 Adding calendar events...")
        for cal_data in CALENDAR_EVENTS:
            cal_id = str(uuid.uuid4())
            event_dt = datetime.strptime(f"{cal_data['event_date']} {cal_data['event_time']}", "%Y-%m-%d %H:%M")
            cal = CalendarEvent(
                id=cal_id,
                user_id=user_id,
                title=cal_data["title"],
                description=cal_data["description"],
                start_datetime=event_dt,
                event_type=cal_data["event_type"],
                is_critical=cal_data["event_type"] == "court",
            )
            session.add(cal)

        await session.commit()
        print("\n✅ Court case populated successfully!")
        print(f"   📅 {len(TIMELINE_EVENTS)} timeline events")
        print(f"   📆 {len(CALENDAR_EVENTS)} calendar events")
        print(f"\n🏛️ Case Number: {CASE_DATA['case_number']}")
        print("📍 Hearing: December 2, 2024 at 9:00 AM")
        print(f"🏠 Property: {CASE_DATA['property_address']}")


if __name__ == "__main__":
    asyncio.run(populate_database())
