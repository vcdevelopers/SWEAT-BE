"""
API Integration tests for Assessment Module Phase 2.

Covers:
1. POST /api/v1/tenant/assessments/ (Intake creation with DRF serializers).
2. Safety Gate automatic status assignment (DEFERRED on critical red flag).
3. GET /api/v1/tenant/assessments/<id>/ (Detailed serialized view with disclaimers).
4. PATCH /api/v1/tenant/assessments/<id>/ (Vitals update & metabolic recalculation).
5. POST /api/v1/tenant/assessments/<id>/approve-and-send/:
   - HTTP 403 Forbidden when a member user attempts to approve.
   - HTTP 200 OK and sign-off recording when a coach/trainer approves.
6. GET /api/v1/tenant/assessments/<id>/comparison/ (Like-for-like comparison endpoint).
7. CRUD & Approval on /api/v1/tenant/assessment-progressions/.
"""

import uuid
from datetime import date
from decimal import Decimal
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.tenant_core.models_assessment import MemberAssessment, AssessmentTestProgression
from apps.tenant_core.models_org import Organization, Location, Branch
from apps.tenant_core.models_users import TenantUser
from apps.tenant_core.models_crm import UserProfile, Lead
from apps.tenant_core.views_assessment import AssessmentSessionViewSet, AssessmentProgressionViewSet
from config.routers import set_tenant_db_alias

DB = 'tenant_test'


