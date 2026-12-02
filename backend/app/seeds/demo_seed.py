"""Idempotent, non-production demo seed script with zero hardcoded passwords."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.database import create_db_engine, run_locked_write_transaction
from app.core.password_policy import validate_password_policy
from app.core.security import Argon2PasswordService
from app.core.types import quantize_fx_rate, quantize_money, utc_now
from app.models.audit import AuditActorType, AuditEventCategory
from app.models.department import Department
from app.models.document import DocumentType
from app.models.policy import PolicyChunk, PolicyDocument, PolicyLanguage
from app.models.procurement import (
    CurrencyCode,
    DepartmentBudget,
    FXRate,
    PolicyRule,
    PolicyRuleType,
    Vendor,
    VendorStatus,
)
from app.models.user import Role, User
from app.schemas.policy import AIPrecheckGateConfig, PolicySectionInput
from app.services.audit_service import AuditService
from app.services.policy_chunking import prepare_policy_chunks_from_sections
from app.services.precheck_gate import POL_AI_PRECHECK_RULE_CODE

_DEMO_DEPARTMENTS = (
    ("ENG", "Engineering", "CC-100"),
    ("FIN", "Finance", "CC-200"),
    ("PROC", "Procurement", "CC-300"),
)

_DEMO_USERS = (
    ("employee.eng@copilot-demo.example", "Ayse Demir", Role.EMPLOYEE, "ENG"),
    ("manager.eng@copilot-demo.example", "Mehmet Kaya", Role.DEPARTMENT_MANAGER, "ENG"),
    ("employee.fin@copilot-demo.example", "Zeynep Yildiz", Role.EMPLOYEE, "FIN"),
    ("manager.fin@copilot-demo.example", "Can Aydin", Role.DEPARTMENT_MANAGER, "FIN"),
    ("procurement@copilot-demo.example", "Elif Sahin", Role.PROCUREMENT_OFFICER, "PROC"),
    ("finance@copilot-demo.example", "Burak Celik", Role.FINANCE_OFFICER, "FIN"),
    ("admin@copilot-demo.example", "Deniz Arslan", Role.SYSTEM_ADMIN, "ENG"),
)


@dataclass(frozen=True)
class SeededCredential:
    email: str
    role: str
    department_code: str
    temporary_password: str


@dataclass(frozen=True)
class DemoSeedSummary:
    created_departments: int
    created_users: int
    skipped_existing: int
    credentials: tuple[SeededCredential, ...]


@dataclass(frozen=True)
class Phase3SeedSummary:
    created_fx_rates: int
    created_vendors: int
    created_budgets: int
    created_policy_rules: int
    skipped_existing: int


@dataclass(frozen=True)
class Phase5PolicySeedSummary:
    created_policy_documents: int
    created_policy_chunks: int
    created_precheck_gate: int
    skipped_existing: int


def _resolve_seed_password(
    settings: Settings,
    *,
    password_override: str | None,
    email: str,
    full_name: str,
) -> str:
    candidate = password_override
    if candidate is None and settings.DEMO_SEED_PASSWORD is not None:
        env_pw = settings.DEMO_SEED_PASSWORD.get_secret_value()
        if env_pw.strip():
            candidate = env_pw

    if candidate is None:
        candidate = f"demo-{secrets.token_urlsafe(15)}"

    validate_password_policy(candidate, email=email, full_name=full_name)
    return candidate


def seed_demo_data(
    settings: Settings,
    *,
    password_override: str | None = None,
) -> DemoSeedSummary:
    """Populate synthetic departments and 5-role demo accounts idempotently.

    Refuses to run when APP_ENV == 'production'. Never embeds hardcoded passwords in code.
    """
    if settings.APP_ENV == "production":
        raise RuntimeError("Demo seed script is forbidden in production environment.")

    engine = create_db_engine(
        settings.DATABASE_URL, busy_timeout_ms=settings.SQLITE_BUSY_TIMEOUT_MS
    )
    password_service = Argon2PasswordService(
        memory_cost=settings.ARGON2_MEMORY_COST,
        time_cost=settings.ARGON2_TIME_COST,
        parallelism=settings.ARGON2_PARALLELISM,
        max_concurrent=settings.ARGON2_MAX_CONCURRENT,
        acquire_timeout_sec=settings.ARGON2_ACQUIRE_TIMEOUT_SEC,
    )

    try:
        # Prepare hashes outside the SQLite write transaction lock
        prepared_users: list[tuple[str, str, Role, str, str, str]] = []
        for email, full_name, role, dept_code in _DEMO_USERS:
            raw_pw = _resolve_seed_password(
                settings,
                password_override=password_override,
                email=email,
                full_name=full_name,
            )
            pw_hash = password_service.hash_password(raw_pw)
            prepared_users.append((email, full_name, role, dept_code, raw_pw, pw_hash))

        def _seed_tx(tx_db: Session) -> DemoSeedSummary:
            dept_map: dict[str, Department] = {}
            created_depts = 0
            created_users = 0
            skipped = 0
            issued_creds: list[SeededCredential] = []

            for code, name, cost_center in _DEMO_DEPARTMENTS:
                dept = tx_db.execute(
                    select(Department).where(Department.code == code)
                ).scalar_one_or_none()
                if dept is None:
                    dept = Department(
                        code=code,
                        name=name,
                        cost_center=cost_center,
                        is_active=True,
                    )
                    tx_db.add(dept)
                    tx_db.flush()
                    created_depts += 1
                    AuditService.record_in_tx(
                        tx_db,
                        event_category=AuditEventCategory.IDENTITY_ADMIN,
                        event_type="DEMO_SEED_DEPARTMENT_CREATED",
                        actor_type=AuditActorType.SYSTEM,
                        actor_id=None,
                        actor_role=None,
                        entity_type="department",
                        entity_id=str(dept.id),
                        payload={"code": code, "name": name},
                        correlation_id="demo-seed",
                    )
                else:
                    skipped += 1
                dept_map[code] = dept

            for email, full_name, role, dept_code, raw_pw, pw_hash in prepared_users:
                existing_user = tx_db.execute(
                    select(User).where(User.email == email)
                ).scalar_one_or_none()
                if existing_user is not None:
                    skipped += 1
                    continue

                dept = dept_map[dept_code]
                user = User(
                    email=email,
                    full_name=full_name,
                    password_hash=pw_hash,
                    role=role.value,
                    department_id=dept.id,
                    is_active=True,
                    token_version=1,
                )
                tx_db.add(user)
                tx_db.flush()
                created_users += 1
                issued_creds.append(
                    SeededCredential(
                        email=email,
                        role=role.value,
                        department_code=dept_code,
                        temporary_password=raw_pw,
                    )
                )
                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.IDENTITY_ADMIN,
                    event_type="DEMO_SEED_USER_CREATED",
                    actor_type=AuditActorType.SYSTEM,
                    actor_id=None,
                    actor_role=None,
                    entity_type="user",
                    entity_id=str(user.id),
                    payload={
                        "email": email,
                        "role": role.value,
                        "department_code": dept_code,
                    },
                    correlation_id="demo-seed",
                )

            return DemoSeedSummary(
                created_departments=created_depts,
                created_users=created_users,
                skipped_existing=skipped,
                credentials=tuple(issued_creds),
            )

        return run_locked_write_transaction(
            engine,
            _seed_tx,
            retry_attempts=settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )
    finally:
        engine.dispose()


_DEMO_FX_RATES = (
    ("USD", "TRY", Decimal("34.500000"), "DEMO_CBRT"),
    ("EUR", "TRY", Decimal("37.200000"), "DEMO_CBRT"),
)

_DEMO_VENDORS = (
    (
        "Anadolu Bilisim A.S.",
        "1111111111",
        VendorStatus.APPROVED,
        CurrencyCode.TRY,
        "Onayli BT donanim ve sunucu tedarikcisi.",
    ),
    (
        "Bulut Ofis Tedarik Ltd.",
        "2222222222",
        VendorStatus.APPROVED,
        CurrencyCode.USD,
        "Onayli kurumsal yazilim ve bulut lisans tedarikcisi.",
    ),
    (
        "Yeni Nesil Danismanlik",
        "3333333333",
        VendorStatus.UNVERIFIED,
        CurrencyCode.TRY,
        "Henuz tedarik dogrulamasi tamamlanmamis tedarikci.",
    ),
    (
        "Kara Liste Lojistik A.S.",
        "9999999999",
        VendorStatus.BLOCKED,
        CurrencyCode.TRY,
        "Uyum ihlali nedeniyle bloklanmis tedarikci.",
    ),
)

_DEMO_BUDGETS = (
    ("ENG", "IT_EQUIPMENT", Decimal("250000.00")),
    ("ENG", "SOFTWARE_LICENSE", Decimal("120000.00")),
    ("FIN", "CONSULTING", Decimal("180000.00")),
    ("PROC", "OFFICE_SUPPLIES", Decimal("75000.00")),
)

_DEMO_POLICY_RULES = (
    (
        "QUOTE_THRESHOLDS",
        "Teklif Sayisi Esikleri",
        PolicyRuleType.QUOTE_THRESHOLDS,
        {"quote_tier_1_max": "25000.00", "quote_tier_2_max": "100000.00"},
    ),
    (
        "BUDGET_WARNING",
        "Dusuk Butce Uyarisi Esigi",
        PolicyRuleType.BUDGET_WARNING,
        {"budget_warning_remaining_pct": "0.10"},
    ),
    (
        "SPLIT_PURCHASE",
        "Bolunmus Alim Tespit Penceresi",
        PolicyRuleType.SPLIT_PURCHASE,
        {"split_purchase_window_days": 7},
    ),
    (
        "FX_STALENESS",
        "Kur Gecerlilik Suresi",
        PolicyRuleType.FX_STALENESS,
        {"fx_staleness_days": 30},
    ),
)


def seed_phase3_reference_data(settings: Settings) -> Phase3SeedSummary:
    """Populate synthetic FX rates, vendors, budgets, and policy rules idempotently."""
    if settings.APP_ENV == "production":
        raise RuntimeError("Demo seed script is forbidden in production environment.")

    engine = create_db_engine(
        settings.DATABASE_URL, busy_timeout_ms=settings.SQLITE_BUSY_TIMEOUT_MS
    )
    try:
        def _seed_p3_tx(tx_db: Session) -> Phase3SeedSummary:
            today = utc_now().date()
            fiscal_year = today.year
            fiscal_quarter = ((today.month - 1) // 3) + 1

            depts = {
                d.code: d
                for d in tx_db.execute(select(Department)).scalars().all()
            }
            if not depts:
                raise RuntimeError(
                    "Departments must be seeded before Phase 3 reference data."
                )

            users_by_role: dict[str, User] = {}
            any_user: User | None = None
            for u in tx_db.execute(select(User)).scalars().all():
                any_user = any_user or u
                users_by_role.setdefault(u.role, u)
            if any_user is None:
                raise RuntimeError(
                    "Users must be seeded before Phase 3 reference data."
                )

            finance_actor = users_by_role.get(Role.FINANCE_OFFICER.value, any_user)
            proc_actor = users_by_role.get(Role.PROCUREMENT_OFFICER.value, any_user)
            admin_actor = users_by_role.get(Role.SYSTEM_ADMIN.value, any_user)

            created_fx = 0
            created_vendors = 0
            created_budgets = 0
            created_rules = 0
            skipped = 0

            for from_cur, to_cur, rate_val, source in _DEMO_FX_RATES:
                existing_fx = tx_db.execute(
                    select(FXRate).where(
                        FXRate.from_currency == from_cur,
                        FXRate.to_currency == to_cur,
                        FXRate.effective_date == today,
                    )
                ).scalar_one_or_none()
                if existing_fx is not None:
                    skipped += 1
                    continue
                tx_db.add(
                    FXRate(
                        from_currency=from_cur,
                        to_currency=to_cur,
                        rate=quantize_fx_rate(rate_val),
                        effective_date=today,
                        source=source,
                        created_by=finance_actor.id,
                    )
                )
                created_fx += 1

            for name, tax_id, status_enum, cur_enum, notes in _DEMO_VENDORS:
                existing_vendor = tx_db.execute(
                    select(Vendor).where(Vendor.tax_id == tax_id)
                ).scalar_one_or_none()
                if existing_vendor is not None:
                    skipped += 1
                    continue
                tx_db.add(
                    Vendor(
                        name=name,
                        tax_id=tax_id,
                        status=status_enum.value,
                        default_currency=cur_enum.value,
                        notes=notes,
                        created_by=proc_actor.id,
                    )
                )
                created_vendors += 1

            for dept_code, category, allocated in _DEMO_BUDGETS:
                dept = depts.get(dept_code)
                if dept is None:
                    continue
                existing_budget = tx_db.execute(
                    select(DepartmentBudget).where(
                        DepartmentBudget.department_id == dept.id,
                        DepartmentBudget.fiscal_year == fiscal_year,
                        DepartmentBudget.fiscal_quarter == fiscal_quarter,
                        DepartmentBudget.category == category,
                    )
                ).scalar_one_or_none()
                if existing_budget is not None:
                    skipped += 1
                    continue
                tx_db.add(
                    DepartmentBudget(
                        department_id=dept.id,
                        fiscal_year=fiscal_year,
                        fiscal_quarter=fiscal_quarter,
                        category=category,
                        currency=settings.BASE_CURRENCY,
                        allocated_amount=quantize_money(allocated),
                        committed_amount=Decimal("0.00"),
                        spent_amount=Decimal("0.00"),
                        version=1,
                    )
                )
                created_budgets += 1

            for rule_code, name, rule_type, config in _DEMO_POLICY_RULES:
                existing_rule = tx_db.execute(
                    select(PolicyRule).where(PolicyRule.rule_code == rule_code)
                ).scalar_one_or_none()
                if existing_rule is not None:
                    skipped += 1
                    continue
                tx_db.add(
                    PolicyRule(
                        rule_code=rule_code,
                        name=name,
                        version=1,
                        rule_type=rule_type.value,
                        config_json=json.dumps(
                            config, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                        ),
                        is_active=True,
                        updated_by=admin_actor.id,
                    )
                )
                created_rules += 1

            tx_db.flush()
            if created_fx or created_vendors or created_budgets or created_rules:
                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.BUSINESS_OPERATIONS,
                    event_type="DEMO_SEED_PHASE3_CREATED",
                    actor_type=AuditActorType.SYSTEM,
                    actor_id=None,
                    actor_role=None,
                    entity_type="phase3_reference_data",
                    entity_id=f"{fiscal_year}-Q{fiscal_quarter}",
                    payload={
                        "created_fx_rates": created_fx,
                        "created_vendors": created_vendors,
                        "created_budgets": created_budgets,
                        "created_policy_rules": created_rules,
                    },
                    correlation_id="demo-seed",
                )

            return Phase3SeedSummary(
                created_fx_rates=created_fx,
                created_vendors=created_vendors,
                created_budgets=created_budgets,
                created_policy_rules=created_rules,
                skipped_existing=skipped,
            )

        return run_locked_write_transaction(
            engine,
            _seed_p3_tx,
            retry_attempts=settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )
    finally:
        engine.dispose()


def seed_phase5_policy_data(settings: Settings) -> Phase5PolicySeedSummary:
    """Populate default inactive POL-AI-PRECHECK and bilingual company policies idempotently."""
    if settings.APP_ENV == "production":
        raise RuntimeError("Demo seed script is forbidden in production environment.")

    sample_policies: tuple[
        tuple[str, str, PolicyLanguage, date, tuple[tuple[str, str, str], ...]], ...
    ] = (
        (
            "POL-PROC-TR-001",
            "Kurumsal Satın Alma ve Bölünmüş Alım Kontrol Politikası",
            PolicyLanguage.TR,
            date(2026, 1, 1),
            (
                (
                    "Madde 3.1",
                    "Teklif Toplama Eşikleri",
                    "25.000 TRY üzeri alımlarda en az 2 teklif, 100.000 TRY üzeri alımlarda "
                    "en az 3 geçerli teklif belgesi eklenmelidir.",
                ),
                (
                    "Madde 3.2",
                    "Bölünmüş Alım ve Bütçe Denetimi",
                    "Aynı kategori veya tedarikçiye 7 günlük pencerede yapılan bölünmüş alım "
                    "talepleri birleştirilerek onay zinciri ve departman bütçesi denetlenir.",
                ),
            ),
        ),
        (
            "POL-PROC-EN-001",
            "Enterprise Procurement Documentation and Verification Policy",
            PolicyLanguage.EN,
            date(2026, 1, 1),
            (
                (
                    "Section 2.1",
                    "Mandatory Supplier Quote and Tax Verification",
                    "All purchase requests above tier thresholds must attach legible quotes "
                    "displaying supplier tax ID, currency, VAT rate, and grand total.",
                ),
                (
                    "Section 2.2",
                    "Human-in-the-Loop Budget Authority",
                    "AI extractions and policy citations are strictly advisory; only authorized "
                    "human approvers may commit departmental budget or finalize requests.",
                ),
            ),
        ),
    )

    engine = create_db_engine(
        settings.DATABASE_URL, busy_timeout_ms=settings.SQLITE_BUSY_TIMEOUT_MS
    )
    try:
        def _seed_p5_tx(tx_db: Session) -> Phase5PolicySeedSummary:
            users_by_role = {
                u.role: u
                for u in tx_db.execute(select(User)).scalars().all()
            }
            admin_actor = users_by_role.get(Role.SYSTEM_ADMIN.value) or next(
                iter(users_by_role.values()), None
            )
            if admin_actor is None:
                raise RuntimeError("Users must be seeded before Phase 5 policy data.")

            now = utc_now()
            created_docs = 0
            created_chunks = 0
            created_gate = 0
            skipped = 0

            existing_gate = tx_db.execute(
                select(PolicyRule).where(PolicyRule.rule_code == POL_AI_PRECHECK_RULE_CODE)
            ).scalar_one_or_none()
            if existing_gate is None:
                gate_cfg = AIPrecheckGateConfig(
                    min_base_amount=Decimal("0.00"),
                    required_doc_types=[DocumentType.QUOTE],
                )
                tx_db.add(
                    PolicyRule(
                        rule_code=POL_AI_PRECHECK_RULE_CODE,
                        name="AI Belge Ön Kontrol Kapısı (Varsayılan Kapalı)",
                        version=1,
                        rule_type=PolicyRuleType.AI_PRECHECK_GATE.value,
                        config_json=gate_cfg.to_canonical_json(),
                        is_active=settings.AI_PRECHECK_GATE_DEFAULT_ACTIVE,
                        updated_by=admin_actor.id,
                        created_at=now,
                        updated_at=now,
                    )
                )
                tx_db.flush()
                created_gate = 1
                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.IDENTITY_ADMIN,
                    event_type="DEMO_SEED_PRECHECK_GATE_CREATED",
                    actor_type=AuditActorType.SYSTEM,
                    actor_id=None,
                    actor_role=None,
                    entity_type="policy_rule",
                    entity_id=POL_AI_PRECHECK_RULE_CODE,
                    payload={"is_active": settings.AI_PRECHECK_GATE_DEFAULT_ACTIVE},
                    correlation_id="demo-seed",
                )
            else:
                skipped += 1

            for pcode, title, lang, eff_date, raw_sections in sample_policies:
                existing_doc = tx_db.execute(
                    select(PolicyDocument).where(PolicyDocument.policy_code == pcode).limit(1)
                ).scalar_one_or_none()
                if existing_doc is not None:
                    skipped += 1
                    continue

                sec_inputs = [
                    PolicySectionInput(section_ref=ref, heading=head, content=body)
                    for ref, head, body in raw_sections
                ]
                prepared = prepare_policy_chunks_from_sections(
                    policy_code=pcode,
                    sections=sec_inputs,
                )
                doc = PolicyDocument(
                    policy_code=pcode,
                    version=1,
                    title=title,
                    language=lang.value,
                    effective_date=eff_date,
                    department_id=None,
                    is_active=True,
                    superseded_at=None,
                    sha256_hash=prepared.content_sha256,
                    created_by=admin_actor.id,
                    created_at=now,
                )
                tx_db.add(doc)
                tx_db.flush()
                created_docs += 1
                for ch in prepared.chunks:
                    tx_db.add(
                        PolicyChunk(
                            policy_document_id=doc.id,
                            policy_code=pcode,
                            policy_version=1,
                            section_ref=ch.section_ref,
                            heading=ch.heading,
                            content=ch.content,
                            search_text_normalized=ch.search_text_normalized,
                            chunk_sha256=ch.chunk_sha256,
                            language=lang.value,
                            chunk_order=ch.chunk_order,
                            is_active=True,
                            created_at=now,
                        )
                    )
                    created_chunks += 1
                tx_db.flush()
                AuditService.record_in_tx(
                    tx_db,
                    event_category=AuditEventCategory.IDENTITY_ADMIN,
                    event_type="DEMO_SEED_POLICY_CREATED",
                    actor_type=AuditActorType.SYSTEM,
                    actor_id=None,
                    actor_role=None,
                    entity_type="policy_document",
                    entity_id=str(doc.id),
                    payload={"policy_code": pcode, "version": 1},
                    correlation_id="demo-seed",
                )

            return Phase5PolicySeedSummary(
                created_policy_documents=created_docs,
                created_policy_chunks=created_chunks,
                created_precheck_gate=created_gate,
                skipped_existing=skipped,
            )

        return run_locked_write_transaction(
            engine,
            _seed_p5_tx,
            retry_attempts=settings.SQLITE_AUDIT_RETRY_ATTEMPTS,
        )
    finally:
        engine.dispose()


def main() -> None:
    """CLI entrypoint printing one-time generated demo passwords only to stdout."""
    settings = get_settings()
    summary = seed_demo_data(settings)
    p3_summary = seed_phase3_reference_data(settings)
    print(  # noqa: T201
        f"Demo seed complete: created_departments={summary.created_departments}, "
        f"created_users={summary.created_users}, skipped_existing={summary.skipped_existing}"
    )
    print(  # noqa: T201
        f"Phase 3 reference seed complete: created_fx_rates={p3_summary.created_fx_rates}, "
        f"created_vendors={p3_summary.created_vendors}, "
        f"created_budgets={p3_summary.created_budgets}, "
        f"created_policy_rules={p3_summary.created_policy_rules}, "
        f"skipped_existing={p3_summary.skipped_existing}"
    )
    if summary.credentials:
        print("One-time credentials (save locally; not written to logs):")  # noqa: T201
        for cred in summary.credentials:
            print(  # noqa: T201
                f"  - {cred.email} [{cred.role} / {cred.department_code}]: "
                f"{cred.temporary_password}"
            )


if __name__ == "__main__":
    main()
