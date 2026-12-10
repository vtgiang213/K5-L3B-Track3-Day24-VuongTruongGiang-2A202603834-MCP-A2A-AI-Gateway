from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .fallback import insufficient_evidence_output
from .resilience import ResilientGateway
from .trace import TraceWriter

CENT = Decimal("0.01")
ZERO = Decimal(0)
ENTITY_FIELDS = ("order_ids", "item_ids", "seller_ids", "payment_references", "shipment_ids")
DELIVERY_CUES = ("late", "promised date", "never received", "didn't arrive", "not delivered")


def _money(value: object) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def _timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    # The source's timestamps use a single local clock. Keep the recorded wall time.
    return datetime.fromisoformat(value).replace(tzinfo=None)


@dataclass
class Investigation:
    case_id: str
    gateway: ResilientGateway
    trace: TraceWriter
    refs: list[str] = field(default_factory=list)
    entities: dict[str, list[str]] = field(
        default_factory=lambda: {key: [] for key in ENTITY_FIELDS}
    )
    refund_ids: set[str] = field(default_factory=set)
    conflicts: list[dict[str, Any]] = field(default_factory=list)

    async def consult(
        self, agent: str, task: str, tool: str, **arguments: str
    ) -> dict[str, Any]:
        self.trace.emit(
            case_id=self.case_id, event_type="task_assigned", actor="coordinator",
            target=agent, decision_code=task,
        )
        evidence = await self.gateway.call(tool, case_id=self.case_id, **arguments)
        ref = evidence["evidence_ref"]
        self.refs.append(ref)
        self.trace.emit(
            case_id=self.case_id, event_type="tool_result_consumed", actor=agent,
            tool_name=tool, evidence_refs=[ref],
        )
        data = evidence["data"]
        self.trace.emit(
            case_id=self.case_id, event_type="handoff", actor=agent, target="coordinator",
            decision_code="SOURCE_NOT_FOUND" if data.get("found") is False else "EVIDENCE_READY",
            evidence_refs=[ref],
        )
        return data

    async def policy(self, topic: str) -> dict[str, Any]:
        return await self.consult("policy-agent", "LOOKUP_POLICY", "get_policy", topic=topic)

    def record_entities(self, field_name: str, rows: list[dict[str, Any]], key: str) -> None:
        self.entities[field_name] = list(dict.fromkeys(row[key] for row in rows if row.get(key)))

    def insufficient(self, reason: str) -> dict[str, Any]:
        output = insufficient_evidence_output(self.case_id, reason=reason, evidence_refs=self.refs)
        output["affected_entities"] = self.entities
        output["data_conflicts"] = self.conflicts
        return output

    def decision(
        self,
        issue: str,
        cause: str,
        status: str,
        confidence: float,
        *,
        party: str = "unknown",
        party_id: str | None = None,
        actions: tuple[str, ...] = (),
        refunds: tuple[tuple[Decimal, str, str], ...] = (),
    ) -> dict[str, Any]:
        return {
            "schema_version": OUTPUT_SCHEMA_VERSION,
            "case_id": self.case_id,
            "assessment": {
                "primary_issue": issue, "case_status": status, "confidence": confidence,
            },
            "affected_entities": self.entities,
            "root_cause_analysis": {
                "ranked_causes": [{"cause_code": cause, "rank": 1}],
                "responsible_parties": [{"party_type": party, "party_id": party_id}],
            },
            "evidence_refs": list(dict.fromkeys(self.refs)),
            "data_conflicts": self.conflicts,
            "financial_resolution": {
                "currency": "BRL",
                "recommended_refund_brl": float(sum((amount for amount, _, _ in refunds), ZERO)),
                "refund_lines": [
                    {"reason_code": code, "amount_brl": float(amount), "entity_id": entity_id}
                    for amount, code, entity_id in refunds
                ],
            },
            "resolution_actions": list(actions),
        }

    def verify(self, output: dict[str, Any]) -> dict[str, Any]:
        assessment = output["assessment"]
        resolution = output["financial_resolution"]
        lines = resolution["refund_lines"]
        total = _money(resolution["recommended_refund_brl"])
        legal_refund_ids = self.refund_ids.union(
            self.entities["order_ids"], self.entities["payment_references"]
        )
        status = assessment["case_status"]
        confidence = assessment["confidence"]
        decision_code = "PASS"
        if not set(output["evidence_refs"]).issubset(self.refs):
            decision_code = "UNVERIFIED_EVIDENCE"
        elif any(
            not set(values).issubset(self.entities[key])
            for key, values in output["affected_entities"].items()
        ):
            decision_code = "UNVERIFIED_ENTITIES"
        elif total != sum((_money(line["amount_brl"]) for line in lines), ZERO) or any(
            line["entity_id"] not in legal_refund_ids or _money(line["amount_brl"]) <= ZERO
            for line in lines
        ):
            decision_code = "INVALID_REFUND"
        elif (status != "action_required" and total != ZERO) or (
            status == "action_required" and not output["resolution_actions"]
        ):
            decision_code = "INVALID_STATUS"
        elif not 0 <= confidence <= 1 or (
            assessment["primary_issue"] == "insufficient_evidence"
            and (confidence > 0.3 or status != "needs_investigation")
        ):
            decision_code = "INVALID_CONFIDENCE"

        if decision_code != "PASS":
            output = self.insufficient(decision_code)
        self.trace.emit(
            case_id=self.case_id, event_type="verification_completed", actor="verifier",
            decision_code=decision_code, evidence_refs=output["evidence_refs"],
        )
        return output