class AssessmentApiTestCase(TestCase):
    databases = {'default', 'tenant_test'}

    def setUp(self):
        from apps.master.models_infra import TenantDataSource
        from apps.master.models_tenant import Tenant

        set_tenant_db_alias(DB)
        self.factory = APIRequestFactory()
        self.org = Organization.objects.using(DB).create(
            name='Assessment API Test Org',
            code=f'API-{uuid.uuid4().hex[:4].upper()}',
            status='ACTIVE',
        )
        tenant, _ = Tenant.objects.using('default').get_or_create(
            slug='assessment-api-test',
            defaults={
                'code': 'ASSESSMENT-API-TEST',
                'name': 'Assessment API Test Tenant',
                'status': 'ACTIVE',
            },
        )
        TenantDataSource.objects.using('default').get_or_create(
            db_name=DB,
            defaults={
                'tenant': tenant,
                'database_name': DB,
                'status': 'ACTIVE',
            },
        )
        self.location = Location.objects.using(DB).create(
            organization=self.org,
            name='Test Location',
            city='Mumbai',
            code=f'LOC-{uuid.uuid4().hex[:4].upper()}',
            status='ACTIVE',
        )
        self.branch = Branch.objects.using(DB).create(
            organization=self.org,
            location=self.location,
            name='Main Studio',
            code=f'BR-{uuid.uuid4().hex[:4].upper()}',
            status='ACTIVE',
        )
        self.coach = self._make_user('coach', 'TRAINER')
        self.member_user = self._make_user('member', 'MEMBER')
        self.member_profile = UserProfile.objects.using(DB).create(
            user=self.member_user,
            preferred_branch=self.branch,
            member_status='ACTIVE',
            member_type='MEMBER',
            first_name_snapshot='Member',
            last_name_snapshot='Tester',
            date_of_birth=date(1996, 4, 10),
            gender='FEMALE',
        )
        self.other_user = self._make_user('other_member', 'MEMBER')
        self.other_profile = UserProfile.objects.using(DB).create(
            user=self.other_user,
            preferred_branch=self.branch,
            member_status='ACTIVE',
            member_type='MEMBER',
            first_name_snapshot='Other',
            last_name_snapshot='Member',
            date_of_birth=date(1994, 8, 20),
            gender='MALE',
        )

    def tearDown(self):
        set_tenant_db_alias(None)

    def _make_user(self, label, user_type):
        token = uuid.uuid4().hex[:8]
        return TenantUser.objects.using(DB).create(
            organization=self.org,
            email=f'{label}.{token}@test.com',
            phone=f'+9198{uuid.uuid4().int % 10**8:08d}',
            username=f'{label}_{token}',
            first_name=label.title(),
            last_name='Tester',
            user_type=user_type,
            status='ACTIVE',
        )

    def test_create_assessment_intake_success(self):
        """Coach creates an assessment session; response is serialized with defaults."""
        payload = {
            'user_profile_id': str(self.member_profile.id),
            'branch_id': str(self.branch.id),
            'assessment_type': 'INITIAL',
            'target_goal': 'POSTURE_ALIGNMENT',
            'health_screening': {
                'heart_condition': False,
                'chest_pain_activity': False,
            },
            'measured_height_cm': 165.0,
            'measured_weight_kg': 60.0,
            'consent_body_measurements': True,
        }
        view = AssessmentSessionViewSet.as_view({'post': 'create'})
        req = self.factory.post('/api/v1/tenant/assessments/', payload, format='json')
        force_authenticate(req, user=self.coach)
        resp = view(req)

        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        data = resp.data
        self.assertEqual(data['status'], 'DRAFT')
        self.assertEqual(data['vitals']['bmi'], 22.0)
        self.assertIn('BMI is a screening metric', data['vitals']['disclaimers']['bmi'])
        self.assertTrue(data['consent_body_measurements'])
        self.assertFalse(data['consent_ai_analysis'])  # Defaults to False

    def test_create_assessment_safety_gate_deferred_on_critical_red_flag(self):
        """When member reports chest pain, assessment is created in DEFERRED status."""
        payload = {
            'user_profile_id': str(self.member_profile.id),
            'branch_id': str(self.branch.id),
            'health_screening': {
                'chest_pain_activity': True,
            },
        }
        view = AssessmentSessionViewSet.as_view({'post': 'create'})
        req = self.factory.post('/api/v1/tenant/assessments/', payload, format='json')
        force_authenticate(req, user=self.coach)
        resp = view(req)

        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(resp.data['status'], 'DEFERRED')
        self.assertEqual(resp.data['screening_outcome'], 'DEFER_MEDICAL_CLEARANCE')

    def test_member_cannot_approve_assessment(self):
        """Members attempting to approve an assessment receive HTTP 403 Forbidden."""
        assessment = MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            status='PENDING_REVIEW',
        )
        view = AssessmentSessionViewSet.as_view({'post': 'approve_and_send'})
        req = self.factory.post(
            f'/api/v1/tenant/assessments/{assessment.id}/approve-and-send/',
            {'coach_notes': 'Self approval attempt'},
            format='json',
        )
        force_authenticate(req, user=self.member_user)
        resp = view(req, pk=str(assessment.id))

        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn('Permission denied', resp.data['error'])

    def test_coach_can_approve_assessment_with_governance_fields(self):
        """Coach approval sets coach_signed_off_at, coach_signed_off_by, and reassessment_due_date."""
        assessment = MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            status='PENDING_REVIEW',
        )
        view = AssessmentSessionViewSet.as_view({'post': 'approve_and_send'})
        req = self.factory.post(
            f'/api/v1/tenant/assessments/{assessment.id}/approve-and-send/',
            {
                'coach_notes': 'Great baseline, focus on core stability.',
                'workout_prescription': 'Pilates Reformer 3x weekly',
                'diet_prescription': 'Prioritize 100g daily protein',
                'reassessment_interval_weeks': 8,
            },
            format='json',
        )
        force_authenticate(req, user=self.coach)
        resp = view(req, pk=str(assessment.id))

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.data
        self.assertEqual(data['status'], 'APPROVED')
        self.assertIsNotNone(data['coach_signed_off_at'])
        self.assertEqual(data['coach_signed_off_by'], self.coach.id)
        self.assertIsNotNone(data['reassessment_due_date'])

    def test_reassessment_comparison_endpoint(self):
        """Comparison endpoint returns longitudinal delta between assessments."""
        prev = MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            measured_weight_kg=Decimal('65.0'),
            calculated_bmi=Decimal('23.9'),
            status='APPROVED',
        )
        curr = MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            previous_assessment=prev,
            measured_weight_kg=Decimal('63.0'),
            calculated_bmi=Decimal('23.1'),
            status='APPROVED',
        )
        view = AssessmentSessionViewSet.as_view({'get': 'comparison'})
        req = self.factory.get(f'/api/v1/tenant/assessments/{curr.id}/comparison/')
        force_authenticate(req, user=self.coach)
        resp = view(req, pk=str(curr.id))

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data['has_baseline'])
        self.assertEqual(resp.data['vitals_comparison']['weight_kg']['delta'], -2.0)

    def test_progression_approval_api_enforces_coach_role(self):
        """Progression approval endpoint rejects members and allows coaches."""
        prog = AssessmentTestProgression.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            exercise_name='Squat',
            current_variation='Box Squat',
        )
        view = AssessmentProgressionViewSet.as_view({'post': 'approve'})

        # Member attempt -> 403
        req_member = self.factory.post(
            f'/api/v1/tenant/assessment-progressions/{prog.id}/approve/',
            {'next_variation': 'Bodyweight Squat'},
            format='json',
        )
        force_authenticate(req_member, user=self.member_user)
        resp_member = view(req_member, pk=str(prog.id))
        self.assertEqual(resp_member.status_code, status.HTTP_403_FORBIDDEN)

        # Coach attempt -> 200
        req_coach = self.factory.post(
            f'/api/v1/tenant/assessment-progressions/{prog.id}/approve/',
            {'next_variation': 'Bodyweight Squat', 'criteria_met_notes': '15 depth-controlled box squats completed'},
            format='json',
        )
        force_authenticate(req_coach, user=self.coach)
        resp_coach = view(req_coach, pk=str(prog.id))
        self.assertEqual(resp_coach.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_coach.data['next_progression_target'], 'Bodyweight Squat')
        self.assertEqual(resp_coach.data['coach_approved_by'], self.coach.id)

    def test_cannot_create_second_initial_assessment_after_approved_initial(self):
        """Once a member completes an INITIAL assessment (APPROVED), only reassessment/progress check are allowed."""
        MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            assessment_type='INITIAL',
            status='APPROVED',
        )
        view = AssessmentSessionViewSet.as_view({'post': 'create'})

        # Second INITIAL must be rejected with 400
        req_initial = self.factory.post(
            '/api/v1/tenant/assessments/',
            {
                'user_profile_id': str(self.member_profile.id),
                'branch_id': str(self.branch.id),
                'assessment_type': 'INITIAL',
            },
            format='json',
        )
        force_authenticate(req_initial, user=self.coach)
        resp_initial = view(req_initial)
        self.assertEqual(resp_initial.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('first baseline assessment test', resp_initial.data['error'])

        # REASSESSMENT and PROGRESS_CHECK remain allowed
        for atype, expected_stored in (('REASSESSMENT', 'MONTHLY'), ('PROGRESS_CHECK', 'QUARTERLY')):
            req_follow = self.factory.post(
                '/api/v1/tenant/assessments/',
                {
                    'user_profile_id': str(self.member_profile.id),
                    'branch_id': str(self.branch.id),
                    'assessment_type': atype,
                },
                format='json',
            )
            force_authenticate(req_follow, user=self.coach)
            resp_follow = view(req_follow)
            self.assertEqual(resp_follow.status_code, status.HTTP_201_CREATED)
            self.assertEqual(resp_follow.data['assessment_type'], expected_stored)

    def test_can_create_initial_assessment_if_prior_initial_not_approved(self):
        """A cancelled or draft INITIAL assessment does not block starting a new INITIAL assessment."""
        MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            assessment_type='INITIAL',
            status='CANCELLED',
        )
        view = AssessmentSessionViewSet.as_view({'post': 'create'})
        req = self.factory.post(
            '/api/v1/tenant/assessments/',
            {
                'user_profile_id': str(self.member_profile.id),
                'branch_id': str(self.branch.id),
                'assessment_type': 'INITIAL',
            },
            format='json',
        )
        force_authenticate(req, user=self.coach)
        resp = view(req)
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)

    def test_list_assessments_filters_by_user_profile_id(self):
        """GET /api/v1/tenant/assessments/?user_profile_id=... returns only that member's records."""
        other_user = self._make_user('other', 'MEMBER')
        other_profile = UserProfile.objects.using(DB).create(
            user=other_user,
            preferred_branch=self.branch,
            member_status='ACTIVE',
            member_type='MEMBER',
            first_name_snapshot='Other',
            last_name_snapshot='Member',
        )
        MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            assessment_type='INITIAL',
            status='APPROVED',
        )
        MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=other_profile,
            assessment_type='INITIAL',
            status='APPROVED',
        )
        view = AssessmentSessionViewSet.as_view({'get': 'list'})
        req = self.factory.get(
            f'/api/v1/tenant/assessments/?user_profile_id={self.member_profile.id}&assessment_type=INITIAL&status=APPROVED'
        )
        force_authenticate(req, user=self.coach)
        resp = view(req)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['count'], 1)

    def test_register_lead_creates_lead_only_and_links_assessment(self):
        """Walk-in intake registers a Lead (not a UserProfile) and links it to the assessment."""
        initial_profile_count = UserProfile.objects.using(DB).count()
        lead_view = AssessmentSessionViewSet.as_view({'post': 'register_lead'})
        req = self.factory.post(
            '/api/v1/tenant/assessments/register-lead/',
            {
                'full_name': 'Priya Sharma',
                'phone': '+919876543210',
                'email': 'priya@example.com',
                'gender': 'FEMALE',
                'date_of_birth': '1995-06-15',
                'notes': 'Walk-in assessment intake note',
                'branch_id': str(self.branch.id),
            },
            format='json',
        )
        force_authenticate(req, user=self.coach)
        resp = lead_view(req)

        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        lead_id = resp.data['lead_id']
        self.assertTrue(Lead.objects.using(DB).filter(id=lead_id, organization=self.org).exists())
        self.assertEqual(UserProfile.objects.using(DB).count(), initial_profile_count)

        # Creating assessment with lead_id links MemberAssessment.lead without creating a UserProfile
        create_view = AssessmentSessionViewSet.as_view({'post': 'create'})
        req_create = self.factory.post(
            '/api/v1/tenant/assessments/',
            {
                'lead_id': lead_id,
                'member_name': 'Priya Sharma',
                'member_phone': '+919876543210',
                'branch_id': str(self.branch.id),
                'assessment_type': 'INITIAL',
            },
            format='json',
        )
        force_authenticate(req_create, user=self.coach)
        resp_create = create_view(req_create)
        self.assertEqual(resp_create.status_code, status.HTTP_201_CREATED)
        created = MemberAssessment.objects.using(DB).get(id=resp_create.data['id'])
        self.assertEqual(str(created.lead_id), lead_id)
        self.assertIsNone(created.user_profile_id)
        self.assertEqual(UserProfile.objects.using(DB).count(), initial_profile_count)

    def test_member_cannot_register_lead_from_assessment_intake(self):
        """Members receive HTTP 403 Forbidden if they attempt to call register-lead."""
        lead_view = AssessmentSessionViewSet.as_view({'post': 'register_lead'})
        req = self.factory.post(
            '/api/v1/tenant/assessments/register-lead/',
            {'full_name': 'Test Walkin', 'phone': '+919811112222'},
            format='json',
        )
        force_authenticate(req, user=self.member_user)
        resp = lead_view(req)
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_clear_deferred_assessment_requires_reason_and_transitions_status(self):
        """Clearing a DEFERRED assessment requires medical_clearance_reason and reopens it to DRAFT."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        assessment = MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            screening_outcome='DEFER_MEDICAL_CLEARANCE',
            status='DEFERRED',
        )
        view = AssessmentSessionViewSet.as_view({'patch': 'partial_update'})

        # 1. Missing reason -> 400
        req_missing = self.factory.patch(
            f'/api/v1/tenant/assessments/{assessment.id}/',
            {'screening_outcome': 'CLEARED'},
            format='json',
        )
        force_authenticate(req_missing, user=self.coach)
        resp_missing = view(req_missing, pk=str(assessment.id))
        self.assertEqual(resp_missing.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('reason', resp_missing.data['error'].lower())

        # 2. Invalid file extension -> 400
        bad_file = SimpleUploadedFile('noc.exe', b'bad', content_type='application/octet-stream')
        req_bad_file = self.factory.patch(
            f'/api/v1/tenant/assessments/{assessment.id}/',
            {
                'screening_outcome': 'PROCEED_WITH_MODIFICATIONS',
                'medical_clearance_reason': 'Doctor NOC received',
                'medical_clearance_document': bad_file,
            },
            format='multipart',
        )
        force_authenticate(req_bad_file, user=self.coach)
        resp_bad_file = view(req_bad_file, pk=str(assessment.id))
        self.assertEqual(resp_bad_file.status_code, status.HTTP_400_BAD_REQUEST)

        # 3. Valid reason + PDF NOC -> 200 and status transitions to DRAFT
        pdf_file = SimpleUploadedFile('doctor_noc.pdf', b'%PDF-1.4\n%test', content_type='application/pdf')
        req_ok = self.factory.patch(
            f'/api/v1/tenant/assessments/{assessment.id}/',
            {
                'screening_outcome': 'PROCEED_WITH_MODIFICATIONS',
                'medical_clearance_reason': 'Doctor NOC received; cleared for low-impact movement',
                'medical_clearance_document': pdf_file,
            },
            format='multipart',
        )
        force_authenticate(req_ok, user=self.coach)
        resp_ok = view(req_ok, pk=str(assessment.id))
        self.assertEqual(resp_ok.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_ok.data['status'], 'DRAFT')
        self.assertEqual(resp_ok.data['screening_outcome'], 'PROCEED_WITH_MODIFICATIONS')
        self.assertEqual(
            resp_ok.data['medical_clearance_reason'],
            'Doctor NOC received; cleared for low-impact movement',
        )
        self.assertTrue(resp_ok.data['medical_clearance_document_url'])
        self.assertIsNotNone(resp_ok.data['medical_clearance_updated_at'])

    def test_estimate_timeline_preview_endpoint_is_non_mutating(self):
        """POST /api/v1/tenant/assessments/estimate-timeline/ returns days & 3 checkpoints without creating rows."""
        before_count = MemberAssessment.objects.using(DB).count()
        view = AssessmentSessionViewSet.as_view({'post': 'estimate_timeline'})
        req = self.factory.post(
            '/api/v1/tenant/assessments/estimate-timeline/',
            {
                'target_goal': 'FAT_LOSS',
                'current_weight_kg': 88.0,
                'target_weight_kg': 75.0,
                'weekly_frequency_days': 3,
            },
            format='json',
        )
        force_authenticate(req, user=self.coach)
        resp = view(req)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['status'], 'ESTIMATED')
        self.assertIsNotNone(resp.data['days_low'])
        self.assertIsNotNone(resp.data['days_high'])
        self.assertEqual(len(resp.data['milestones']), 3)
        self.assertEqual(MemberAssessment.objects.using(DB).count(), before_count)

    def test_transformation_endpoint_is_idempotent_while_processing(self):
        """Calling POST .../transformation/ while PROCESSING returns 202 without re-queuing."""
        assessment = MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            consent_image_generation=True,
            transformation_status='PROCESSING',
        )
        view = AssessmentSessionViewSet.as_view({'post': 'transformation'})
        req = self.factory.post(f'/api/v1/tenant/assessments/{assessment.id}/transformation/', {}, format='json')
        force_authenticate(req, user=self.coach)
        resp = view(req, pk=str(assessment.id))
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(resp.data['status'], 'PROCESSING')

    def test_nutrition_generate_review_lifecycle_and_tv_privacy(self):
        """Phase 2 end-to-end: generate -> member 403 on review -> staff approve -> active Day-15 task -> TV privacy."""
        from apps.tenant_core.models_crm import Lead, SalesFollowupTask
        from apps.tenant_core.models_wellness import NutritionTarget
        from apps.tenant_core.views_assessment import StudioScreenPairingView

        lead = Lead.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            first_name='Member',
            last_name='One',
            phone_normalized='+919876543299',
            current_status='NEW',
            assigned_sales_user=self.coach,
        )
        assessment = MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            lead=lead,
            member_name='Member One',
            measured_height_cm=175,
            measured_weight_kg=80,
            dietary_preference='VEGETARIAN',
            allergies_status='UNKNOWN',
            food_allergies=['peanuts'],
            foods_to_avoid='mushroom',
            status='APPROVED',
        )

        # 1. Generate 15-day plan -> REVIEW_REQUIRED because allergies_status='UNKNOWN'
        gen_view = AssessmentSessionViewSet.as_view({'post': 'generate_nutrition'})
        req_gen = self.factory.post(f'/api/v1/tenant/assessments/{assessment.id}/nutrition/generate/', {}, format='json')
        force_authenticate(req_gen, user=self.coach)
        resp_gen = gen_view(req_gen, pk=str(assessment.id))
        self.assertEqual(resp_gen.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_gen.data['nutrition_plan_status'], 'REVIEW_REQUIRED')
        self.assertEqual(len(resp_gen.data['fifteen_day_nutrition_plan']['days']), 15)

        # 2. Member cannot approve/review nutrition plan -> 403
        rev_view = AssessmentSessionViewSet.as_view({'post': 'review_nutrition'})
        req_mem = self.factory.post(
            f'/api/v1/tenant/assessments/{assessment.id}/nutrition/review/',
            {'decision': 'APPROVED'},
            format='json',
        )
        force_authenticate(req_mem, user=self.member_user)
        resp_mem = rev_view(req_mem, pk=str(assessment.id))
        self.assertEqual(resp_mem.status_code, status.HTTP_403_FORBIDDEN)

        # 3. Staff approves -> APPROVED + syncs NutritionTarget
        req_ok = self.factory.post(
            f'/api/v1/tenant/assessments/{assessment.id}/nutrition/review/',
            {'decision': 'APPROVED', 'review_notes': 'Private clinical note'},
            format='json',
        )
        force_authenticate(req_ok, user=self.coach)
        resp_ok = rev_view(req_ok, pk=str(assessment.id))
        self.assertEqual(resp_ok.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_ok.data['nutrition_plan_status'], 'APPROVED')
        self.assertTrue(NutritionTarget.objects.using(DB).filter(profile=self.member_profile).exists())

        # 4. Activate onboarding -> creates single idempotent Day-15 SalesFollowupTask
        life_view = AssessmentSessionViewSet.as_view({'post': 'nutrition_lifecycle'})
        for payload in (
            {'target_status': 'OFFERED'},
            {'target_status': 'ACTIVE', 'followup_opt_in': True},
            {'target_status': 'ACTIVE', 'followup_opt_in': True},
            {'checkin_day': 3, 'checkin_note': 'Feeling energized'},
        ):
            req_l = self.factory.post(
                f'/api/v1/tenant/assessments/{assessment.id}/nutrition/lifecycle/',
                payload,
                format='json',
            )
            force_authenticate(req_l, user=self.coach)
            resp_l = life_view(req_l, pk=str(assessment.id))
            self.assertEqual(resp_l.status_code, status.HTTP_200_OK)

        ext_ref = f'assessment_nutrition_day15:{assessment.id}'
        self.assertEqual(SalesFollowupTask.objects.using(DB).filter(external_reference=ext_ref).count(), 1)

        # 5. Studio TV summary includes nutrition_summary but excludes private allergies/avoid/review notes
        assessment.refresh_from_db(using=DB)
        tv_payload = StudioScreenPairingView._approved_summary(assessment)
        self.assertIsNotNone(tv_payload.get('nutrition_summary'))
        tv_text = str(tv_payload)
        self.assertNotIn('peanuts', tv_text)
        self.assertNotIn('mushroom', tv_text)
        self.assertNotIn('Private clinical note', tv_text)

    def test_nutrition_decline_does_not_create_followup_task(self):
        """Declining the 15-day nutrition offer never creates a Day-15 SalesFollowupTask."""
        from apps.tenant_core.models_crm import SalesFollowupTask

        assessment = MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            nutrition_plan_status='APPROVED',
            nutrition_onboarding_status='OFFERED',
        )
        life_view = AssessmentSessionViewSet.as_view({'post': 'nutrition_lifecycle'})
        req = self.factory.post(
            f'/api/v1/tenant/assessments/{assessment.id}/nutrition/lifecycle/',
            {'target_status': 'DECLINED'},
            format='json',
        )
        force_authenticate(req, user=self.coach)
        resp = life_view(req, pk=str(assessment.id))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['nutrition_onboarding_status'], 'DECLINED')
        self.assertFalse(
            SalesFollowupTask.objects.using(DB)
            .filter(external_reference=f'assessment_nutrition_day15:{assessment.id}')
            .exists()
        )

    def test_sales_outcome_syncs_crm_and_stays_private_from_tv(self):
        """Phase 3: member 403 -> staff records FOLLOW_UP_SCHEDULED -> Lead/History/Activity/Task synced; TV private."""
        from apps.tenant_core.models_crm import Lead, LeadActivity, LeadStatusHistory, SalesFollowupTask
        from apps.tenant_core.views_assessment import StudioScreenPairingView

        lead = Lead.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            first_name='Lead',
            last_name='Prospect',
            phone_normalized='+919800001111',
            current_status='TRIAL_ATTENDED',
        )
        assessment = MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            lead=lead,
            member_name='Lead Prospect',
            motivation_why='Wedding in 3 months',
            primary_objection='PRICE',
            objection_notes='Private price objection',
            status='APPROVED',
        )

        view = AssessmentSessionViewSet.as_view({'post': 'sales_outcome'})

        # 1. Member blocked -> 403
        req_mem = self.factory.post(
            f'/api/v1/tenant/assessments/{assessment.id}/sales-outcome/',
            {'sales_outcome': 'FOLLOW_UP_SCHEDULED'},
            format='json',
        )
        force_authenticate(req_mem, user=self.member_user)
        resp_mem = view(req_mem, pk=str(assessment.id))
        self.assertEqual(resp_mem.status_code, status.HTTP_403_FORBIDDEN)

        # 2. Staff records FOLLOW_UP_SCHEDULED twice -> idempotent LeadActivity & SalesFollowupTask
        payload = {
            'sales_outcome': 'FOLLOW_UP_SCHEDULED',
            'primary_objection': 'PRICE',
            'objection_notes': 'Private price objection',
            'sales_outcome_notes': 'Private follow-up call Friday',
            'followup_date': '2026-12-10',
        }
        for _ in range(2):
            req_ok = self.factory.post(
                f'/api/v1/tenant/assessments/{assessment.id}/sales-outcome/',
                payload,
                format='json',
            )
            force_authenticate(req_ok, user=self.coach)
            resp_ok = view(req_ok, pk=str(assessment.id))
            self.assertEqual(resp_ok.status_code, status.HTTP_200_OK)
            self.assertEqual(resp_ok.data['sales_outcome'], 'FOLLOW_UP_SCHEDULED')
            self.assertTrue(any(c['key'] == 'PRICE' for c in resp_ok.data['objection_guide']))

        lead.refresh_from_db(using=DB)
        self.assertEqual(lead.current_status, 'FOLLOW_UP_PENDING')
        self.assertEqual(LeadStatusHistory.objects.using(DB).filter(lead=lead, to_status='FOLLOW_UP_PENDING').count(), 1)
        self.assertEqual(
            LeadActivity.objects.using(DB).filter(external_reference=f'assessment_sales_outcome:{assessment.id}').count(),
            1,
        )
        self.assertEqual(
            SalesFollowupTask.objects.using(DB).filter(external_reference=f'assessment_sales_followup:{assessment.id}').count(),
            1,
        )

        # 3. Studio TV summary never leaks discovery/objection/sales notes
        assessment.refresh_from_db(using=DB)
        tv_text = str(StudioScreenPairingView._approved_summary(assessment))
        self.assertNotIn('Wedding in 3 months', tv_text)
        self.assertNotIn('Private price objection', tv_text)
        self.assertNotIn('Private follow-up call Friday', tv_text)

    def test_member_portal_my_report_returns_only_own_approved_and_excludes_private_fields(self):
        """Phase 4A: /my-report/ returns only member's own APPROVED assessments without private staff/budget notes."""
        from datetime import date

        approved_own = MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            member_name='Member One',
            target_goal='FAT_LOSS',
            measured_height_cm=175,
            measured_weight_kg=80,
            daily_calorie_target=1950,
            nutrition_macros={'protein_g': 140, 'carbs_g': 190, 'fat_g': 60, 'hydration_liters': 2.7},
            nutrition_plan_status='APPROVED',
            fifteen_day_nutrition_plan={'daily_target': {'calories': 1950}, 'days': [{'day': 1, 'meals': []}]},
            nutrition_plan_review_notes='Private clinical review note',
            motivation_why='Feel energetic for wedding',
            goal_discovery_answers={'preferred_format': 'Studio', 'budget_comfort': 'Private budget'},
            primary_objection='PRICE',
            objection_notes='Private objection note',
            sales_outcome='FOLLOW_UP_SCHEDULED',
            sales_outcome_notes='Private sales note',
            reassessment_due_date=date(2027, 1, 15),
            status='APPROVED',
        )
        # Unapproved own assessment (must not appear)
        MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            member_name='Member One Draft',
            status='DRAFT',
        )
        # Another member's approved assessment (must not appear)
        MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.other_profile,
            member_name='Other Member',
            status='APPROVED',
        )

        view = AssessmentSessionViewSet.as_view({'get': 'my_report'})
        req = self.factory.get('/api/v1/tenant/assessments/my-report/')
        force_authenticate(req, user=self.member_user)
        resp = view(req)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        results = resp.data['results']
        self.assertEqual(len(results), 1)
        row = results[0]
        self.assertEqual(row['id'], str(approved_own.id))
        self.assertEqual(row['motivation_why'], 'Feel energetic for wedding')
        self.assertEqual(row['goal_discovery_answers'].get('preferred_format'), 'Studio')
        self.assertNotIn('budget_comfort', row['goal_discovery_answers'])
        self.assertIsNotNone(row['fifteen_day_nutrition_plan'])
        self.assertEqual(str(row['reassessment_due_date']), '2027-01-15')
        for forbidden_key in (
            'objection_notes',
            'objection_guide',
            'primary_objection',
            'sales_outcome',
            'sales_outcome_notes',
            'nutrition_plan_review_notes',
            'coach_notes',
        ):
            self.assertNotIn(forbidden_key, row)

    def test_commitment_generate_review_staleness_and_privacy(self):
        """M4-M6: generate -> member 403 -> approve -> paired TV & portal visible -> staleness gates."""
        from apps.tenant_core.views_assessment import StudioScreenPairingView

        assessment = MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            member_name='Member One',
            target_goal='FAT_LOSS',
            motivation_why='have to attend wedding.',
            perceived_barrier='Time',
            weekly_frequency_days=3,
            goal_discovery_answers={'preferred_format': 'Studio', 'time_preference': 'Morning', 'budget_comfort': 'Private'},
            status='APPROVED',
        )

        gen_view = AssessmentSessionViewSet.as_view({'post': 'generate_commitment'})
        rev_view = AssessmentSessionViewSet.as_view({'post': 'review_commitment'})
        my_view = AssessmentSessionViewSet.as_view({'get': 'my_report'})

        # 1. Coach generates draft -> DRAFT, not yet on TV/Portal
        req_gen = self.factory.post(f'/api/v1/tenant/assessments/{assessment.id}/commitment/generate/', {}, format='json')
        force_authenticate(req_gen, user=self.coach)
        resp_gen = gen_view(req_gen, pk=str(assessment.id))
        self.assertEqual(resp_gen.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_gen.data['commitment_status'], 'DRAFT')

        assessment.refresh_from_db(using=DB)
        self.assertIsNone(StudioScreenPairingView._approved_summary(assessment).get('commitment_summary'))

        # 2. Member blocked from review -> 403
        req_mem = self.factory.post(
            f'/api/v1/tenant/assessments/{assessment.id}/commitment/review/',
            {'decision': 'APPROVED'},
            format='json',
        )
        force_authenticate(req_mem, user=self.member_user)
        resp_mem = rev_view(req_mem, pk=str(assessment.id))
        self.assertEqual(resp_mem.status_code, status.HTTP_403_FORBIDDEN)

        # 3. Coach approves -> APPROVED on Paired TV and Member Portal
        req_ok = self.factory.post(
            f'/api/v1/tenant/assessments/{assessment.id}/commitment/review/',
            {'decision': 'APPROVED'},
            format='json',
        )
        force_authenticate(req_ok, user=self.coach)
        resp_ok = rev_view(req_ok, pk=str(assessment.id))
        self.assertEqual(resp_ok.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_ok.data['commitment_status'], 'APPROVED')

        assessment.refresh_from_db(using=DB)
        tv = StudioScreenPairingView._approved_summary(assessment)
        self.assertEqual(tv['commitment_status'], 'APPROVED')
        self.assertIsNotNone(tv['commitment_summary'])
        self.assertNotIn('budget_comfort', str(tv['commitment_summary']))

        req_my = self.factory.get('/api/v1/tenant/assessments/my-report/')
        force_authenticate(req_my, user=self.member_user)
        resp_my = my_view(req_my)
        self.assertEqual(resp_my.data['results'][0]['commitment_status'], 'APPROVED')
        self.assertIsNotNone(resp_my.data['results'][0]['commitment_summary'])

        # 4. Mutate weekly_frequency_days -> STALE, hidden from TV/Portal, approval blocked
        MemberAssessment.objects.using(DB).filter(pk=assessment.pk).update(weekly_frequency_days=5)
        assessment.refresh_from_db(using=DB)
        tv_stale = StudioScreenPairingView._approved_summary(assessment)
        self.assertEqual(tv_stale['commitment_status'], 'STALE')
        self.assertIsNone(tv_stale['commitment_summary'])

        req_stale = self.factory.post(
            f'/api/v1/tenant/assessments/{assessment.id}/commitment/review/',
            {'decision': 'APPROVED'},
            format='json',
        )
        force_authenticate(req_stale, user=self.coach)
        resp_stale = rev_view(req_stale, pk=str(assessment.id))
        self.assertEqual(resp_stale.status_code, status.HTTP_400_BAD_REQUEST)

    def test_commitment_presentation_event_is_idempotent_and_does_not_mutate_lead_status(self):
        """M8: commitment presentation tracking logs 1 LeadActivity and never mutates Lead status or creates tasks."""
        from apps.tenant_core.models_crm import Lead, LeadActivity, SalesFollowupTask

        lead = Lead.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            first_name='Lead',
            last_name='Viewer',
            phone_normalized='+919811223344',
            current_status='TRIAL_ATTENDED',
        )
        assessment = MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            lead=lead,
            member_name='Lead Viewer',
            status='APPROVED',
        )
        view = AssessmentSessionViewSet.as_view({'post': 'commitment_event'})

        # Member blocked -> 403
        req_mem = self.factory.post(
            f'/api/v1/tenant/assessments/{assessment.id}/commitment/event/',
            {'event_type': 'COMMITMENT_PRESENTED'},
            format='json',
        )
        force_authenticate(req_mem, user=self.member_user)
        self.assertEqual(view(req_mem, pk=str(assessment.id)).status_code, status.HTTP_403_FORBIDDEN)

        # Staff logs twice -> idempotent single LeadActivity, Lead status untouched, 0 SalesFollowupTask
        for _ in range(2):
            req = self.factory.post(
                f'/api/v1/tenant/assessments/{assessment.id}/commitment/event/',
                {'event_type': 'COMMITMENT_PRESENTED', 'note': 'Presented on Studio TV'},
                format='json',
            )
            force_authenticate(req, user=self.coach)
            resp = view(req, pk=str(assessment.id))
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            self.assertTrue(resp.data['recorded'])

        lead.refresh_from_db(using=DB)
        self.assertEqual(lead.current_status, 'TRIAL_ATTENDED')
        self.assertEqual(
            LeadActivity.objects.using(DB)
            .filter(external_reference=f'assessment_commitment_event:{assessment.id}:COMMITMENT_PRESENTED')
            .count(),
            1,
        )
        self.assertEqual(SalesFollowupTask.objects.using(DB).filter(lead=lead).count(), 0)

    def _create_catalog_pair(self):
        from django.utils import timezone
        from apps.tenant_core.models_catalog import (
            Package,
            PackageEntitlementDefinition,
            PackagePrice,
            PackageVersion,
            Program,
            ProgramCategory,
        )

        cat = ProgramCategory.objects.using(DB).create(
            organization=self.org,
            code=f'CAT-{uuid.uuid4().hex[:4]}',
            name='Pilates',
            status='ACTIVE',
        )
        prog = Program.objects.using(DB).create(
            organization=self.org,
            category=cat,
            code=f'PRG-{uuid.uuid4().hex[:4]}',
            name='Reformer Pilates',
            delivery_mode='GROUP_CLASS',
            status='ACTIVE',
        )
        pkg_a = Package.objects.using(DB).create(
            organization=self.org,
            program=prog,
            code=f'PKA-{uuid.uuid4().hex[:4]}',
            name='Reformer 3-Month Club',
            status='ACTIVE',
        )
        ver_a = PackageVersion.objects.using(DB).create(
            package=pkg_a,
            version_number=1,
            name_snapshot='Reformer 3-Month Club',
            duration_value=3,
            duration_unit='MONTH',
            total_days=90,
            validity_days=90,
            effective_from=timezone.now(),
            status='ACTIVE',
            created_by_user=self.coach,
        )
        PackagePrice.objects.using(DB).create(
            package_version=ver_a,
            branch=self.branch,
            base_price=Decimal('14000.00'),
            effective_from=timezone.now(),
            status='ACTIVE',
            created_by_user=self.coach,
        )
        PackageEntitlementDefinition.objects.using(DB).create(
            package_version=ver_a,
            entitlement_type='CLASS_SESSION',
            allocated_units=Decimal('36'),
            status='ACTIVE',
        )

        pkg_b = Package.objects.using(DB).create(
            organization=self.org,
            program=prog,
            code=f'PKB-{uuid.uuid4().hex[:4]}',
            name='Starter 30-Day Pass',
            status='ACTIVE',
        )
        ver_b = PackageVersion.objects.using(DB).create(
            package=pkg_b,
            version_number=1,
            name_snapshot='Starter 30-Day Pass',
            duration_value=1,
            duration_unit='MONTH',
            total_days=30,
            validity_days=30,
            effective_from=timezone.now(),
            status='ACTIVE',
            created_by_user=self.coach,
        )
        PackagePrice.objects.using(DB).create(
            package_version=ver_b,
            branch=None,
            base_price=Decimal('5500.00'),
            effective_from=timezone.now(),
            status='ACTIVE',
            created_by_user=self.coach,
        )
        PackageEntitlementDefinition.objects.using(DB).create(
            package_version=ver_b,
            entitlement_type='CLASS_SESSION',
            allocated_units=Decimal('12'),
            status='ACTIVE',
        )
        return pkg_a, pkg_b

    def test_recommendations_endpoint_strips_staff_details_for_member(self):
        self._create_catalog_pair()
        assessment = MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            member_name='Test Member',
            target_goal='POSTURE_ALIGNMENT',
            preferred_training_style='PILATES',
            weekly_frequency_days=3,
            target_timeline_months=3,
            status='APPROVED',
        )
        view = AssessmentSessionViewSet.as_view({'get': 'recommendations'})

        req_staff = self.factory.get(f'/api/v1/tenant/assessments/{assessment.id}/recommendations/')
        force_authenticate(req_staff, user=self.coach)
        resp_staff = view(req_staff, pk=str(assessment.id))
        self.assertEqual(resp_staff.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(len(resp_staff.data['recommendations']), 1)
        self.assertIn('staff_details', resp_staff.data['recommendations'][0])

        req_member = self.factory.get(f'/api/v1/tenant/assessments/{assessment.id}/recommendations/')
        force_authenticate(req_member, user=self.member_user)
        resp_member = view(req_member, pk=str(assessment.id))
        self.assertEqual(resp_member.status_code, status.HTTP_200_OK)
        self.assertNotIn('staff_details', resp_member.data['recommendations'][0])

    def test_select_package_manual_preservation_and_approval_eligibility_guard(self):
        pkg_a, pkg_b = self._create_catalog_pair()
        assessment = MemberAssessment.objects.using(DB).create(
            organization=self.org,
            branch=self.branch,
            user_profile=self.member_profile,
            member_name='Coach Select Member',
            target_goal='POSTURE_ALIGNMENT',
            preferred_training_style='PILATES',
            weekly_frequency_days=3,
            target_timeline_months=3,
            recommended_package=pkg_a,
            commitment_status='GENERATED',
            status='DRAFT',
        )

        sel_view = AssessmentSessionViewSet.as_view({'post': 'select_package'})
        req_sel = self.factory.post(
            f'/api/v1/tenant/assessments/{assessment.id}/select-package/',
            {'mode': 'MANUAL', 'package_id': str(pkg_b.id), 'selection_reason': 'Member wants 30-day start'},
            format='json',
        )
        force_authenticate(req_sel, user=self.coach)
        resp_sel = sel_view(req_sel, pk=str(assessment.id))
        self.assertEqual(resp_sel.status_code, status.HTTP_200_OK)
        assessment.refresh_from_db(using=DB)
        self.assertEqual(assessment.package_recommendation_mode, 'MANUAL')
        self.assertEqual(assessment.recommended_package_id, pkg_b.id)
        self.assertEqual(assessment.commitment_status, 'STALE')

        # Unrelated PATCH must preserve MANUAL package selection
        patch_view = AssessmentSessionViewSet.as_view({'patch': 'partial_update'})
        req_patch = self.factory.patch(
            f'/api/v1/tenant/assessments/{assessment.id}/',
            {'weekly_frequency_days': 4},
            format='json',
        )
        force_authenticate(req_patch, user=self.coach)
        resp_patch = patch_view(req_patch, pk=str(assessment.id))
        self.assertEqual(resp_patch.status_code, status.HTTP_200_OK)
        assessment.refresh_from_db(using=DB)
        self.assertEqual(assessment.recommended_package_id, pkg_b.id)
        self.assertEqual(assessment.package_recommendation_mode, 'MANUAL')

        # Making selected package inactive blocks approve_and_send
        pkg_b.status = 'INACTIVE'
        pkg_b.save(using=DB, update_fields=['status'])
        approve_view = AssessmentSessionViewSet.as_view({'post': 'approve_and_send'})
        req_app = self.factory.post(
            f'/api/v1/tenant/assessments/{assessment.id}/approve-and-send/',
            {'coach_notes': 'Ready'},
            format='json',
        )
        force_authenticate(req_app, user=self.coach)
        resp_app = approve_view(req_app, pk=str(assessment.id))
        self.assertEqual(resp_app.status_code, status.HTTP_400_BAD_REQUEST)
