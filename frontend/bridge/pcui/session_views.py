"""Read-only session presentation. Progress is evidence, never an agent liveness claim.

Completion (R0-6):
- A session reaches ``done`` only via an explicit ``delivery`` artifact authored at the current
  session revision (bound to its final result artifact hash when named), OR via a legacy
  ``answer-audit`` artifact for read-only backwards compatibility with older workspaces.
- Any subsequent work artifact (``review``, ``trial``, ``draft``, ``team``, ``diagnose``,
  ``context``, ``frame``, ``slate``, ``tune-result``, etc.) or reader turn (``decision``,
  ``intake-answer``) supersedes the previous completion and moves the session back to active.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any


def _document(payload) -> dict:
    try:
        doc = json.loads(payload) if payload else None
        return doc if isinstance(doc, dict) else {}
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return {}


# States that wait on the reader rather than the assistant.
NEEDS_READER = {"awaiting", "questions", "needs_changes"}
DELIVERY_STATUSES = {"delivered", "needs_changes"}
DELIVERABLE_KINDS = ("draft", "trial", "review", "diagnose", "tune-result", "slate")


def _latest_deliverable_kind(session: dict[str, Any], heads: dict[str, Any]) -> str | None:
    """Pick the most recently appended deliverable kind from the ledger when available,
    falling back to DELIVERABLE_KINDS order when only `heads` is supplied."""
    ledger = session.get("ledger")
    if isinstance(ledger, list) and ledger:
        for entry in sorted(
            (e for e in ledger if isinstance(e, dict)),
            key=lambda e: int(e.get("sequence") or -1),
            reverse=True,
        ):
            kind = entry.get("kind")
            if isinstance(kind, str) and kind in DELIVERABLE_KINDS and heads.get(kind) == entry.get("artifactHash"):
                return kind
    for candidate in DELIVERABLE_KINDS:
        if heads.get(candidate):
            return candidate
    return None


def build_delivery_payload(session: dict[str, Any], *, target_kind: str | None = None,
                           summary: str = "", status: str = "delivered") -> dict[str, Any]:
    """Construct an explicit session ``delivery`` artifact bound to the session's current
    revision and final deliverable artifact hash. Refuses empty sessions with no deliverable."""
    if status not in DELIVERY_STATUSES:
        raise ValueError(f"delivery status must be one of {sorted(DELIVERY_STATUSES)}")
    heads = session.get("heads") if isinstance(session.get("heads"), dict) else {}
    chosen_kind = target_kind if target_kind is not None else _latest_deliverable_kind(session, heads)
    if not chosen_kind:
        raise ValueError("session has no deliverable artifact to bind to delivery")
    if chosen_kind not in DELIVERABLE_KINDS:
        raise ValueError(f"delivery target_kind must be one of {list(DELIVERABLE_KINDS)}")
    target_hash = heads.get(chosen_kind)
    if not isinstance(target_hash, str) or not target_hash:
        raise ValueError(f"session has no {chosen_kind!r} artifact to bind to delivery")
    out: dict[str, Any] = {
        "status": status,
        "sourceRevision": int(session.get("revision") or 0),
        "deliveredAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "targetKind": chosen_kind,
        "targetHash": target_hash,
    }
    if isinstance(summary, str) and summary.strip():
        out["summary"] = summary.strip()
    return out


def validate_delivery_payload(delivery: Any, *, heads: dict[str, Any], expected_revision: int) -> str | None:
    """Return an error message when a delivery payload is unbound or stale, else None."""
    if not isinstance(delivery, dict):
        return "delivery payload must be a JSON object"
    if delivery.get("status") not in DELIVERY_STATUSES:
        return f"delivery status must be one of {sorted(DELIVERY_STATUSES)}"
    tk = delivery.get("targetKind")
    th = delivery.get("targetHash")
    if not isinstance(tk, str) or tk not in DELIVERABLE_KINDS:
        return f"delivery targetKind must be one of {list(DELIVERABLE_KINDS)}"
    if not isinstance(th, str) or not th or heads.get(tk) != th:
        return f"delivery targetHash does not match current head for {tk!r}"
    src_rev = delivery.get("sourceRevision")
    if type(src_rev) is not int or src_rev != expected_revision:
        return f"delivery sourceRevision ({src_rev!r}) does not match expected revision ({expected_revision})"
    return None


def _delivery_bound_valid(delivery: dict, heads: dict, delivery_seq: int) -> bool:
    """Delivery certifies completion ONLY when bound to a real deliverable head at its exact revision."""
    return validate_delivery_payload(delivery, heads=heads, expected_revision=delivery_seq) is None


def session_view(row) -> dict:
    heads = json.loads(row["heads_json"])
    delivery = _document(row["delivery_payload"])
    audit = _document(row["audit_payload"])
    checkpoint = _document(row["checkpoint_payload"])
    intake = _document(row["intake_payload"])
    latest_work = max(
        row["build_seq"], row["checkpoint_seq"], row["decision_seq"],
        row["intake_seq"], row["intake_answer_seq"],
    )
    delivery_seq = row["delivery_seq"]
    audit_seq = row["audit_seq"]
    delivery_current = (
        delivery_seq >= 0
        and delivery_seq > max(latest_work, audit_seq)
        and _delivery_bound_valid(delivery, heads, delivery_seq)
    )
    # Historical answer-audit remains read-only compatible for older workspaces.
    legacy_audit_current = audit_seq >= 0 and audit_seq > max(latest_work, delivery_seq)
    # An open intake batch the assistant has not moved past and the reader has not answered here
    # (an answer given in conversation shows up as the assistant's next artifact instead).
    questions_open = row["intake_seq"] >= 0 and row["intake_seq"] > max(
        row["intake_answer_seq"], row["build_seq"], row["checkpoint_seq"],
        delivery_seq, audit_seq,
    ) and intake.get("done") is False and bool(intake.get("batch"))

    if (delivery_current and delivery.get("status") == "delivered") \
            or (legacy_audit_current and audit.get("pass") is True):
        state = "done"
    elif row["checkpoint_seq"] >= 0 and row["decision_seq"] < row["checkpoint_seq"] \
            and checkpoint.get("pause") is True:
        state = "awaiting"
    elif questions_open:
        state = "questions"
    elif (delivery_current and delivery.get("status") == "needs_changes") \
            or (legacy_audit_current and audit.get("pass") is False):
        state = "needs_changes"
    elif "draft" in heads:
        state = "review"
    else:
        state = "progress" if row["revision"] else "idle"
    view = {"id": row["id"], "createdAt": row["created_at"], "updatedAt": row["updated_at"],
            "revision": row["revision"], "heads": heads,
            "meta": _document(row["meta_json"]), "state": state,
            "archived": row["archived_at"] is not None}
    if row["last_kind"]:
        view["lastKind"] = row["last_kind"]
    if row["flag_title"]:
        view["title"] = row["flag_title"]
    return view


# One read joins only the current status artifacts. No full-artifact or per-session N+1 reads.
SESSION_VIEW_SQL = """
select s.*, d.raw_payload as delivery_payload, a.raw_payload as audit_payload,
       cp.raw_payload as checkpoint_payload, ip.raw_payload as intake_payload,
       f.title as flag_title, f.archived_at as archived_at,
       coalesce(g.updated_at, s.created_at) as updated_at,
       (select l.kind from session_artifacts l where l.session_id=s.id
        order by l.sequence desc limit 1) as last_kind,
       coalesce(g.delivery_seq, -1) as delivery_seq,
       coalesce(g.audit_seq, -1) as audit_seq, coalesce(g.build_seq, -1) as build_seq,
       coalesce(g.checkpoint_seq, -1) as checkpoint_seq, coalesce(g.decision_seq, -1) as decision_seq,
       coalesce(g.intake_seq, -1) as intake_seq, coalesce(g.intake_answer_seq, -1) as intake_answer_seq
