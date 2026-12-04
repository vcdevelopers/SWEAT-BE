"""
apps/tenant_core/services_assessment_sales.py — Phase 3 Motivational Discovery, Objection Guide & CRM Sales Outcomes.

Responsibilities:
1. Context-aware coach objection guide tailored to the member's stated barrier, confidence score,
   motivation, goal, and recommended package.
2. Idempotent CRM sales outcome recording: updates Lead status + LeadStatusHistory, logs LeadActivity,
   and creates/updates a single SalesFollowupTask when follow-up is needed.
"""

from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional

from django.db import transaction
from django.utils import timezone

from .models_assessment import MemberAssessment
from .models_crm import LeadActivity, LeadStatusHistory, SalesFollowupTask

OUTCOME_TO_LEAD_STATUS: Dict[str, str] = {
    'CONVERTED_MEMBERSHIP': 'CONVERTED',
    'PAYMENT_PENDING': 'PAYMENT_PENDING',
    'TRIAL_OR_CONSULT_BOOKED': 'INTERESTED',
    'FOLLOW_UP_SCHEDULED': 'FOLLOW_UP_PENDING',
    'DECLINED_PRICE': 'NOT_INTERESTED',
    'DECLINED_TIMING': 'NOT_INTERESTED',
    'NOT_INTERESTED': 'NOT_INTERESTED',
}

FOLLOWUP_OUTCOMES = {'FOLLOW_UP_SCHEDULED', 'PAYMENT_PENDING', 'TRIAL_OR_CONSULT_BOOKED'}

_OBJECTION_SCRIPTS: Dict[str, Dict[str, str]] = {
    'PRICE': {
        'title': 'Price / Budget Concern',
        'acknowledge': 'Acknowledge the investment openly and connect it to the cost of staying stuck.',
        'reframe': 'Break the package down to cost-per-session and compare against the member’s stated why.',
        'next_step': 'Offer a shorter starter commitment or scheduled payment follow-up if needed.',
    },
    'TIME': {
        'title': 'Time / Schedule Constraint',
        'acknowledge': 'Validate their busy schedule — consistency beats intensity.',
        'reframe': 'Anchor to 2–3 fixed 45-minute slots per week rather than daily workouts.',
        'next_step': 'Pre-book the first two studio sessions on the spot before they leave.',
    },
    'COMMITMENT': {
        'title': 'Long-Term Commitment Concern',
        'acknowledge': 'Respect that starting a new routine feels like a big step.',
        'reframe': 'Highlight the 6-week reassessment checkpoint so progress is reviewed objectively.',
        'next_step': 'Agree on a 2-week starter rhythm and schedule a check-in call.',
    },
    'PAST_INJURY': {
        'title': 'Fear of Injury / Past Setback',
        'acknowledge': 'Validate past setbacks and emphasize safety-first coaching.',
        'reframe': 'Point to their PAR-Q screening and movement baseline used to scale loads safely.',
        'next_step': 'Walk through the first modified session plan so they feel in control.',
    },
    'NEEDS_SPOUSE_APPROVAL': {
        'title': 'Needs Family / Partner Discussion',
        'acknowledge': 'Support aligning on schedule and budget at home.',
        'reframe': 'Summarize their Goal Roadmap and package details clearly so they can share it.',
        'next_step': 'Book a 48-hour follow-up call while motivation from the assessment is fresh.',
    },
    'OTHER': {
        'title': 'Custom Objection',
        'acknowledge': 'Listen fully and mirror back their exact concern before responding.',
        'reframe': 'Tie the next step directly to their stated motivation and readiness stage.',
        'next_step': 'Confirm one concrete next action and date.',
    },
}


def get_objection_guide(assessment: MemberAssessment) -> List[Dict[str, str]]:
    """Returns tailored coach talk-track cards based on discovery, confidence, and objection."""
    cards: List[Dict[str, str]] = []
    obj_key = (assessment.primary_objection or 'NONE').upper()

    if obj_key in _OBJECTION_SCRIPTS:
        cards.append({'key': obj_key, **_OBJECTION_SCRIPTS[obj_key]})

    confidence = assessment.member_confidence_score
    if confidence is not None and confidence <= 6:
        cards.append({
            'key': 'LOW_CONFIDENCE',
            'title': f'Low Confidence ({confidence}/10)',
            'acknowledge': 'Normalize hesitation when starting or restarting a routine.',
            'reframe': 'Shrink the first milestone to showing up twice a week for 14 days.',
            'next_step': 'Pair them with coach check-ins rather than an aggressive target.',
        })

    barrier = (assessment.perceived_barrier or '').strip()
    if barrier and obj_key == 'NONE':
        cards.append({
            'key': 'BARRIER_ANCHOR',
            'title': 'Address Stated Barrier',
            'acknowledge': f'Reference their barrier directly: "{barrier}".',
            'reframe': 'Show how the studio structure removes that specific friction.',
            'next_step': 'Confirm their weekly time slots before discussing membership.',
        })

    if not cards:
        cards.append({
            'key': 'READY_CLOSE',
            'title': 'Clear Path to Close',
            'acknowledge': 'Recap their motivation and Goal Roadmap checkpoints.',
            'reframe': (
                f'Recommend {assessment.recommended_package.name}.'
                if assessment.recommended_package_id
                else 'Confirm the recommended training frequency and start date.'
            ),
            'next_step': 'Complete sign-off and lock in their first session.',
        })

    return cards


