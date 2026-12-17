from collections.abc import Mapping
from enum import StrEnum


class Role(StrEnum):
    CUSTOMER = "customer"
    ADMIN = "admin"  # Selves and Spaces Admin
    COORDINATOR = "coordinator"  # Selves and Spaces Coordinator
    CONSULTANT = "consultant"  # consultations (with prescriptions), assessments and therapy; bills assessments
    SPECIALIST = "specialist"  # therapy only
    FELLOW = "fellow"  # therapy only


# The only roles an invitation or role change may grant. Never ADMIN (one exists, fixed at
# bootstrap) and never CUSTOMER (customers sign up themselves).
STAFF_ROLES = (Role.COORDINATOR, Role.CONSULTANT, Role.SPECIALIST, Role.FELLOW)

# Roles that treat clients: same own-clients scoping. Specialists and fellows do therapy only; consultants
# also do consultations (with prescriptions) and assessments.
CLINICIAN_ROLES = (Role.CONSULTANT, Role.SPECIALIST, Role.FELLOW)
CLINICIAN_VALUES = tuple(r.value for r in CLINICIAN_ROLES)

# Consultations and prescriptions: the admin and consultants only.
CONSULTANT_ROLES = (Role.ADMIN, Role.CONSULTANT)
# Assessments are billed (and their invoices issued) under one of these.
BILLING_ROLES = CONSULTANT_ROLES


def roles_from_app_metadata(app_metadata: Mapping | None) -> list[Role]:
    """Known roles from `app_metadata`; users with no (known) role are customers.

    Only `app_metadata` is trusted: it can be written solely with the secret key.
    """
    raw = (app_metadata or {}).get("roles") or []
    roles = [Role(r) for r in raw if r in Role._value2member_map_]
    return roles or [Role.CUSTOMER]
