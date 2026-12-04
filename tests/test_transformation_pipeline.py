"""Unit tests for T2-T6: Replicate AI Transformation Preview Engine."""

import io
import os
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()

from PIL import Image  # noqa: E402

from apps.tenant_core.serializers_assessment import MemberAssessmentPortalReportSerializer  # noqa: E402
from apps.tenant_core.services_transformation import (  # noqa: E402
    FLUX_KONTEXT_ALLOWED_INPUTS,
    ReplicateEditRenderer,
    TransformationError,
    TransformationNotPermitted,
    TransformationPipeline,
    build_edit_prompt,
    build_transformation_context,
    compute_transformation_source_hash,
    deterministic_milestone_seed,
    get_renderer,
    is_transformation_stale,
)


def _make_jpeg_bytes(size=(240, 320), color=(120, 140, 160), draw_stripe=False):
    img = Image.new('RGB', size, color)
    if draw_stripe:
        for y in range(60, 220):
            for x in range(80, 160):
                img.putpixel((x, y), (200, 90, 80))
    buf = io.BytesIO()
    img.save(buf, format='JPEG')
    return buf.getvalue()


class TransformationConfigAndPromptTests(unittest.TestCase):
    def test_replicate_schema_inputs_validated_and_safety_enabled(self):
        model_input = ReplicateEditRenderer.build_model_input(
            data_uri='data:image/jpeg;base64,abc',
            prompt='Edit photo',
            seed=12345,
        )
        self.assertTrue(set(model_input.keys()).issubset(FLUX_KONTEXT_ALLOWED_INPUTS))
        self.assertNotIn('prompt_upsampling', model_input)
        self.assertEqual(model_input['aspect_ratio'], 'match_input_image')
        self.assertFalse(model_input['disable_safety_checker'])
        self.assertEqual(model_input['seed'], 12345)

    def test_get_renderer_uses_replicate_and_never_combines_morph_string(self):
        r = get_renderer('replicate')
        self.assertIsInstance(r, ReplicateEditRenderer)
        self.assertTrue(r.is_generative)

    def test_context_builder_excludes_sensitive_and_unrestricted_text(self):
        assessment = SimpleNamespace(
            target_goal='MUSCLE_BUILDING',
            preferred_training_style='STRENGTH',
            weekly_frequency_days=4,
            recommended_package=SimpleNamespace(program=SimpleNamespace(name='Strength Lab')),
            capability_matrix={'upper_body': 'Developing', 'core': 'Strong'},
            stated_goal_outcome='Look shredded for my wedding and call +919999999999',
            medical_clearance_reason='Private cardiac history',
            member_phone='+919999999999',
            goal_discovery_answers={'budget_comfort': 'Premium'},
        )
        ctx = build_transformation_context(assessment)
        ctx_str = str(ctx)
        self.assertEqual(ctx['goal_code'], 'MUSCLE_BUILDING')
        self.assertEqual(ctx['training_style'], 'STRENGTH')
        self.assertEqual(ctx['weekly_frequency_days'], 4)
        self.assertEqual(ctx['movement_priorities'], ['upper body'])
        self.assertNotIn('9999999999', ctx_str)
        self.assertNotIn('cardiac', ctx_str)
        self.assertNotIn('Premium', ctx_str)
        self.assertNotIn('wedding', ctx_str)

    def test_goal_specific_prompts_prevent_contradictory_slimming_instructions(self):
        muscle_prompt = build_edit_prompt(
            goal_code='MUSCLE_BUILDING',
            training_focus='consistent resistance training focus',
            weekly_frequency_days=4,
            visual_stage='TARGET',
            offset_days=90,
        )
        self.assertIn('muscular', muscle_prompt.lower())
        self.assertNotIn('belly and waist fat', muscle_prompt.lower())

        weight_gain_prompt = build_edit_prompt(
            goal_code='WEIGHT_GAIN',
            training_focus='consistent resistance training focus',
            visual_stage='TARGET',
        )
        self.assertIn('lean body mass', weight_gain_prompt.lower())
        self.assertNotIn('slim the body', weight_gain_prompt.lower())

        endurance_prompt = build_edit_prompt(
            goal_code='ENDURANCE',
            training_focus='structured conditioning',
            visual_stage='DEVELOPING',
        )
        self.assertIn('do not force weight loss', endurance_prompt.lower())
        self.assertNotIn('belly and waist fat', endurance_prompt.lower())

    def test_milestone_prompts_and_seeds_are_stage_distinct(self):
        p_early = build_edit_prompt(goal_code='FAT_LOSS', visual_stage='EARLY', offset_days=30)
        p_dev = build_edit_prompt(goal_code='FAT_LOSS', visual_stage='DEVELOPING', offset_days=60)
        p_tgt = build_edit_prompt(goal_code='FAT_LOSS', visual_stage='TARGET', offset_days=90)
        self.assertNotEqual(p_early, p_dev)
        self.assertNotEqual(p_dev, p_tgt)

        aid = uuid.uuid4()
        s1 = deterministic_milestone_seed(aid, 'checkpoint_1', 'hash1', attempt=1)
        s2 = deterministic_milestone_seed(aid, 'checkpoint_2', 'hash1', attempt=1)
        s1_retry = deterministic_milestone_seed(aid, 'checkpoint_1', 'hash1', attempt=2)
        self.assertNotEqual(s1, s2)
        self.assertNotEqual(s1, s1_retry)