from sessions s
left join (
    select session_id, max(created_at) as updated_at,
           max(case when kind='delivery' then sequence else -1 end) as delivery_seq,
           max(case when kind='answer-audit' then sequence else -1 end) as audit_seq,
           max(case when kind not in ('delivery','answer-audit','checkpoint','decision','intake','intake-answer')
                    then sequence else -1 end) as build_seq,
           max(case when kind='checkpoint' then sequence else -1 end) as checkpoint_seq,
           max(case when kind='decision' then sequence else -1 end) as decision_seq,
           max(case when kind='intake' then sequence else -1 end) as intake_seq,
           max(case when kind='intake-answer' then sequence else -1 end) as intake_answer_seq
    from session_artifacts group by session_id
) g on g.session_id=s.id
left join artifacts d on d.hash=json_extract(s.heads_json, '$.delivery')
left join artifacts a on a.hash=json_extract(s.heads_json, '$."answer-audit"')
left join artifacts cp on cp.hash=json_extract(s.heads_json, '$.checkpoint')
left join artifacts ip on ip.hash=json_extract(s.heads_json, '$.intake')
left join session_flags f on f.session_id=s.id
"""

# Counts need the reference, never the potentially large attached team/environment in meta_json.
SESSION_SUMMARY_SQL = SESSION_VIEW_SQL.replace(
    "s.*,", "s.id, s.created_at, s.revision, s.heads_json, '{}' as meta_json, "
    "json_extract(s.meta_json, '$.teamRef.id') as team_ref,")
