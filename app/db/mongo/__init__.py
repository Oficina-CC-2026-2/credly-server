"""MongoDB integration package for auditing and document storage."""
from app.db.mongo.collections import (
    ApprovalAuditCollection,
    InMemoryApprovalAuditCollection,
    InMemoryPolicyAuditCollection,
    MongoApprovalAuditCollection,
    MongoPolicyAuditCollection,
    PolicyAuditCollection,
    get_approval_audit_collection,
    get_policy_audit_collection,
)

__all__ = [
    "ApprovalAuditCollection",
    "InMemoryApprovalAuditCollection",
    "InMemoryPolicyAuditCollection",
    "MongoApprovalAuditCollection",
    "MongoPolicyAuditCollection",
    "PolicyAuditCollection",
    "get_approval_audit_collection",
    "get_policy_audit_collection",
]
