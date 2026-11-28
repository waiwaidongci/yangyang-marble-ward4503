from sqlalchemy import JSON, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base


class KitBag(Base):
    """One physical kit bag, or a pool of size-qualified spare pieces.

    ``status`` moves through ``packed`` -> ``broken`` -> ``repaired`` ->
    ``claimed``.  A good bag that is taken apart for spare pieces becomes
    ``dismantled``; its unused pieces stay available to later repairs.  Pieces
    left over from the original sorting are kept in ``stock`` rows.
    """

    __tablename__ = 'kit_bags'
    __table_args__ = (UniqueConstraint('run_id', 'bag_id', name='uq_kit_bag_run_bag'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey('analysis_runs.id'), index=True)
    bag_id: Mapped[str] = mapped_column(String(64))
    group_id: Mapped[str] = mapped_column(String(40))
    origin: Mapped[str] = mapped_column(String(16), default='ready')
    status: Mapped[str] = mapped_column(String(16), index=True)
    original_pieces: Mapped[int] = mapped_column()
    ward_distance: Mapped[float] = mapped_column(default=0.0)
    members: Mapped[list] = mapped_column(JSON, default=list)
    claimed_by: Mapped[int | None] = mapped_column(ForeignKey('accounts.id'), nullable=True)
    claimed_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    updated_at: Mapped[str | None] = mapped_column(String(32), nullable=True)


class RepairTicket(Base):
    """Idempotency record for one replenishment outbound request."""

    __tablename__ = 'repair_tickets'
    __table_args__ = (UniqueConstraint('run_id', 'request_id', name='uq_repair_ticket'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey('analysis_runs.id'), index=True)
    request_id: Mapped[str] = mapped_column(String(80))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey('accounts.id'), nullable=True)
    response: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[str] = mapped_column(String(32))
