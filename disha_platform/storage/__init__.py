"""Portable persistence for the synthetic multi-tenant Disha scale lab."""
from .core import Base,Actor,DomainError
from .patients import Patients
from .jobs import Jobs
from .sessions import Sessions


class Store(Patients,Sessions,Jobs,Base):
    """Use initialize() once before running services; no implicit destructive migrations."""
