from dataclasses import dataclass

from services.ingestion.photos import BookingPhoto


@dataclass(frozen=True)
class JailBookingRecord:
    source_record_id: str
    person_name: str
    age: int | None
    booking_number: str
    booking_at: str | None
    charges_summary: str
    source_url: str | None = None
    photo: BookingPhoto | None = None
