"""Complete three synthetic benchmark orders for the dashboard.

Run from backend/: python -m seed.seed_benchmark_installs
The selected customers come from seed_benchmark. Rerunning is safe.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

import app.models_registry  # noqa: F401 - register ORM models
from app.core.db import get_engine
from app.modules.billing import service as billing
from app.modules.catalog.models import Product
from app.modules.deliveries import service as deliveries
from app.modules.deliveries.models import Delivery, DeliveryLine, DeliveryScan
from app.modules.installs import service as installs
from app.modules.installs.models import InstallJob, InstallStatus
from app.modules.installs.schemas import InstallCompletion, InstallSchedule
from app.modules.inventory.models import SerialUnit
from app.modules.orders import service as orders
from app.modules.orders.models import Order, OrderStatus
from app.modules.users.models import Customer, Role, User


CUSTOMER_EMAILS = (
    "benchmark+0017@sunpower.test",
    "benchmark+0018@sunpower.test",
    "benchmark+0417@sunpower.test",
)
SAMPLE_PHOTO = "/solar-array.jpg"
SAMPLE_SIGNATURE = "/sample-signature.svg"


def complete_benchmark_installs(db: Session) -> list[tuple[str, int]]:
    staff = {user.role: user for user in db.scalars(select(User).where(User.active.is_(True)))}
    for role in (Role.CREW, Role.WAREHOUSE, Role.SALES):
        if role not in staff:
            raise RuntimeError(f"An active {role.value} user is required.")

    now = datetime.now(UTC).replace(microsecond=0)
    completed = []
    for index, email in enumerate(CUSTOMER_EMAILS):
        order = db.scalar(
            select(Order).join(Customer, Customer.id == Order.customer_id)
            .where(Customer.email == email).with_for_update()
        )
        if order is None:
            raise RuntimeError(f"Benchmark order for {email} is missing; run seed.seed_benchmark first.")
        existing_job = db.scalar(select(InstallJob).where(InstallJob.order_id == order.id))
        if existing_job is not None and existing_job.status == InstallStatus.ACCEPTED:
            continue
        if order.status != OrderStatus.DRAFT or existing_job is not None:
            raise RuntimeError(f"{order.number} has already entered the workflow; inspect it before rerunning.")

        billing.record_payment(
            db, order_id=order.id, amount_paise=order.total_paise,
            method="BANK", user_id=staff[Role.SALES].id,
            reference=f"BENCH-INSTALL-{index + 1:02d}",
        )
        orders.confirm(db, order.id)
        billing.create_order_invoice(db, order.id)

        delivery = db.scalar(select(Delivery).where(Delivery.order_id == order.id))
        for line in db.scalars(select(DeliveryLine).where(DeliveryLine.delivery_id == delivery.id)):
            product = db.get(Product, line.product_id)
            if not product.tracks_serial:
                continue
            serials = list(db.scalars(
                select(SerialUnit).where(
                    SerialUnit.product_id == product.id,
                    SerialUnit.status == "IN_STOCK",
                    SerialUnit.delivery_id.is_(None),
                    SerialUnit.id.not_in(select(DeliveryScan.serial_unit_id)),
                ).order_by(SerialUnit.id).limit(line.qty_required)
            ))
            if len(serials) != line.qty_required:
                raise RuntimeError(f"Not enough available {product.sku} serials for {order.number}.")
            for serial in serials:
                deliveries.scan_serial(db, delivery.id, serial.serial_no, staff[Role.WAREHOUSE].id)
        deliveries.dispatch(db, delivery.id, vehicle="BENCHMARK-DEMO")
        deliveries.complete(db, delivery.id, delivered_by_id=staff[Role.WAREHOUSE].id)

        job = db.scalar(select(InstallJob).where(InstallJob.order_id == order.id))
        started_at = now - timedelta(hours=3 - index)
        finished_at = started_at + timedelta(minutes=45)
        installs.schedule(db, job.id, InstallSchedule(
            crew_lead_id=staff[Role.CREW].id, crew_ids=[],
            scheduled_start=started_at, scheduled_end=started_at + timedelta(hours=1),
        ))
        installs.start(db, job.id, staff[Role.CREW])
        job = installs.working_job(db, job.id, staff[Role.CREW])
        installs.attach_photo(db, job, SAMPLE_PHOTO, "Synthetic benchmark installation photo")
        installs.complete(db, job, InstallCompletion(
            started_at=started_at, finished_at=finished_at,
            system_kw=1.0, signed_by_name="Sample signature for demo data",
            test_notes="Synthetic benchmark installation; generation test passed.",
        ), SAMPLE_SIGNATURE)
        installs.accept(db, job.id, staff[Role.CREW])
        completed.append((order.number, job.id))
    return completed


def main() -> None:
    with Session(get_engine()) as db, db.begin():
        completed = complete_benchmark_installs(db)
    if completed:
        print("Completed benchmark installations:", completed)
    else:
        print("All three benchmark installations are already complete.")


if __name__ == "__main__":
    main()