class TransformationPipelineValidationAndGatingTests(unittest.TestCase):
    def test_replicate_failure_raises_without_silent_morph_fallback(self):
        renderer = ReplicateEditRenderer()
        with patch('django.conf.settings.REPLICATE_API_TOKEN', 'r8_test_token'):
            with patch('requests.post', side_effect=RuntimeError('Connection timeout')):
                with self.assertRaises(TransformationError):
                    renderer.render(_make_jpeg_bytes(), goal_code='FAT_LOSS')

    def test_validate_output_rejects_near_duplicate_and_aspect_drift(self):
        base = _make_jpeg_bytes((240, 320))
        norm = {'nose': (0.5, 0.1), 'shoulder_mid': (0.5, 0.25), 'left_ankle': (0.4, 0.9), 'right_ankle': (0.6, 0.9)}

        # Near-duplicate rejected for generative renderer
        verdict_dup = TransformationPipeline.validate_output(
            base,
            norm,
            baseline_bytes=base,
            baseline_size=(240, 320),
            check_duplicate=True,
        )
        self.assertFalse(verdict_dup['accepted'])
        self.assertIn('identical', verdict_dup['reason'].lower())

        # Aspect ratio drift rejected
        stretched = _make_jpeg_bytes((320, 240), draw_stripe=True)
        verdict_ar = TransformationPipeline.validate_output(
            stretched,
            norm,
            baseline_bytes=base,
            baseline_size=(240, 320),
            check_duplicate=True,
        )
        self.assertFalse(verdict_ar['accepted'])
        self.assertIn('aspect ratio', verdict_ar['reason'].lower())

    def test_consent_required_before_generation(self):
        assessment = SimpleNamespace(consent_image_generation=False, photo_front=None)
        with self.assertRaises(TransformationNotPermitted):
            TransformationPipeline.build(assessment)

    def test_staleness_and_member_portal_publication_gating(self):
        assessment = SimpleNamespace(
            id=uuid.uuid4(),
            consent_image_generation=True,
            target_goal='FAT_LOSS',
            preferred_training_style='PILATES',
            weekly_frequency_days=3,
            recommended_package=None,
            capability_matrix={},
            photo_front=SimpleNamespace(name='front.jpg'),
            photo_front_url='/media/front.jpg',
            transformation_status='REVIEW_REQUIRED',
            transformation_generated_at=None,
            transformation_payload={},
        )
        cps = [{'id': 'checkpoint_1', 'order': 1, 'offset_days': 30, 'label': 'Day 30'}]
        ctx = build_transformation_context(assessment)
        h = compute_transformation_source_hash(
            assessment,
            context=ctx,
            checkpoints=cps,
            renderer_name='replicate_flux_kontext_v1',
            model_name='black-forest-labs/flux-kontext-dev',
        )
        assessment.transformation_payload = {
            'source_hash': h,
            'renderer': 'replicate_flux_kontext_v1',
            'model': 'black-forest-labs/flux-kontext-dev',
            'is_generative': True,
            'milestones': {'checkpoint_1': {'id': 'checkpoint_1', 'url': '/media/assessments/transformation/a.webp', 'prediction_id': 'pred_secret'}},
        }

        # REVIEW_REQUIRED and legacy COMPLETED generative previews must NOT be published to Member Portal
        ser = MemberAssessmentPortalReportSerializer()
        self.assertIsNone(ser.get_transformation(assessment))
        assessment.transformation_status = 'COMPLETED'
        self.assertIsNone(ser.get_transformation(assessment))

        # APPROVED and non-stale publishes signed milestone URL without internal prediction_id
        with patch.object(TransformationPipeline, '_resolve_checkpoints', return_value=cps):
            self.assertFalse(is_transformation_stale(assessment))
            assessment.transformation_status = 'APPROVED'
            with patch('apps.tenant_core.serializers_assessment.build_signed_media_url', return_value='/signed/a.webp'):
                out = ser.get_transformation(assessment)
            self.assertIsNotNone(out)
            self.assertEqual(out['milestones']['checkpoint_1']['url'], '/signed/a.webp')
            self.assertNotIn('prediction_id', out['milestones']['checkpoint_1'])

            # Changing goal marks preview stale and blocks publication
            assessment.target_goal = 'MUSCLE_BUILDING'
            self.assertTrue(is_transformation_stale(assessment))
            self.assertIsNone(ser.get_transformation(assessment))


if __name__ == '__main__':
    unittest.main()