async def _items(investigation: Investigation, order_id: str) -> list[dict[str, Any]]:
    data = await investigation.consult(
        "order-agent", "LOOKUP_ITEMS", "get_order_items", order_id=order_id,
    )
    items = data.get("items", [])
    investigation.record_entities("item_ids", items, "item_id")
    investigation.record_entities("seller_ids", items, "seller_id")
    return items


async def _payments(investigation: Investigation, order_id: str) -> list[dict[str, Any]]:
    data = await investigation.consult(
        "payment-agent", "CHECK_CAPTURES", "get_payments", order_id=order_id,
    )
    payments = [row for row in data.get("payments", []) if row.get("status") == "captured"]
    investigation.record_entities("payment_references", payments, "payment_reference")
    return payments


async def _payment_decision(investigation: Investigation, order_id: str) -> dict[str, Any]:
    items = await _items(investigation, order_id)
    payments = await _payments(investigation, order_id)
    if not payments:
        return investigation.insufficient("NO_CAPTURED_PAYMENT")

    policy = await investigation.policy("payments")
    seen = set()
    duplicates = []
    for payment in payments:
        amount = _money(payment["payment_value"])
        authorization = payment.get("authorization_id")
        signature = (authorization, amount)
        if authorization and signature in seen and amount > ZERO:
            duplicates.append((amount, "DUPLICATE_CAPTURE", payment["payment_reference"]))
        seen.add(signature)
    if duplicates and policy.get("duplicate_capture"):
        return investigation.decision(
            "duplicate_charge", "DUPLICATE_CAPTURE", "action_required", 0.99,
            party="payment_provider", actions=("REFUND_DUPLICATE_CAPTURE",),
            refunds=tuple(duplicates),
        )

    if not items:
        return investigation.insufficient("NO_ITEM_TOTAL")
    expected = sum((_money(i["price"]) + _money(i["freight_value"]) for i in items), ZERO)
    captured = sum((_money(p["payment_value"]) for p in payments), ZERO)
    if captured > expected and policy.get("overcharge"):
        return investigation.decision(
            "payment_mismatch", "PAYMENT_EXCEEDS_ORDER_TOTAL", "action_required", 0.98,
            party="platform", actions=("REFUND_OVERCHARGE",),
            refunds=((captured - expected, "OVERCHARGE", order_id),),
        )
    if len(payments) > 1 and captured == expected and policy.get("split_payment"):
        return investigation.decision(
            "valid_split_payment", "SPLIT_PAYMENT_MATCHES_ORDER_TOTAL", "no_action", 0.98,
            actions=("EXPLAIN_SPLIT_PAYMENT",),
        )
    if len(payments) == 1 and captured == expected:
        return investigation.decision(
            "unsupported_claim", "PAYMENT_MATCHES_ORDER_TOTAL", "no_action", 0.95,
            actions=("EXPLAIN_CHARGE",),
        )
    return investigation.insufficient("UNRESOLVED_PAYMENT")


async def _refund_decision(
    investigation: Investigation, order_id: str, order_status: str, received_at: str
) -> dict[str, Any]:
    data = await investigation.consult(
        "refund-agent", "CHECK_REFUND_STATUS", "get_refunds", order_id=order_id,
    )
    refunds = data.get("refunds", [])
    if refunds:
        refund = max(refunds, key=lambda row: _timestamp(row.get("requested_at")) or datetime.min)
        investigation.refund_ids.add(refund["refund_id"])
        investigation.record_entities("payment_references", [refund], "payment_reference")
        policy = await investigation.policy("refund_sla")
        if refund["status"] == "failed" and policy.get("failed_refund"):
            return investigation.decision(
                "refund_failed", "PAYMENT_PROVIDER_REFUND_FAILED", "action_required", 0.99,
                party="payment_provider", actions=("REISSUE_REFUND",),
                refunds=((_money(refund["amount"]), "REFUND_FAILED", refund["refund_id"]),),
            )
        if refund["status"] == "pending" and policy.get("pending_within_sla"):
            expected = _timestamp(refund.get("expected_by"))
            requested = _timestamp(refund.get("requested_at"))
            if expected is None and requested is not None and policy.get("processing_days"):
                expected = requested + timedelta(days=policy["processing_days"])
            received = _timestamp(received_at)
            if expected is not None and received is not None and received <= expected:
                return investigation.decision(
                    "refund_pending", "REFUND_WITHIN_SLA", "no_action", 0.98,
                    party="payment_provider", actions=("INFORM_REFUND_TIMELINE",),
                )
        return investigation.insufficient("UNRESOLVED_REFUND_STATUS")

    await _items(investigation, order_id)
    payments = await _payments(investigation, order_id)
    captured = sum((_money(payment["payment_value"]) for payment in payments), ZERO)
    policy = await investigation.policy("refund")
    if captured <= ZERO or not policy.get("canceled_or_unavailable_after_payment"):
        return investigation.insufficient("REFUND_ELIGIBILITY_UNCONFIRMED")
    issue = "canceled_order_paid" if order_status == "canceled" else "unavailable_order_paid"
    return investigation.decision(
        issue, issue.upper(), "action_required", 0.99,
        party="platform", actions=("REFUND_FULL_CAPTURE",),
        refunds=((captured, issue.upper(), order_id),),
    )


