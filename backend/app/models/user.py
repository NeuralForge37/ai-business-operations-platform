"""User ORM model and canonical 5-role enumeration."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.types import UTCDateTime
from app.models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.department import Department


class Role(StrEnum):
    """Supported enterprise roles for RBAC, scoping, and Segregation of Duties."""

    EMPLOYEE = "employee"
    DEPARTMENT_MANAGER = "department_manager"
    PROCUREMENT_OFFICER = "procurement_officer"
    FINANCE_OFFICER = "finance_officer"
    HR_OFFICER = "hr_officer"
    SYSTEM_ADMIN = "system_admin"


class User(TimestampMixin, Base):
    """Application user account with Argon2id password hash and lockout tracking."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "role IN ('employee', 'department_manager', 'procurement_officer', "
            "'finance_officer', 'hr_officer', 'system_admin')",
            name="ck_users_valid_role",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    full_name: Mapped[str] = mapped_column(String(150), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    department_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    failed_login_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    department: Mapped[Department] = relationship("Department", lazy="selectin")