def record_sales_outcome(
    assessment: MemberAssessment,
    *,
    actor_user,
    sales_outcome: str,
    primary_objection: str = 'NONE',
    objection_notes: str = '',
    sales_outcome_notes: str = '',
    followup_date: Optional[date] = None,
    db_alias: str = 'default',
) -> MemberAssessment:
    """
    Records the assessment sales outcome and objection, syncs Lead status + LeadStatusHistory,
    logs LeadActivity, and creates/updates a single idempotent SalesFollowupTask when needed.
    """
    now = timezone.now()
    with transaction.atomic(using=db_alias):
        assessment.sales_outcome = sales_outcome
        assessment.primary_objection = primary_objection or 'NONE'
        assessment.objection_notes = (objection_notes or '').strip()
        assessment.sales_outcome_notes = (sales_outcome_notes or '').strip()
        assessment.sales_outcome_recorded_by = actor_user
        assessment.sales_outcome_recorded_at = now
        assessment.sales_followup_date = followup_date

        update_fields = [
            'sales_outcome',
            'primary_objection',
            'objection_notes',
            'sales_outcome_notes',
            'sales_outcome_recorded_by',
            'sales_outcome_recorded_at',
            'sales_followup_date',
            'updated_at',
        ]

        lead = assessment.lead
        if lead is not None:
            target_lead_status = OUTCOME_TO_LEAD_STATUS.get(sales_outcome)
            if target_lead_status and lead.current_status != target_lead_status:
                prev_status = lead.current_status
                lead.current_status = target_lead_status
                lead.save(using=db_alias, update_fields=['current_status', 'updated_at'])
                LeadStatusHistory.objects.using(db_alias).create(
                    lead=lead,
                    from_status=prev_status,
                    to_status=target_lead_status,
                    reason_code=sales_outcome,
                    reason_text=assessment.sales_outcome_notes or f'Assessment outcome: {sales_outcome}',
                    changed_by_user=actor_user,
                )

            act_ref = f'assessment_sales_outcome:{assessment.id}'
            note_body = assessment.sales_outcome_notes or assessment.objection_notes or f'Outcome: {sales_outcome}'
            existing_act = LeadActivity.objects.using(db_alias).filter(external_reference=act_ref).first()
            if existing_act:
                existing_act.outcome = sales_outcome
                existing_act.notes = note_body
                existing_act.performed_by_user = actor_user
                existing_act.activity_at = now
                existing_act.save(using=db_alias, update_fields=['outcome', 'notes', 'performed_by_user', 'activity_at', 'updated_at'])
            else:
                LeadActivity.objects.using(db_alias).create(
                    lead=lead,
                    activity_type='MEETING',
                    outcome=sales_outcome,
                    notes=note_body,
                    performed_by_user=actor_user,
                    activity_at=now,
                    external_reference=act_ref,
                )

            if sales_outcome in FOLLOWUP_OUTCOMES:
                due_date = followup_date or (now.date() + timedelta(days=2))
                due_at = timezone.make_aware(datetime.combine(due_date, time(10, 0)))
                task_ref = f'assessment_sales_followup:{assessment.id}'
                owner = (
                    lead.assigned_sales_user
                    or assessment.conducted_by_trainer
                    or actor_user
                )
                if owner is not None:
                    task, _ = SalesFollowupTask.objects.using(db_alias).update_or_create(
                        external_reference=task_ref,
                        defaults={
                            'lead': lead,
                            'assigned_to_user': owner,
                            'created_by_user': actor_user or owner,
                            'task_type': 'CALL',
                            'priority': 'HIGH' if sales_outcome == 'PAYMENT_PENDING' else 'NORMAL',
                            'due_at': due_at,
                            'status': 'PENDING',
                            'outcome': note_body[:250],
                        },
                    )
                    assessment.sales_followup_task_id = task.id
                    update_fields.append('sales_followup_task_id')

        assessment.save(using=db_alias, update_fields=update_fields)

    return assessment


COMMITMENT_PRESENTATION_EVENTS = (
    'COMMITMENT_PRESENTED',
    'MEMBERSHIP_EXPLORED',
    'CONSULTATION_REQUESTED',
    'START_DATE_DISCUSSED',
)


def record_commitment_presentation(
    assessment: MemberAssessment,
    *,
    actor_user,
    event_type: str,
    note: str = '',
    db_alias: str = 'default',
) -> Dict[str, Any]:
    """
    Logs an idempotent CRM LeadActivity for commitment presentation events without
    mutating Lead.current_status, creating SalesFollowupTask, or marking conversion.
    """
    if event_type not in COMMITMENT_PRESENTATION_EVENTS:
        raise ValueError(f'Unsupported commitment presentation event: {event_type}')

    lead = assessment.lead
    if lead is None:
        return {'recorded': False, 'event_type': event_type, 'reason': 'No CRM lead linked'}

    ext_ref = f'assessment_commitment_event:{assessment.id}:{event_type}'
    now = timezone.now()
    note_text = (note or '').strip() or f'Assessment commitment event: {event_type}'
    with transaction.atomic(using=db_alias):
        existing = LeadActivity.objects.using(db_alias).filter(external_reference=ext_ref).first()
        if existing:
            return {'recorded': True, 'idempotent': True, 'event_type': event_type, 'activity_id': str(existing.id)}
        act = LeadActivity.objects.using(db_alias).create(
            lead=lead,
            activity_type='MEETING',
            outcome=event_type,
            notes=note_text,
            performed_by_user=actor_user,
            activity_at=now,
            external_reference=ext_ref,
        )
    return {'recorded': True, 'idempotent': False, 'event_type': event_type, 'activity_id': str(act.id)}