async def _delivery_decision(
    investigation: Investigation, order_id: str, order: dict[str, Any]
) -> dict[str, Any]:
    shipment = await investigation.consult(
        "shipment-agent", "CHECK_DELIVERY", "get_shipment", order_id=order_id,
    )
    investigation.record_entities("shipment_ids", [shipment], "shipment_id")
    delivered = _timestamp(shipment.get("delivered_at"))
    order_delivery = _timestamp(order.get("order_delivered_customer_date"))
    estimated = _timestamp(order.get("order_estimated_delivery_date"))
    if delivered is not None and order_delivery is not None and delivered != order_delivery:
        source_policy = await investigation.policy("data_sources")
        authority = source_policy.get("delivery_date", "").lower()
        use_shipment = "shipment" in authority and "authoritative" in authority
        investigation.conflicts.append({
            "field": "delivered_at",
            "sources": ["order", "shipment"],
            "selected_source": "shipment" if use_shipment else None,
            "resolution_code": "PREFER_CARRIER_TRACKING" if use_shipment else "UNRESOLVED",
        })
        if not use_shipment:
            return investigation.insufficient("UNRESOLVED_DELIVERY_CONFLICT")
    if delivered is None or estimated is None:
        return investigation.insufficient("DELIVERY_DATE_MISSING")

    items = await _items(investigation, order_id) if delivered.date() > estimated.date() else []
    policy = await investigation.policy("late_delivery")
    if not policy.get("definition"):
        return investigation.insufficient("DELIVERY_POLICY_MISSING")
    if delivered.date() <= estimated.date():
        return investigation.decision(
            "unsupported_claim", "DELIVERY_WITHIN_PROMISED_DATE", "no_action", 0.98,
            actions=("EXPLAIN_DELIVERY_RECORD",),
        )

    handed_to_carrier = _timestamp(shipment.get("handed_to_carrier_at"))
    dated_items = [
        (limit, item) for item in items
        if (limit := _timestamp(item.get("shipping_limit_date"))) is not None
    ]
    if not (dated_items and handed_to_carrier and policy.get("responsibility")
            and policy.get("compensation")):
        return investigation.insufficient("DELIVERY_RESPONSIBILITY_UNCONFIRMED")
    limit, relevant_item = max(dated_items, key=lambda entry: entry[0])
    seller_late = handed_to_carrier > limit
    freight = sum((_money(item["freight_value"]) for item in items), ZERO)
    return investigation.decision(
        "late_delivery_seller" if seller_late else "late_delivery_logistics",
        "SELLER_HANDOFF_LATE" if seller_late else "CARRIER_DELIVERY_LATE",
        "action_required", 0.97 if investigation.conflicts else 0.99,
        party="seller" if seller_late else "logistics_provider",
        party_id=relevant_item.get("seller_id") if seller_late else shipment.get("carrier_id"),
        actions=("REFUND_SHIPPING",) if freight > ZERO else ("EXPLAIN_DELIVERY_DELAY",),
        refunds=((freight, "LATE_DELIVERY_FREIGHT", order_id),) if freight > ZERO else (),
    )


async def _investigate(case: dict[str, Any], investigation: Investigation) -> dict[str, Any]:
    order_ids = list(dict.fromkeys(case["referenced_order_ids"]))
    if len(order_ids) != 1:
        return investigation.insufficient("MISSING_OR_AMBIGUOUS_ORDER")

    order_id = order_ids[0]
    order = await investigation.consult(
        "order-agent", "LOOKUP_ORDER", "get_order", order_id=order_id,
    )
    if order.get("found") is False:
        return investigation.insufficient("ORDER_NOT_FOUND")
    investigation.record_entities("order_ids", [order], "order_id")

    status = order.get("order_status")
    if status in {"canceled", "unavailable"}:
        return await _refund_decision(investigation, order_id, status, case["received_at"])
    message = case["customer_message"].lower()
    if any(cue in message for cue in DELIVERY_CUES):
        return await _delivery_decision(investigation, order_id, order)
    return await _payment_decision(investigation, order_id)


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Route the complaint to specialists and verify the evidence-backed resolution."""
    investigation = Investigation(case["case_id"], gateway, trace)
    output = await _investigate(case, investigation)
    return investigation.verify(output)