class TransformationReliabilityAndRecoveryTests(unittest.TestCase):
    def test_confidence_aware_ankle_and_core_pose_validation(self):
        from apps.tenant_core.services_transformation import TransformationPipeline

        rendered = _make_jpeg_bytes((240, 320), draw_stripe=True)
        base_norm = {
            'nose': (0.50, 0.10),
            'left_shoulder': (0.40, 0.25),
            'right_shoulder': (0.60, 0.25),
            'shoulder_mid': (0.50, 0.25),
            'left_hip': (0.42, 0.55),
            'right_hip': (0.58, 0.55),
            'left_ankle': (0.42, 0.85),
            'right_ankle': (0.58, 0.85),
        }

        # 1. Low-confidence ankle drift tolerated
        low_conf_rendered = {
            'usable': True,
            'joints_norm': {**base_norm, 'left_ankle': (0.42, 0.65)},
            'landmark_confidences': {'left_ankle': 0.35, 'right_ankle': 0.95, 'nose': 0.99},
        }
        with patch.object(TransformationPipeline, 'detect_landmarks', return_value=low_conf_rendered):
            v1 = TransformationPipeline.validate_output(rendered, base_norm, baseline_confidences={'left_ankle': 0.9})
        self.assertTrue(v1['accepted'])

        # 2. High-confidence mid-frame ankle drift (> 16%) rejected
        high_conf_ankle_drift = {
            'usable': True,
            'joints_norm': {**base_norm, 'left_ankle': (0.42, 0.60)},
            'landmark_confidences': {'left_ankle': 0.95, 'right_ankle': 0.95, 'nose': 0.99},
        }
        with patch.object(TransformationPipeline, 'detect_landmarks', return_value=high_conf_ankle_drift):
            v2 = TransformationPipeline.validate_output(rendered, base_norm, baseline_confidences={'left_ankle': 0.95})
        self.assertFalse(v2['accepted'])
        self.assertEqual(v2['failure_code'], 'POSE_DRIFT_EXCEEDED')

        # 3. Core landmark drift (> 8%) strictly rejected
        core_drift = {
            'usable': True,
            'joints_norm': {**base_norm, 'left_shoulder': (0.55, 0.25)},
            'landmark_confidences': {'left_shoulder': 0.99},
        }
        with patch.object(TransformationPipeline, 'detect_landmarks', return_value=core_drift):
            v3 = TransformationPipeline.validate_output(rendered, base_norm)
        self.assertFalse(v3['accepted'])
        self.assertEqual(v3['failure_code'], 'POSE_DRIFT_EXCEEDED')

    def test_automatic_retry_with_new_seed_and_non_retryable_stop(self):
        from apps.tenant_core.services_transformation import (
            TransformationError,
            TransformationNonRetryableError,
            TransformationPipeline,
        )

        assessment = SimpleNamespace(id=uuid.uuid4(), consent_image_generation=True, waist_circumference_cm=95, measured_weight_kg=90)
        cp = {'id': 'checkpoint_1', 'order': 1, 'offset_days': 30, 'label': 'Day 30'}
        img_ok = _make_jpeg_bytes((240, 320), draw_stripe=True)
        norm = {'nose': (0.5, 0.1), 'shoulder_mid': (0.5, 0.25), 'left_ankle': (0.4, 0.85), 'right_ankle': (0.6, 0.85)}

        renderer = MagicMock()
        renderer.is_generative = True
        renderer.model = 'black-forest-labs/flux-kontext-dev'
        renderer.cost_per_image_usd = 0.025
        renderer.last_prediction_meta = {}
        renderer.render.side_effect = [TransformationError('Transient timeout'), img_ok]

        with patch('time.sleep'):
            with patch.object(TransformationPipeline, 'validate_output', return_value={'accepted': True, 'image_format': 'WEBP'}):
                with patch.object(TransformationPipeline, '_store', return_value='/media/test.webp'):
                    ms, rej, attempts = TransformationPipeline.render_single_milestone(
                        assessment,
                        cp,
                        renderer=renderer,
                        baseline_bytes=img_ok,
                        baseline_joints={},
                        baseline_norm=norm,
                        baseline_size=(240, 320),
                        baseline_confidences={},
                        goal_ctx={'goal_code': 'FAT_LOSS', 'training_focus': 'strength'},
                        source_hash='h1',
                        total_days=90,
                        max_retries=1,
                    )
        self.assertIsNotNone(ms)
        self.assertIsNone(rej)
        self.assertEqual(attempts, 2)
        self.assertNotEqual(
            renderer.render.call_args_list[0].kwargs['seed'],
            renderer.render.call_args_list[1].kwargs['seed'],
        )

        # Non-retryable error must stop immediately after 1 attempt
        renderer.render.reset_mock()
        renderer.render.side_effect = TransformationNonRetryableError('HTTP 401 Unauthorized')
        with patch('time.sleep'):
            ms2, rej2, attempts2 = TransformationPipeline.render_single_milestone(
                assessment,
                cp,
                renderer=renderer,
                baseline_bytes=img_ok,
                baseline_joints={},
                baseline_norm=norm,
                baseline_size=(240, 320),
                baseline_confidences={},
                goal_ctx={'goal_code': 'FAT_LOSS', 'training_focus': 'strength'},
                source_hash='h1',
                total_days=90,
                max_retries=2,
            )
        self.assertIsNone(ms2)
        self.assertEqual(attempts2, 1)
        self.assertIn('401', rej2)

    def test_aggregate_status_rules(self):
        from apps.tenant_core.tasks_transformation import resolve_aggregate_transformation_status

        self.assertEqual(resolve_aggregate_transformation_status({'accepted_count': 0, 'expected_milestones': 3}, True), 'FAILED')
        self.assertEqual(resolve_aggregate_transformation_status({'accepted_count': 2, 'expected_milestones': 3}, True), 'PARTIAL')
        self.assertEqual(resolve_aggregate_transformation_status({'accepted_count': 3, 'expected_milestones': 3, 'rejected': {'c1': 'err'}}, True), 'PARTIAL')
        self.assertEqual(resolve_aggregate_transformation_status({'accepted_count': 3, 'expected_milestones': 3}, True), 'REVIEW_REQUIRED')
        self.assertEqual(resolve_aggregate_transformation_status({'accepted_count': 3, 'expected_milestones': 3}, False), 'COMPLETED')

    def test_signed_media_url_expiration_regression(self):
        from unittest import mock
        from urllib.parse import parse_qs, urlparse
        from django.core import signing
        from apps.tenant_core.services_media import (
            MEDIA_SIGNATURE_MAX_AGE_SECONDS,
            build_signed_media_url,
            is_valid_media_signature,
        )

        url = build_signed_media_url('assessments/baseline/2026/12/test_front.png')
        token = parse_qs(urlparse(url).query)['sig'][0]
        self.assertTrue(is_valid_media_signature(token, 'assessments/baseline/2026/12/test_front.png'))

        with mock.patch('django.core.signing.time.time', return_value=signing.time.time() + MEDIA_SIGNATURE_MAX_AGE_SECONDS + 30):
            self.assertFalse(is_valid_media_signature(token, 'assessments/baseline/2026/12/test_front.png'))

    def test_stage_prompts_distinguishable_across_milestones(self):
        from apps.tenant_core.services_transformation import build_edit_prompt

        p_early = build_edit_prompt(goal_code='FAT_LOSS', visual_stage='EARLY', offset_days=30)
        p_dev = build_edit_prompt(goal_code='FAT_LOSS', visual_stage='DEVELOPING', offset_days=60)
        p_target = build_edit_prompt(goal_code='FAT_LOSS', visual_stage='TARGET', offset_days=90, edit_emphasis='Emphasize visible waist change.')
        self.assertNotEqual(p_early, p_dev)
        self.assertNotEqual(p_dev, p_target)
        self.assertIn('early-stage', p_early)
        self.assertIn('developing-stage', p_dev)
        self.assertIn('target-stage', p_target)
        self.assertIn('Emphasize visible waist change.', p_target)

    def test_failure_aware_adaptive_retry_and_telemetry(self):
        from unittest import mock
        from apps.tenant_core.services_transformation import TransformationPipeline

        assessment = SimpleNamespace(
            id='a-adapt',
            consent_image_generation=True,
            target_goal='FAT_LOSS',
            waist_circumference_cm=96,
            estimated_waist_cm=96,
            measured_weight_kg=90,
            target_weight_kg=80,
        )
        seen_calls = []

        class _AdaptiveFakeRenderer:
            name = 'replicate_flux_kontext_v1'
            provider = 'replicate'
            is_generative = True
            cost_per_image_usd = 0.025
            model = 'black-forest-labs/flux-kontext-dev'
            last_prediction_meta = {}

            def render(self, image_bytes, **kwargs):
                seen_calls.append({
                    'seed': kwargs.get('seed'),
                    'guidance_override': kwargs.get('guidance_override'),
                    'edit_emphasis': kwargs.get('edit_emphasis'),
                })
                self.last_prediction_meta = {
                    'prediction_id': f"pred_{len(seen_calls)}",
                    'model': self.model,
                    'seed': kwargs.get('seed'),
                    'inference_params': {'seed': kwargs.get('seed'), 'guidance': kwargs.get('guidance_override') or 3.0},
                }
                return b'img-bytes'

        verdicts = [
            {'accepted': False, 'failure_code': 'NEAR_DUPLICATE_OUTPUT', 'reason': 'Near-identical'},
            {'accepted': True, 'image_format': 'WEBP'},
        ]
        with mock.patch.object(TransformationPipeline, 'validate_output', side_effect=verdicts), \
             mock.patch.object(TransformationPipeline, '_store', return_value='/media/ms.webp'), \
             mock.patch('time.sleep'):
            ms, rej, attempts = TransformationPipeline.render_single_milestone(
                assessment,
                {'id': 'checkpoint_1', 'order': 1, 'offset_days': 30, 'label': 'Day 30'},
                renderer=_AdaptiveFakeRenderer(),
                baseline_bytes=b'base',
                baseline_joints={},
                baseline_norm={},
                baseline_size=(512, 512),
                baseline_confidences={},
                goal_ctx={'goal_code': 'FAT_LOSS', 'training_focus': 'strength'},
                source_hash='h-adapt',
                total_days=90,
                max_retries=2,
            )

        self.assertIsNotNone(ms)
        self.assertIsNone(rej)
        self.assertEqual(attempts, 2)
        self.assertIsNone(seen_calls[0]['guidance_override'])
        self.assertGreater(seen_calls[1]['guidance_override'], 3.0)
        self.assertTrue(bool(seen_calls[1]['edit_emphasis']))
        self.assertEqual(len(ms['attempt_history']), 2)
        self.assertEqual(ms['prediction_id'], 'pred_2')

    def test_sequence_validation_flags_consecutive_duplicate_and_framing_mismatch(self):
        import io
        from PIL import Image, ImageDraw
        from apps.tenant_core.services_transformation import TransformationPipeline

        def _img_bytes(size, fill, rect_color=None):
            im = Image.new('RGB', size, fill)
            if rect_color:
                d = ImageDraw.Draw(im)
                d.rectangle([size[0] // 4, size[1] // 4, (size[0] * 3) // 4, (size[1] * 3) // 4], fill=rect_color)
            buf = io.BytesIO()
            im.save(buf, format='PNG')
            return buf.getvalue()

        b1 = _img_bytes((200, 300), (240, 240, 240), (180, 120, 90))
        b2_same = b1
        b3_diff = _img_bytes((200, 300), (240, 240, 240), (60, 140, 180))

        milestones = {
            'checkpoint_1': {'id': 'checkpoint_1', 'order': 1},
            'checkpoint_2': {'id': 'checkpoint_2', 'order': 2},
            'checkpoint_3': {'id': 'checkpoint_3', 'order': 3},
        }
        report = TransformationPipeline.validate_sequence(
            milestones,
            {'checkpoint_1': b1, 'checkpoint_2': b2_same, 'checkpoint_3': b3_diff},
            is_generative=True,
        )
        self.assertFalse(report['passed'])
        self.assertIn('checkpoint_2', report['affected_ids'])
        self.assertEqual(report['issues'][0]['failure_code'], 'SEQUENCE_STAGE_TOO_SIMILAR')

        b_wide = _img_bytes((400, 200), (240, 240, 240), (60, 140, 180))
        report_ar = TransformationPipeline.validate_sequence(
            {'checkpoint_1': {'id': 'checkpoint_1', 'order': 1}, 'checkpoint_2': {'id': 'checkpoint_2', 'order': 2}},
            {'checkpoint_1': b1, 'checkpoint_2': b_wide},
            is_generative=True,
        )
        self.assertFalse(report_ar['passed'])
        self.assertEqual(report_ar['issues'][0]['failure_code'], 'SEQUENCE_FRAMING_MISMATCH')

    def test_rejected_milestone_preserves_attempt_history_and_diagnostics(self):
        from unittest import mock
        from apps.tenant_core.services_transformation import TransformationPipeline

        assessment = SimpleNamespace(
            id='a-rej-diag',
            consent_image_generation=True,
            target_goal='FAT_LOSS',
            waist_circumference_cm=96,
            estimated_waist_cm=96,
            measured_weight_kg=90,
            target_weight_kg=80,
        )

        class _AlwaysDuplicateRenderer:
            name = 'replicate_flux_kontext_v1'
            provider = 'replicate'
            is_generative = True
            cost_per_image_usd = 0.025
            model = 'black-forest-labs/flux-kontext-dev'
            last_prediction_meta = {}

            def render(self, image_bytes, **kwargs):
                self.last_prediction_meta = {
                    'prediction_id': f"pred_dup_{kwargs.get('seed')}",
                    'model': self.model,
                    'seed': kwargs.get('seed'),
                    'inference_params': {'seed': kwargs.get('seed'), 'guidance': kwargs.get('guidance_override') or 3.0},
                }
                return b'dup-bytes'

        verdict = {'accepted': False, 'failure_code': 'NEAR_DUPLICATE_OUTPUT', 'reason': 'Near-identical'}
        diag = {}
        with mock.patch.object(TransformationPipeline, 'validate_output', return_value=verdict), \
             mock.patch('time.sleep'):
            ms, rej, attempts = TransformationPipeline.render_single_milestone(
                assessment,
                {'id': 'checkpoint_3', 'order': 3, 'offset_days': 180, 'label': 'Day 180'},
                renderer=_AlwaysDuplicateRenderer(),
                baseline_bytes=b'base',
                baseline_joints={},
                baseline_norm={},
                baseline_size=(512, 512),
                baseline_confidences={},
                goal_ctx={'goal_code': 'FAT_LOSS', 'training_focus': 'strength'},
                source_hash='h-rej',
                total_days=180,
                max_retries=2,
                diagnostics_out=diag,
            )

        self.assertIsNone(ms)
        self.assertEqual(attempts, 3)
        self.assertIn('Near-identical', rej)
        self.assertFalse(diag['accepted'])
        self.assertEqual(diag['last_failure_code'], 'NEAR_DUPLICATE_OUTPUT')
        self.assertEqual(diag['cost_usd'], 0.075)
        self.assertEqual(len(diag['attempt_history']), 3)
        self.assertGreater(diag['attempt_history'][1]['inference_params']['guidance'], 3.0)

    def test_incomplete_sequence_never_reports_passed(self):
        from apps.tenant_core.services_transformation import TransformationPipeline

        report = TransformationPipeline.validate_sequence(
            {'checkpoint_1': {'id': 'checkpoint_1', 'order': 1}, 'checkpoint_2': {'id': 'checkpoint_2', 'order': 2}},
            {},
            is_generative=True,
            expected_ids=['checkpoint_1', 'checkpoint_2', 'checkpoint_3'],
        )
        self.assertFalse(report['passed'])
        self.assertEqual(report['status'], 'INCOMPLETE')
        self.assertEqual(report['missing_milestones'], ['checkpoint_3'])
        self.assertEqual(report['evaluated_milestones'], 2)
        self.assertEqual(report['expected_milestones'], 3)

    def test_replicate_model_schemas_omit_unsupported_parameters(self):
        from apps.tenant_core.services_transformation import ReplicateEditRenderer

        pro_input = ReplicateEditRenderer.build_model_input(
            data_uri='data:image/jpeg;base64,abc',
            prompt='Edit',
            seed=42,
            guidance_override=4.0,
            model='black-forest-labs/flux-kontext-pro',
        )
        self.assertIn('input_image', pro_input)
        self.assertIn('safety_tolerance', pro_input)
        self.assertNotIn('guidance', pro_input)
        self.assertNotIn('num_inference_steps', pro_input)

        seededit_input = ReplicateEditRenderer.build_model_input(
            data_uri='data:image/jpeg;base64,abc',
            prompt='Edit',
            seed=42,
            model='bytedance/seededit-3.0',
        )
        self.assertIn('image', seededit_input)
        self.assertNotIn('input_image', seededit_input)
        self.assertNotIn('guidance', seededit_input)

    def test_flux_kontext_pro_model_aware_prompts(self):
        from apps.tenant_core.services_transformation import build_edit_prompt

        p_early = build_edit_prompt(
            goal_code='FAT_LOSS', visual_stage='EARLY', offset_days=60, model_name='black-forest-labs/flux-kontext-pro',
        )
        p_dev = build_edit_prompt(
            goal_code='FAT_LOSS', visual_stage='DEVELOPING', offset_days=120, model_name='black-forest-labs/flux-kontext-pro',
        )
        p_target = build_edit_prompt(
            goal_code='FAT_LOSS', visual_stage='TARGET', offset_days=180, model_name='black-forest-labs/flux-kontext-pro',
        )
        self.assertIn('25%', p_early)
        self.assertIn('60%', p_dev)
        self.assertIn('100%', p_target)

    def test_secondary_renderer_fallback_and_non_retryable_skip(self):
        from unittest import mock
        from django.test import override_settings
        from apps.tenant_core.services_transformation import (
            ReplicateEditRenderer,
            TransformationNonRetryableError,
            TransformationPipeline,
        )

        assessment = SimpleNamespace(
            id='a-fallback',
            consent_image_generation=True,
            photo_front=SimpleNamespace(open=lambda *_a: None, read=lambda: b'base', close=lambda: None, name='f.png'),
            target_goal='FAT_LOSS',
            waist_circumference_cm=96,
            estimated_waist_cm=96,
            measured_weight_kg=90,
            target_weight_kg=80,
        )

        def _fake_render(self_r, image_bytes, **kwargs):
            self_r.last_prediction_meta = {'prediction_id': f'p_{self_r.model}', 'model': self_r.model, 'seed': kwargs.get('seed')}
            if self_r.model == 'black-forest-labs/flux-kontext-pro':
                return b'pro-dup'
            return b'dev-good'

        def _fake_validate(rendered, *_a, **_kw):
            if rendered == b'pro-dup':
                return {'accepted': False, 'failure_code': 'NEAR_DUPLICATE_OUTPUT', 'reason': 'Near-identical'}
            return {'accepted': True, 'image_format': 'WEBP'}

        with override_settings(
            REPLICATE_SECONDARY_MODEL='black-forest-labs/flux-kontext-dev',
            TRANSFORMATION_AI_MILESTONES=1,
            TRANSFORMATION_AI_MAX_RETRIES=1,
            TRANSFORMATION_MAX_COST_USD_PER_ASSESSMENT=0.25,
        ), mock.patch.object(
            TransformationPipeline, 'detect_landmarks', return_value={'usable': True, 'joints': {}, 'joints_norm': {}, 'size': (200, 300)}
        ), mock.patch.object(
            TransformationPipeline, '_resolve_checkpoints', return_value=[{'id': 'checkpoint_1', 'order': 1, 'offset_days': 60, 'label': 'Day 60'}]
        ), mock.patch.object(
            ReplicateEditRenderer, 'render', new=_fake_render
        ), mock.patch.object(
            TransformationPipeline, 'validate_output', side_effect=_fake_validate
        ), mock.patch.object(
            TransformationPipeline, '_store', return_value='/media/fb.webp'
        ), mock.patch('time.sleep'):
            res = TransformationPipeline.build(
                assessment, renderer=ReplicateEditRenderer(model='black-forest-labs/flux-kontext-pro'),
            )

        self.assertEqual(res['accepted_count'], 1)
        ms = res['milestones']['checkpoint_1']
        self.assertTrue(ms['fallback_used'])
        self.assertEqual(ms['model'], 'black-forest-labs/flux-kontext-dev')
        self.assertEqual(res['total_cost_usd'], 0.105)

        # Non-retryable error (e.g. safety/auth) must never trigger secondary fallback
        with override_settings(
            REPLICATE_SECONDARY_MODEL='black-forest-labs/flux-kontext-dev',
            TRANSFORMATION_AI_MILESTONES=1,
            TRANSFORMATION_AI_MAX_RETRIES=1,
        ), mock.patch.object(
            TransformationPipeline, 'detect_landmarks', return_value={'usable': True, 'joints': {}, 'joints_norm': {}, 'size': (200, 300)}
        ), mock.patch.object(
            TransformationPipeline, '_resolve_checkpoints', return_value=[{'id': 'checkpoint_1', 'order': 1, 'offset_days': 60, 'label': 'Day 60'}]
        ), mock.patch.object(
            ReplicateEditRenderer, 'render', side_effect=TransformationNonRetryableError('Provider safety check declined')
        ) as mocked_render:
            res_nr = TransformationPipeline.build(
                assessment, renderer=ReplicateEditRenderer(model='black-forest-labs/flux-kontext-pro'),
            )
        self.assertEqual(res_nr['accepted_count'], 0)
        self.assertEqual(mocked_render.call_count, 1)

    def test_budget_protection_blocks_over_cap_generation(self):
        from apps.tenant_core.services_transformation import ReplicateEditRenderer, TransformationPipeline

        assessment = SimpleNamespace(
            id='a-budget',
            consent_image_generation=True,
            target_goal='FAT_LOSS',
            waist_circumference_cm=96,
            estimated_waist_cm=96,
            measured_weight_kg=90,
            target_weight_kg=80,
        )
        ms, rej, attempts = TransformationPipeline.render_single_milestone(
            assessment,
            {'id': 'checkpoint_1', 'order': 1, 'offset_days': 60, 'label': 'Day 60'},
            renderer=ReplicateEditRenderer(model='black-forest-labs/flux-kontext-pro'),
            baseline_bytes=b'base',
            baseline_joints={},
            baseline_norm={},
            baseline_size=(200, 300),
            baseline_confidences={},
            goal_ctx={'goal_code': 'FAT_LOSS', 'training_focus': 'strength'},
            source_hash='h-budget',
            total_days=180,
            cost_tracker={'spent': 0.24},
        )
        self.assertIsNone(ms)
        self.assertEqual(attempts, 1)
        self.assertIn('cost limit reached', rej)

    def test_build_sequence_aware_regeneration_preserves_unaffected_and_tracks_cost(self):
        import io
        from unittest import mock
        from PIL import Image, ImageDraw
        from django.test import override_settings
        from apps.tenant_core.services_transformation import ReplicateEditRenderer, TransformationPipeline

        def _img(fill, rect_color, rect_box, dot=None):
            im = Image.new('RGB', (200, 300), fill)
            d = ImageDraw.Draw(im)
            d.rectangle(rect_box, fill=rect_color)
            if dot:
                d.point(dot, fill=(200, 200, 200))
            buf = io.BytesIO()
            im.save(buf, format='PNG')
            return buf.getvalue()

        b_base = _img((240, 240, 240), (190, 120, 90), [40, 40, 160, 260])
        b_cp1 = _img((240, 240, 240), (165, 115, 95), [45, 45, 155, 255])
        b_cp2_dup = _img((240, 240, 240), (165, 115, 95), [45, 45, 155, 255], dot=(10, 10))  # Perceptually near-identical, distinct hash
        b_cp2_fixed = _img((240, 240, 240), (145, 100, 82), [50, 45, 150, 255])
        b_cp3 = _img((240, 240, 240), (120, 82, 68), [54, 45, 146, 255])

        assessment = SimpleNamespace(
            id='a-seq-regen',
            consent_image_generation=True,
            photo_front=SimpleNamespace(open=lambda *_a: None, read=lambda: b_base, close=lambda: None, name='f.png'),
            target_goal='FAT_LOSS',
            waist_circumference_cm=96,
            estimated_waist_cm=96,
            measured_weight_kg=90,
            target_weight_kg=80,
        )
        checkpoints = [
            {'id': 'checkpoint_1', 'order': 1, 'offset_days': 60, 'label': 'Day 60'},
            {'id': 'checkpoint_2', 'order': 2, 'offset_days': 120, 'label': 'Day 120'},
            {'id': 'checkpoint_3', 'order': 3, 'offset_days': 180, 'label': 'Day 180'},
        ]
        rendered_calls = []

        def _fake_render(self_r, image_bytes, **kwargs):
            stage = kwargs.get('visual_stage')
            emph = kwargs.get('edit_emphasis') or ''
            rendered_calls.append((stage, bool(emph)))
            self_r.last_prediction_meta = {'prediction_id': f'p_{len(rendered_calls)}', 'model': self_r.model, 'seed': kwargs.get('seed')}
            if stage == 'EARLY':
                return b_cp1
            if stage == 'DEVELOPING':
                return b_cp2_fixed if 'preceding milestone' in emph else b_cp2_dup
            return b_cp3

        with override_settings(
            TRANSFORMATION_AI_MILESTONES=3,
            TRANSFORMATION_AI_CONCURRENCY=1,
            TRANSFORMATION_AI_MAX_RETRIES=1,
            TRANSFORMATION_MAX_COST_USD_PER_ASSESSMENT=0.25,
        ), mock.patch.object(
            TransformationPipeline, 'detect_landmarks', return_value={'usable': True, 'joints': {}, 'joints_norm': {}, 'size': (200, 300)}
        ), mock.patch.object(
            TransformationPipeline, '_resolve_checkpoints', return_value=checkpoints
        ), mock.patch.object(
            ReplicateEditRenderer, 'render', new=_fake_render
        ), mock.patch.object(
            TransformationPipeline, 'validate_output', return_value={'accepted': True, 'image_format': 'WEBP'}
        ), mock.patch.object(
            TransformationPipeline, '_store', side_effect=lambda _a, slot, _b, **_kw: f'/media/cp_{slot}.webp'
        ):
            res = TransformationPipeline.build(
                assessment, renderer=ReplicateEditRenderer(model='black-forest-labs/flux-kontext-pro'),
            )

        self.assertEqual(res['accepted_count'], 3)
        self.assertTrue(res['sequence_validation']['passed'])
        self.assertEqual(res['sequence_validation']['status'], 'COMPLETE')
        self.assertEqual(res['total_cost_usd'], 0.16)  # 3 initial ($0.12) + 1 sequence regen ($0.04)
        self.assertTrue(res['milestones']['checkpoint_2']['sequence_regenerated'])
        self.assertEqual(res['milestones']['checkpoint_2']['attempts_used'], 2)
        self.assertEqual(len(res['milestones']['checkpoint_2']['attempt_history']), 2)
        self.assertEqual(res['milestones']['checkpoint_1']['attempts_used'], 1)
        self.assertEqual(res['milestones']['checkpoint_3']['attempts_used'], 1)

    def test_composite_sequence_classification_duplicate_borderline_distinct(self):
        from apps.tenant_core.services_transformation import TransformationPipeline

        self.assertEqual(TransformationPipeline.classify_sequence_pair(0.9955, 4.762, 2), 'DUPLICATE')
        self.assertEqual(TransformationPipeline.classify_sequence_pair(0.9907, 6.055, 4), 'BORDERLINE')
        self.assertEqual(TransformationPipeline.classify_sequence_pair(0.9888, 7.238, 4), 'BORDERLINE')
        self.assertEqual(TransformationPipeline.classify_sequence_pair(0.9438, 15.633, 7), 'DISTINCT')

    def test_borderline_sequence_preserves_candidates_with_review_required(self):
        import io
        from PIL import Image, ImageDraw
        from apps.tenant_core.services_transformation import TransformationPipeline

        # Two images that differ subtly in the torso (SSIM ~0.990, BORDERLINE)
        def _img(rect_color):
            im = Image.new('RGB', (200, 300), (245, 245, 245))
            d = ImageDraw.Draw(im)
            d.rectangle([50, 45, 150, 255], fill=rect_color)
            buf = io.BytesIO()
            im.save(buf, format='PNG')
            return buf.getvalue()

        b1 = _img((165, 115, 95))
        b2 = _img((158, 108, 88))
        from unittest.mock import patch
        with (
            patch('apps.tenant_core.services_transformation._compute_ssim', return_value=0.9907),
            patch('apps.tenant_core.services_transformation._compute_dhash', return_value=4),
        ):
            report = TransformationPipeline.validate_sequence(
                {'checkpoint_1': {'id': 'checkpoint_1', 'order': 1}, 'checkpoint_2': {'id': 'checkpoint_2', 'order': 2}},
                {'checkpoint_1': b1, 'checkpoint_2': b2},
                is_generative=True,
                expected_ids=['checkpoint_1', 'checkpoint_2'],
            )
        self.assertTrue(report['passed'])
        self.assertEqual(report['status'], 'REVIEW_REQUIRED')
        self.assertTrue(report['requires_human_review'])
        self.assertEqual(report['affected_ids'], [])
        self.assertEqual(len(report['warnings']), 1)
        self.assertEqual(report['warnings'][0]['classification'], 'BORDERLINE')

    def test_background_only_change_still_rejected_as_near_duplicate(self):
        import io
        from PIL import Image, ImageDraw
        from apps.tenant_core.services_transformation import TransformationPipeline

        def _img(bg_color):
            im = Image.new('RGB', (200, 300), bg_color)
            d = ImageDraw.Draw(im)
            d.rectangle([35, 35, 165, 265], fill=(160, 115, 95))
            buf = io.BytesIO()
            im.save(buf, format='PNG')
            return buf.getvalue()

        b_base = _img((245, 245, 245))
        b_bg_changed = _img((20, 20, 20))
        verdict = TransformationPipeline.validate_output(
            b_bg_changed,
            baseline_norm={'nose': (0.5, 0.1), 'left_shoulder': (0.4, 0.25), 'right_shoulder': (0.6, 0.25), 'left_hip': (0.42, 0.55), 'right_hip': (0.58, 0.55)},
            baseline_bytes=b_base,
            baseline_size=(200, 300),
            check_duplicate=True,
        )
        self.assertFalse(verdict['accepted'])
        self.assertEqual(verdict['failure_code'], 'NEAR_DUPLICATE_OUTPUT')
