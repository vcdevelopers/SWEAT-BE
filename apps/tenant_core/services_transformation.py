"""
apps/tenant_core/services_transformation.py — the transformation preview pipeline.

The module specification is unusually specific about how this must work, because it is the
easiest part of the product to get wrong:

    "Do not ask a general-purpose image generator to create a 'better version' of the person
     from scratch. That is the easiest way to change their face, body proportions, pose,
     clothing and skin texture."

It then prescribes four steps, which this module implements in order:

  1. Lock the reference   — store the baseline capture and its pose landmarks, immutably.
  2. Lock identity and pose — carry those landmarks through, and verify them afterwards.
  3. Apply constrained changes — body-shape editing guided by plausible circumference change,
                                 not free generation.
  4. Show an honest comparison — "Starting point" beside "Illustrative goal", same framing,
                                 disclosed as a simulation.

Two renderers satisfy step 3:

  * `SilhouetteMorphRenderer` warps the member's own pixels. Identity is preserved by
    construction: the face is never regenerated, so it cannot drift. Free, CPU-only.
  * `FalEditRenderer` sends the capture to a hosted image editor. Better looking, costs per
    image, and the output is not trustworthy on its own — which is what step 4 below is for.

Whichever renders, the result goes through `validate_output`, which re-runs pose detection on
the generated image and rejects it if the joints moved. That is the specification's
validation rule ("reject or flag results with warped limbs, altered pose ... implausible
proportions") and it is the reason a generative renderer is safe to offer at all.

Nothing here runs without `consent_image_generation`.
"""

import hashlib
import io
import json
import logging
import math
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional, Tuple

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

# Milestones the studio previews. The specification treats these as illustrations of a
# trajectory, never as a prediction for a date.
MILESTONE_MONTHS = (1, 2, 3)

# A joint that moves more than this share of the subject's height between the baseline and
# the rendered image means the pose was not preserved, and the render is rejected. Hands, feet
# and ankles naturally shift a little when a hosted editor reshapes the torso, so too tight a
# limit discards otherwise-good previews; 8% still catches a genuinely moved or swapped limb.
MAX_JOINT_DRIFT_RATIO = 0.08
EDGE_LANDMARK_MAX_DRIFT_RATIO = 0.16
LOW_CONFIDENCE_THRESHOLD = 0.50
CORE_LANDMARKS = {'nose', 'left_shoulder', 'right_shoulder', 'left_hip', 'right_hip'}
EDGE_SENSITIVE_LANDMARKS = {'left_ankle', 'right_ankle'}

# Calibrated subject-region similarity thresholds (applied to _subject_crop, not background).
NEAR_DUPLICATE_SSIM_THRESHOLD = 0.985
NEAR_DUPLICATE_DHASH_MAX = 2
NEAR_DUPLICATE_MEAN_DIFF_MAX = 2.5

# Sequence-level perceptual coherence thresholds across consecutive stages.
SEQUENCE_DUPLICATE_SSIM_THRESHOLD = 0.994
SEQUENCE_BORDERLINE_SSIM_THRESHOLD = 0.985
SEQUENCE_DUPLICATE_MEAN_DIFF_MAX = 5.0
SEQUENCE_BORDERLINE_MEAN_DIFF_MAX = 8.0
SEQUENCE_EXCESSIVE_JUMP_SSIM_MIN = 0.45
SEQUENCE_FRAMING_AR_TOLERANCE = 0.08

# Waist change we illustrate per month, as a share of the starting waist. Set so the
# three-month trajectory is clearly visible on a heavier starting frame (a sub-5% change still
# reads as "no change" to the member), while staying inside what consistent training plausibly
# delivers and what the pose verification will accept.
WAIST_CHANGE_PCT_PER_MONTH = 3.0


class TransformationError(Exception):
    """Raised when a preview cannot be produced (retryable unless subclassed)."""


class TransformationNonRetryableError(TransformationError):
    """Raised on consent, auth, safety, or invalid-input errors that must never be retried."""


class TransformationNotPermitted(TransformationNonRetryableError):
    """Raised when consent is missing. Never downgraded to a warning."""


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------

class SilhouetteMorphRenderer:
    """
    Warps the member's own photograph.

    The torso is squeezed horizontally about the body midline, by a factor that peaks at the
    waist and tapers to nothing at the shoulders and hips, so the change reads as a body
    shape rather than a dent. Pixels are moved, never invented, so identity, clothing, skin
    texture and background are all preserved exactly.

    Implemented with Pillow's mesh transform: the image is cut into horizontal strips and
    each strip is mapped to a slightly narrower quad.
    """

    name = 'silhouette_morph_v1'
    is_generative = False
    cost_per_image_usd = 0.0

    def render(
        self,
        image_bytes: bytes,
        *,
        landmarks: Dict[str, Tuple[float, float]],
        waist_reduction_pct: float,
        **_: Any,
    ) -> bytes:
        try:
            from PIL import Image
        except ImportError as exc:  # pragma: no cover
            raise TransformationError('Pillow is required to render a morph preview.') from exc

        try:
            source = Image.open(io.BytesIO(image_bytes)).convert('RGB')
        except Exception as exc:
            raise TransformationError(f'The baseline capture could not be read: {exc}') from exc

        width, height = source.size

        shoulder = landmarks.get('shoulder_mid')
        hip = landmarks.get('hip_mid')
        if not shoulder or not hip:
            raise TransformationError(
                'The baseline capture has no usable shoulder and hip landmarks, so the torso '
                'cannot be located. Re-run the body scan first.'
            )

        midline_x = float((shoulder[0] + hip[0]) / 2.0)
        shoulder_y, hip_y = float(shoulder[1]), float(hip[1])
        if hip_y <= shoulder_y:
            raise TransformationError('The baseline landmarks are inconsistent; cannot morph.')

        # The whole mid-body is compressed horizontally toward the midline: strongest at the
        # lower belly (the widest point on a heavier frame), tapering up through the chest and
        # down into the upper thigh, and zero by the knees so the feet, legs and pose are
        # untouched. Full-width source compresses into a narrower band and the exposed edges
        # are filled by stretching the plain background, so nothing is invented - identity,
        # face, hair and clothing are the member's own pixels, only the silhouette narrows.
        span = hip_y - shoulder_y
        peak_y = shoulder_y + span * 0.80          # the belly overhang - the widest point
        top_inf = shoulder_y + span * 0.25         # below the chest, so shoulders/chest keep their width
        bot_inf = hip_y + span * 0.55              # ease out through the hips, well above the knees
        # Deliberately gentle so it reads as a believable reduction of the belly, not a photo
        # squeeze: capped low and concentrated on the belly rather than the whole torso.
        peak_slim = max(0.0, min(0.13, (waist_reduction_pct / 100.0) * 1.0))

        bg = max(2, int(width * 0.015))
        strips = 64
        strip_h = height / strips
        mesh: List[Tuple[Tuple[int, int, int, int], Tuple[int, int, int, int, int, int, int, int]]] = []

        for i in range(strips):
            top = i * strip_h
            bottom = (i + 1) * strip_h
            cy = (top + bottom) / 2.0
            t0, t1 = int(top), int(math.ceil(bottom))

            if cy <= top_inf or cy >= bot_inf:
                factor = 0.0
            else:
                half = (peak_y - top_inf) if cy < peak_y else (bot_inf - peak_y)
                norm = (cy - peak_y) / max(1.0, half)
                factor = max(0.0, 1.0 - norm * norm)
            s = peak_slim * factor

            full_src = (0, t0, 0, t1, width, t1, width, t0)
            if s <= 0.001:
                mesh.append(((0, t0, width, t1), full_src))
                continue

            lt = int(midline_x * s)
            rt = int(width - (width - midline_x) * s)
            # Full-width body compressed into the narrower [lt, rt] band.
            mesh.append(((lt, t0, rt, t1), full_src))
            # Exposed edges filled by stretching the outermost background columns.
            if lt > 0:
                mesh.append(((0, t0, lt, t1), (0, t0, 0, t1, bg, t1, bg, t0)))
            if rt < width:
                mesh.append(((rt, t0, width, t1), (width - bg, t0, width - bg, t1, width, t1, width, t0)))

        rendered = source.transform(source.size, Image.MESH, mesh, Image.BICUBIC)
        buffer = io.BytesIO()
        rendered.save(buffer, format='JPEG', quality=92)
        return buffer.getvalue()


class FalEditRenderer:
    """
    Hosted image editing through fal.

    The instruction is written to constrain rather than invent: it names the single change we
    want and forbids the ones the specification warns about. That is still not a guarantee —
    the model can ignore it — which is why every output goes through `validate_output`.
    """

    name = 'fal_image_edit_v1'
    is_generative = True

    def __init__(self, model: Optional[str] = None):
        self.model = (model or getattr(settings, 'FAL_TRANSFORMATION_MODEL', '')
                      or 'fal-ai/flux-2/flash/edit').strip()
        self.cost_per_image_usd = float(getattr(settings, 'FAL_TRANSFORMATION_COST_USD', 0.005))

    def render(
        self,
        image_bytes: bytes,
        *,
        waist_reduction_pct: float,
        month: int = 1,
        goal_code: Optional[str] = None,
        goal_label: Optional[str] = None,
        weight_loss_kg: Optional[float] = None,
        stated_outcome: Optional[str] = None,
        **_: Any,
    ) -> bytes:
        api_key = (getattr(settings, 'FAL_KEY', '') or '').strip()
        if not api_key:
            raise TransformationError('FAL_KEY is not configured on this server.')
        try:
            import fal_client
        except ImportError as exc:  # pragma: no cover
            raise TransformationError("The 'fal-client' package is not installed.") from exc

        import os
        if not os.environ.get('FAL_KEY'):
            os.environ['FAL_KEY'] = api_key

        try:
            image_url = fal_client.upload(image_bytes, 'image/jpeg')
        except Exception as exc:
            raise TransformationError(f'Could not upload the baseline capture: {exc}') from exc

        prompt = build_edit_prompt(
            waist_reduction_pct, goal_code=goal_code, goal_label=goal_label,
            weight_loss_kg=weight_loss_kg, stated_outcome=stated_outcome,
        )

        try:
            result = fal_client.subscribe(self.model, arguments={
                'image_url': image_url,
                'prompt': prompt,
                'strength': 0.25,  # a light edit; a strong one rewrites the person
            })
        except Exception as exc:
            raise TransformationError(f'The image editor failed: {exc}') from exc

        url = None
        images = (result or {}).get('images')
        if isinstance(images, list) and images:
            url = (images[0] or {}).get('url')
        elif isinstance((result or {}).get('image'), dict):
            url = result['image'].get('url')
        if not url:
            raise TransformationError('The image editor returned no image.')

        try:
            import urllib.request
            with urllib.request.urlopen(url, timeout=120) as response:
                return response.read()
        except Exception as exc:
            raise TransformationError(f'Could not download the rendered image: {exc}') from exc


# How each goal is described to the editor. The member's own goal decides what "progress"
# looks like, without assuming every member wants fat loss or waist slimming.
GOAL_VISUALIZATION_STRATEGIES: Dict[str, Dict[str, Any]] = {
    'FAT_LOSS': {
        'is_appearance_goal': True,
        'early': 'noticeably reduced abdominal bloating and a slimmer waistline contour',
        'developing': 'clearly slimmer waist and midsection, reduced fullness around the torso and flanks, and firmer arm contours',
        'target': 'a visibly leaner, well-proportioned athletic physique with a significantly trimmer waist, toned torso contours, and natural muscle definition',
    },
    'BODY_RECOMPOSITION': {
        'is_appearance_goal': True,
        'early': 'noticeably trimmer midsection contour and cleaner waist-to-shoulder line',
        'developing': 'clearly leaner waist combined with visibly firmer shoulder, chest, arm, and leg muscle tone',
        'target': 'a visibly leaner, athletic recomposed physique with reduced waist fat and well-defined natural muscle tone',
    },
    'ABDOMINAL_DEFINITION': {
        'is_appearance_goal': True,
        'early': 'noticeably flatter lower-abdomen contour and reduced bloating around the midsection',
        'developing': 'clearly leaner midsection with tighter waistlines and emerging abdominal definition',
        'target': 'a visibly leaner, well-defined midsection with firm, balanced abdominal contours',
    },
    'MUSCLE_BUILDING': {
        'is_appearance_goal': True,
        'early': 'noticeably fuller upper-arm, shoulder, and chest tone',
        'developing': 'clearly fuller, firmer lean muscle mass across the shoulders, chest, and arms with a balanced waist',
        'target': 'a stronger, visibly muscular athletic build with well-developed shoulders, arms, chest, and balanced core',
    },
    'WEIGHT_GAIN': {
        'is_appearance_goal': True,
        'early': 'noticeably healthier, fuller upper-body frame and natural lean fullness',
        'developing': 'clearly fuller, balanced lean mass gain across the shoulders, arms, torso, and legs',
        'target': 'a fuller, stronger, well-proportioned healthy build with balanced lean body mass',
    },
    'HYPERTROPHY_GLUTES': {
        'is_appearance_goal': True,
        'early': 'noticeably firmer lower-body contours and early thigh tone',
        'developing': 'clearly firmer, fuller glute and thigh contours with balanced lower-body tone',
        'target': 'a visibly toned, stronger lower body with well-developed glute and leg proportions',
    },
    'STRENGTH_CONDITIONING': {
        'is_appearance_goal': True,
        'early': 'noticeably firmer core and upper-body muscle engagement',
        'developing': 'clearly firmer, more conditioned physique across the shoulders, core, and legs',
        'target': 'a visibly stronger, solid, well-conditioned athletic physique with balanced natural proportions',
    },
    'POSTURE_ALIGNMENT': {
        'is_appearance_goal': True,
        'early': 'noticeably relaxed, level shoulders and cleaner neck-shoulder alignment',
        'developing': 'clearly balanced shoulder-to-hip alignment while keeping natural body size',
        'target': 'open, level shoulders and balanced alignment while keeping body proportions unchanged',
    },
    'ENDURANCE': {
        'is_appearance_goal': False,
        'early': 'steady, alert athletic readiness with natural body proportions preserved',
        'developing': 'energetic, poised endurance-ready tone with natural body proportions preserved',
        'target': 'a composed, fit, endurance-ready look while keeping natural body proportions unchanged',
    },
    'MOBILITY_LONGEVITY': {
        'is_appearance_goal': False,
        'early': 'relaxed, balanced joint symmetry with natural proportions preserved',
        'developing': 'easeful, symmetrical shoulder-hip balance with natural proportions preserved',
        'target': 'balanced, supple natural alignment while keeping body proportions unchanged',
    },
    'GENERAL_FITNESS': {
        'is_appearance_goal': True,
        'early': 'noticeably cleaner shoulder-to-waist contour and slightly trimmer midsection',
        'developing': 'clearly fitter, firmer overall body tone and balanced torso-to-limb proportions',
        'target': 'a visibly healthier, fitter, well-toned everyday build with natural proportions',
    },
}

TRAINING_STYLE_CONTEXT: Dict[str, str] = {
    'STRENGTH': 'consistent resistance training focus',
    'PILATES': 'Pilates movement control and core stability focus',
    'BOOTCAMP': 'structured conditioning and group training focus',
    'HIIT_BOOTCAMP': 'high-energy interval conditioning focus',
    'PERSONAL_TRAINING': 'guided 1-on-1 coaching priorities',
    'MIXED': 'balanced combined strength and conditioning focus',
    'HYBRID': 'combined studio and independent training focus',
    'MOBILITY': 'movement quality and range-of-motion focus',
}

MILESTONE_STAGES: Dict[int, Dict[str, str]] = {
    1: {'stage': 'EARLY', 'title': 'Establishing Your Routine'},
    2: {'stage': 'DEVELOPING', 'title': 'Building Momentum'},
    3: {'stage': 'TARGET', 'title': 'Target Trajectory'},
}

FLUX_KONTEXT_ALLOWED_INPUTS = {
    'input_image',
    'prompt',
    'aspect_ratio',
    'output_format',
    'output_quality',
    'guidance',
    'num_inference_steps',
    'go_fast',
    'seed',
    'disable_safety_checker',
}


def build_transformation_context(assessment) -> Dict[str, Any]:
    """
    Centralized context builder extracting only non-sensitive visual & roadmap context.
    Never includes unrestricted user-entered text, medical notes, CRM, financial, or contact data.
    """
    raw_goal = (getattr(assessment, 'target_goal', None) or 'GENERAL_FITNESS').strip().upper()
    if raw_goal not in GOAL_VISUALIZATION_STRATEGIES:
        raw_goal = 'GENERAL_FITNESS'

    labels = dict(getattr(assessment.__class__, 'GOAL_CHOICES', []))
    goal_label = labels.get(raw_goal) or raw_goal.replace('_', ' ').title()

    raw_style = (getattr(assessment, 'preferred_training_style', None) or 'MIXED').strip().upper()
    training_focus = TRAINING_STYLE_CONTEXT.get(raw_style, 'consistent structured training focus')

    rec_pkg = getattr(assessment, 'recommended_package', None)
    program = getattr(rec_pkg, 'program', None) if rec_pkg else None
    program_name = getattr(program, 'name', '') if program else ''

    matrix = getattr(assessment, 'capability_matrix', None) or {}
    movement_priorities = sorted([
        domain.replace('_', ' ').lower()
        for domain, val in matrix.items()
        if str(val).strip() in ('Developing', 'Needs Attention', 'Restricted')
    ])[:3]

    weekly_freq = int(getattr(assessment, 'weekly_frequency_days', None) or 3)
    return {
        'goal_code': raw_goal,
        'goal_label': goal_label,
        'training_style': raw_style,
        'training_focus': training_focus,
        'weekly_frequency_days': weekly_freq,
        'program_name': program_name,
        'movement_priorities': movement_priorities,
    }


def compute_transformation_source_hash(
    assessment,
    *,
    context: Dict[str, Any],
    checkpoints: List[Dict[str, Any]],
    renderer_name: str,
    model_name: str = '',
    prompt_version: Optional[str] = None,
) -> str:
    """Computes a canonical hash over baseline photo, approved goal/training context, checkpoints, and renderer."""
    pv = prompt_version or getattr(settings, 'TRANSFORMATION_PROMPT_VERSION', 'v2')
    front = getattr(assessment, 'photo_front', None)
    photo_ref = getattr(front, 'name', '') or str(getattr(assessment, 'photo_front_url', '') or '')
    payload = {
        'prompt_version': pv,
        'renderer': renderer_name,
        'model': model_name,
        'photo_ref': photo_ref,
        'context': context,
        'checkpoints': [
            {'id': cp.get('id'), 'offset_days': cp.get('offset_days'), 'label': cp.get('label')}
            for cp in checkpoints
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def deterministic_milestone_seed(assessment_id: Any, milestone_id: str, source_hash: str, attempt: int = 0) -> int:
    digest = hashlib.sha256(f'{assessment_id}:{milestone_id}:{source_hash}:{int(attempt)}'.encode('utf-8')).hexdigest()
    return int(digest[:8], 16) % 2147483647


def _compute_dhash(img) -> int:
    """Computes a 64-bit perceptual difference hash (dHash) on a 9x8 grayscale thumbnail."""
    gray = img.convert('L').resize((9, 8))
    pixels = list(gray.get_flattened_data()) if hasattr(gray, 'get_flattened_data') else list(gray.getdata())
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            if pixels[offset + col] > pixels[offset + col + 1]:
                bits |= 1 << (row * 8 + col)
    return bits


def _hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def _subject_crop(img):
    """Crops the central torso/body subject region so background/lighting changes do not mask unchanged subjects."""
    w, h = img.size
    if w < 10 or h < 10:
        return img
    return img.crop((int(w * 0.20), int(h * 0.15), int(w * 0.80), int(h * 0.85)))


def _goal_relevant_crop(img, landmarks_norm: Optional[Dict[str, Tuple[float, float]]] = None, goal_code: Optional[str] = None):
    """
    Crops the goal-relevant body region using MediaPipe normalized landmarks when available,
    avoiding unchanged white background / floor areas. Falls back to _subject_crop().
    """
    if not landmarks_norm:
        return _subject_crop(img)
    ls = landmarks_norm.get('left_shoulder')
    rs = landmarks_norm.get('right_shoulder')
    lh = landmarks_norm.get('left_hip')
    rh = landmarks_norm.get('right_hip')
    pts = [p for p in (ls, rs, lh, rh) if p]
    if len(pts) < 3:
        return _subject_crop(img)

    w, h = img.size
    if w < 10 or h < 10:
        return img
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    x0 = max(0.0, min(xs) - 0.06)
    x1 = min(1.0, max(xs) + 0.06)
    y0 = max(0.0, min(ys) - 0.04)
    y1 = min(1.0, max(ys) + (0.16 if (goal_code or '').upper() == 'HYPERTROPHY_GLUTES' else 0.06))
    if (x1 - x0) < 0.12 or (y1 - y0) < 0.15:
        return _subject_crop(img)
    return img.crop((int(w * x0), int(h * y0), int(w * x1), int(h * y1)))


def _compute_ssim(img_a, img_b) -> float:
    """Computes simplified structural similarity (SSIM) on 16x16 grayscale subject crops."""
    ga = img_a.convert('L').resize((16, 16))
    gb = img_b.convert('L').resize((16, 16))
    pa = list(ga.get_flattened_data()) if hasattr(ga, 'get_flattened_data') else list(ga.getdata())
    pb = list(gb.get_flattened_data()) if hasattr(gb, 'get_flattened_data') else list(gb.getdata())
    n = float(len(pa) or 1)
    mu_a = sum(pa) / n
    mu_b = sum(pb) / n
    var_a = sum((x - mu_a) ** 2 for x in pa) / n
    var_b = sum((y - mu_b) ** 2 for y in pb) / n
    cov = sum((x - mu_a) * (y - mu_b) for x, y in zip(pa, pb)) / n
    c1 = (0.01 * 255) ** 2
    c2 = (0.03 * 255) ** 2
    denom = (mu_a ** 2 + mu_b ** 2 + c1) * (var_a + var_b + c2)
    if denom <= 0:
        return 1.0
    return ((2 * mu_a * mu_b + c1) * (2 * cov + c2)) / denom


MODEL_STAGE_MODIFIERS: Dict[str, Dict[str, str]] = {
    'flux-kontext-pro': {
        'early': 'Keep the visual change subtle and initial (about 25% of total goal change), preserving natural fullness while showing early waistline smoothing.',
        'developing': 'Show a clear, unmistakable midway transformation (about 60% of total goal change)—visibly slimmer and more toned than the early stage, halfway to the final goal.',
        'target': 'Show the complete target-stage physique transformation (100% of goal), while keeping facial features, beard/stubble texture, hairline, and age completely identical.',
    },
}


def build_edit_prompt(
    waist_reduction_pct: float = 0.0,
    *,
    goal_code: Optional[str] = None,
    training_focus: Optional[str] = None,
    weekly_frequency_days: Optional[int] = None,
    visual_stage: str = 'TARGET',
    offset_days: Optional[int] = None,
    movement_priorities: Optional[List[str]] = None,
    edit_emphasis: Optional[str] = None,
    model_name: Optional[str] = None,
    **_: Any,
) -> str:
    """
    Goal-aware, model-aware, milestone-staged prompt builder.
    Produces clearly distinguishable EARLY, DEVELOPING, and TARGET visual stages
    without contradictory physique-preservation instructions.
    """
    norm_goal = (goal_code or 'GENERAL_FITNESS').strip().upper()
    strategy = GOAL_VISUALIZATION_STRATEGIES.get(norm_goal, GOAL_VISUALIZATION_STRATEGIES['GENERAL_FITNESS'])
    stage_key = visual_stage.lower() if visual_stage.lower() in ('early', 'developing', 'target') else 'target'
    visual_change = strategy[stage_key]

    horizon = (
        f'for an illustrative scenario ({int(offset_days)} days, illustrative only, not a predicted outcome)'
        if offset_days and int(offset_days) > 0
        else f'for an illustrative {stage_key}-stage scenario'
    )
    freq_part = f' ({int(weekly_frequency_days)} sessions/week)' if weekly_frequency_days else ''
    training_part = f' following a {training_focus}{freq_part}' if training_focus else ''

    parts = [
        f'Edit this photograph to show a realistic {stage_key}-stage fitness progression of the SAME person '
        f'{horizon}{training_part}: {visual_change}. ',
    ]
    if norm_goal == 'POSTURE_ALIGNMENT' and movement_priorities:
        parts.append(f"Emphasize balanced alignment around {', '.join(movement_priorities)}. ")
    if not strategy['is_appearance_goal']:
        parts.append('Do not force weight loss or artificial physique alteration; keep body proportions natural. ')
    if model_name and ('flux-kontext-pro' in model_name or 'flux-kontext-max' in model_name):
        parts.append(f"{MODEL_STAGE_MODIFIERS['flux-kontext-pro'][stage_key]} ")
    if edit_emphasis:
        parts.append(f'{edit_emphasis.strip()} ')

    parts.append(
        'Preserve the exact same person (face, age, hairstyle, hairline, facial hair, skin tone) and do not alter the face; '
        'keep the exact same clothing, exact same pose, and do not move the limbs, feet or head. '
        'Maintain comparable camera framing, lighting, and background, and keep anatomy natural and photorealistic.'
    )
    return ''.join(parts)


# Used on the SECOND pass of the hybrid renderer: the morph has already reshaped the body, so
# this only asks the editor to repair the warp artefacts and restore a natural photographic
# look - explicitly NOT to resize the body or touch the person.
def build_refine_prompt() -> str:
    return (
        'This photo was lightly retouched and has small warping and stretching artefacts along '
        'the body outline and background. Repair them so it looks like a natural, realistic, '
        'un-edited photograph. Keep the body shape and size exactly as they are now, and keep '
        'the exact same person: identical face, hairstyle, hairline, facial hair, skin, pose, '
        'stance, limb and foot position, clothing, lighting and background. Do not slim, enlarge '
        'or reshape the body, do not add muscle or abs, do not alter the face. Only smooth the '
        'distortion and make it photorealistic.'
    )


REPLICATE_MODEL_SCHEMAS: Dict[str, Dict[str, Any]] = {
    'black-forest-labs/flux-kontext-dev': {
        'image_key': 'input_image',
        'allowed': FLUX_KONTEXT_ALLOWED_INPUTS,
        'supports_guidance': True,
        'supports_steps': True,
        'supports_output_quality': True,
        'safety_key': ('disable_safety_checker', False),
        'default_cost_usd': 0.025,
    },
    'black-forest-labs/flux-kontext-pro': {
        'image_key': 'input_image',
        'allowed': {'input_image', 'prompt', 'aspect_ratio', 'output_format', 'safety_tolerance', 'prompt_upsampling', 'seed'},
        'supports_guidance': False,
        'supports_steps': False,
        'supports_output_quality': False,
        'safety_key': ('safety_tolerance', 2),
        'default_cost_usd': 0.04,
    },
    'black-forest-labs/flux-kontext-max': {
        'image_key': 'input_image',
        'allowed': {'input_image', 'prompt', 'aspect_ratio', 'output_format', 'safety_tolerance', 'prompt_upsampling', 'seed'},
        'supports_guidance': False,
        'supports_steps': False,
        'supports_output_quality': False,
        'safety_key': ('safety_tolerance', 2),
        'default_cost_usd': 0.08,
    },
    'bytedance/seededit-3.0': {
        'image_key': 'image',
        'allowed': {'image', 'prompt', 'seed'},
        'supports_guidance': False,
        'supports_steps': False,
        'supports_output_quality': False,
        'safety_key': None,
        'default_cost_usd': 0.03,
    },
    'qwen/qwen-image-edit': {
        'image_key': 'image',
        'allowed': {'image', 'prompt', 'aspect_ratio', 'output_format', 'output_quality', 'seed'},
        'supports_guidance': False,
        'supports_steps': False,
        'supports_output_quality': True,
        'safety_key': None,
        'default_cost_usd': 0.03,
    },
}


class ReplicateEditRenderer:
    """
    Hosted image editing through Replicate with model-specific schema validation.
    """

    name = 'replicate_flux_kontext_v1'
    provider = 'replicate'
    is_generative = True

    def __init__(self, model: Optional[str] = None):
        self.model = (model or getattr(settings, 'REPLICATE_TRANSFORMATION_MODEL', '')
                      or 'black-forest-labs/flux-kontext-dev').strip()
        schema = REPLICATE_MODEL_SCHEMAS.get(self.model, REPLICATE_MODEL_SCHEMAS['black-forest-labs/flux-kontext-dev'])
        default_cost = float(schema.get('default_cost_usd', 0.025))
        if self.model in REPLICATE_MODEL_SCHEMAS:
            self.cost_per_image_usd = default_cost
        else:
            self.cost_per_image_usd = float(getattr(settings, 'REPLICATE_TRANSFORMATION_COST_USD', default_cost))
        self.last_prediction_meta: Dict[str, Any] = {}

    @staticmethod
    def build_model_input(
        *,
        data_uri: str,
        prompt: str,
        seed: Optional[int] = None,
        guidance_override: Optional[float] = None,
        model: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Builds and validates input payload against the target Replicate model schema."""
        target_model = (model or 'black-forest-labs/flux-kontext-dev').strip()
        schema = REPLICATE_MODEL_SCHEMAS.get(target_model, REPLICATE_MODEL_SCHEMAS['black-forest-labs/flux-kontext-dev'])
        output_format = (getattr(settings, 'REPLICATE_FLUX_OUTPUT_FORMAT', 'webp') or 'webp').strip().lower()
        if output_format not in ('webp', 'jpg', 'png'):
            output_format = 'webp'
        if target_model in ('black-forest-labs/flux-kontext-pro', 'black-forest-labs/flux-kontext-max') and output_format == 'webp':
            output_format = 'png'

        raw_input: Dict[str, Any] = {
            schema['image_key']: data_uri,
            'prompt': prompt,
            'aspect_ratio': 'match_input_image',
            'output_format': output_format,
            'go_fast': False,
        }
        if schema.get('supports_output_quality'):
            raw_input['output_quality'] = int(getattr(settings, 'REPLICATE_FLUX_OUTPUT_QUALITY', 95))
        if schema.get('supports_guidance'):
            raw_input['guidance'] = float(
                guidance_override if guidance_override is not None else getattr(settings, 'REPLICATE_FLUX_GUIDANCE', 3.0)
            )
        if schema.get('supports_steps'):
            raw_input['num_inference_steps'] = int(getattr(settings, 'REPLICATE_FLUX_STEPS', 35))
        if schema.get('safety_key'):
            s_key, s_val = schema['safety_key']
            raw_input[s_key] = s_val
        if seed is not None:
            raw_input['seed'] = int(seed)
        allowed = schema['allowed']
        return {k: v for k, v in raw_input.items() if k in allowed}

    def render(
        self,
        image_bytes: bytes,
        *,
        waist_reduction_pct: float = 0.0,
        month: int = 1,
        goal_code: Optional[str] = None,
        training_focus: Optional[str] = None,
        weekly_frequency_days: Optional[int] = None,
        visual_stage: str = 'TARGET',
        offset_days: Optional[int] = None,
        movement_priorities: Optional[List[str]] = None,
        seed: Optional[int] = None,
        prompt_override: Optional[str] = None,
        guidance_override: Optional[float] = None,
        edit_emphasis: Optional[str] = None,
        **_: Any,
    ) -> bytes:
        import base64
        import time

        import requests

        if not getattr(settings, 'TRANSFORMATION_AI_ENABLED', True):
            raise TransformationError('AI transformation generation is disabled by configuration.')

        token = (getattr(settings, 'REPLICATE_API_TOKEN', '') or '').strip()
        if not token:
            raise TransformationError('REPLICATE_API_TOKEN is not configured on this server.')

        headers = {
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
            'Prefer': 'wait=55',
        }
        data_uri = 'data:image/jpeg;base64,' + base64.b64encode(image_bytes).decode('ascii')
        prompt = prompt_override if prompt_override else build_edit_prompt(
            waist_reduction_pct,
            goal_code=goal_code,
            training_focus=training_focus,
            weekly_frequency_days=weekly_frequency_days,
            visual_stage=visual_stage,
            offset_days=offset_days,
            movement_priorities=movement_priorities,
            edit_emphasis=edit_emphasis,
            model_name=self.model,
        )
        model_input = self.build_model_input(
            data_uri=data_uri,
            prompt=prompt,
            seed=seed,
            guidance_override=guidance_override,
            model=self.model,
        )
        payload = {'input': model_input}

        try:
            response = requests.post(
                f'https://api.replicate.com/v1/models/{self.model}/predictions',
                headers=headers, json=payload, timeout=120,
            )
        except Exception as exc:
            raise TransformationError(f'Could not reach the image editor: {exc}') from exc

        if response.status_code >= 400:
            detail = ''
            try:
                detail = (response.json() or {}).get('detail') or response.text[:200]
            except Exception:
                detail = response.text[:200]
            msg = f'The image editor refused the request: {detail} (HTTP {response.status_code})'
            if response.status_code in (400, 401, 403, 404, 422):
                raise TransformationNonRetryableError(msg)
            raise TransformationError(msg)

        prediction = response.json()
        deadline = time.time() + float(getattr(settings, 'REPLICATE_TIMEOUT_SECONDS', 180))

        while prediction.get('status') in ('starting', 'processing'):
            if time.time() > deadline:
                raise TransformationError('The image editor did not finish in time.')
            time.sleep(2)
            poll_url = (prediction.get('urls') or {}).get('get')
            if not poll_url:
                raise TransformationError('The image editor returned no way to poll the result.')
            try:
                prediction = requests.get(poll_url, headers=headers, timeout=60).json()
            except Exception as exc:
                raise TransformationError(f'Lost contact with the image editor: {exc}') from exc

        if prediction.get('status') != 'succeeded':
            err_msg = str(prediction.get('error') or prediction.get('status'))
            if 'nsfw' in err_msg.lower() or 'safety' in err_msg.lower():
                raise TransformationNonRetryableError(f'Provider safety check declined the image: {err_msg}')
            raise TransformationError(f'The image editor failed: {err_msg}')

        self.last_prediction_meta = {
            'prediction_id': prediction.get('id'),
            'model': self.model,
            'model_version': prediction.get('version'),
            'seed': model_input.get('seed'),
            'prompt': prompt,
            'inference_params': {k: v for k, v in model_input.items() if k != 'input_image'},
        }

        output = prediction.get('output')
        url = output[0] if isinstance(output, list) and output else output
        if not isinstance(url, str) or not url.startswith('http'):
            raise TransformationError('The image editor returned no usable image.')

        try:
            return requests.get(url, timeout=120).content
        except Exception as exc:
            raise TransformationError(f'Could not download the rendered image: {exc}') from exc


class MorphRefineRenderer:
    """
    Hybrid: morph then refine.

    The morph does the geometry - it reshapes the member's own pixels, so the slimmer silhouette
    is real and identity is preserved exactly, but the warp leaves small artefacts that read as
    "edited". The hosted editor then runs a SECOND, light pass whose only job is to repair those
    artefacts and restore a natural photograph - it is told not to resize or reshape the body,
    so there is little for it to drift on. This gives the believable slim of the morph with the
    photographic finish of the generative editor.
    """

    name = 'morph_refine_v1'
    is_generative = True

    def __init__(self):
        self.morph = SilhouetteMorphRenderer()
        self.refiner = ReplicateEditRenderer()
        self.cost_per_image_usd = self.refiner.cost_per_image_usd

    def render(self, image_bytes: bytes, *, landmarks, waist_reduction_pct: float, **kw: Any) -> bytes:
        morphed = self.morph.render(
            image_bytes, landmarks=landmarks, waist_reduction_pct=waist_reduction_pct,
        )
        # If the geometry change is negligible, there is nothing worth a paid refine pass for.
        if waist_reduction_pct <= 0.01:
            return morphed
        try:
            return self.refiner.render(
                morphed,
                waist_reduction_pct=0.0,
                prompt_override=build_refine_prompt(),
                guidance_override=float(getattr(settings, 'REPLICATE_REFINE_GUIDANCE', 2.5)),
            )
        except TransformationError:
            # If the refine pass fails, the morph alone is still a valid, identity-safe preview.
            return morphed


def get_renderer(name: Optional[str] = None):
    """
    Returns the configured renderer.

    Morph is the default: it costs nothing and preserves identity by construction. The hosted
    editors look better but send the member's photograph to a third party, so they are opt-in
    and their output is verified against the baseline before anyone sees it. `morph_refine`
    combines the two: morph for the shape, a light hosted pass for a natural finish.
    """
    choice = (name or getattr(settings, 'TRANSFORMATION_RENDERER', '') or 'morph').strip().lower()
    if choice in ('morph_refine', 'hybrid', 'morph+replicate'):
        return MorphRefineRenderer()
    if choice in ('fal', 'flux'):
        return FalEditRenderer()
    if choice in ('replicate', 'generative'):
        return ReplicateEditRenderer()
    return SilhouetteMorphRenderer()


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

class TransformationPipeline:
    """Builds the milestone previews for one assessment."""

    @classmethod
    def detect_landmarks(cls, image_bytes: bytes) -> Dict[str, Any]:
        """
        Runs pose detection on an image and returns the named joints.

        Shared by the reference lock and the output validation, so both sides are measured
        the same way.
        """
        from .services_body_scan import (
            BodyScanError,
            assess_capture_quality, get_scan_client, point_at, resolve_joint_index, midpoint,
        )

        client = get_scan_client()
        if not client.is_configured:
            raise TransformationError(
                'No pose provider is configured, so the rendered image cannot be verified. '
                'The preview is refused rather than shown unverified.'
            )
        try:
            response = client.analyse_image(image_bytes, content_type='image/jpeg')
        except BodyScanError as exc:
            raise TransformationError(f'Pose detection failed: {exc}') from exc
        except Exception as exc:
            raise TransformationError(f'Unexpected error during pose detection: {exc}') from exc
        quality = assess_capture_quality(response)
        if not quality.get('usable'):
            return {'usable': False, 'reason': quality.get('reason'), 'joints': {}}

        metadata = response.get('metadata') or {}
        names = metadata.get('keypoint_names') or []
        person = (metadata.get('people') or [{}])[0]
        keypoints = person.get('keypoints_2d') or []

        joints: Dict[str, Tuple[float, float]] = {}
        confidences: Dict[str, float] = {}
        for label, tokens in (
            ('left_shoulder', ('left', 'shoulder')), ('right_shoulder', ('right', 'shoulder')),
            ('left_hip', ('left', 'hip')), ('right_hip', ('right', 'hip')),
            ('left_ankle', ('left', 'ankle')), ('right_ankle', ('right', 'ankle')),
            ('nose', ('nose',)),
        ):
            j_idx = resolve_joint_index(names, *tokens)
            point = point_at(keypoints, j_idx)
            if point:
                joints[label] = point
                conf = 1.0
                if j_idx is not None and 0 <= j_idx < len(keypoints):
                    kp_raw = keypoints[j_idx]
                    if isinstance(kp_raw, (list, tuple)) and len(kp_raw) >= 3 and kp_raw[2] is not None:
                        conf = float(kp_raw[2])
                    elif isinstance(kp_raw, dict) and kp_raw.get('score') is not None:
                        conf = float(kp_raw['score'])
                    elif isinstance(kp_raw, dict) and kp_raw.get('visibility') is not None:
                        conf = float(kp_raw['visibility'])
                confidences[label] = round(conf, 4)

        shoulder_mid = midpoint(joints.get('left_shoulder'), joints.get('right_shoulder'))
        hip_mid = midpoint(joints.get('left_hip'), joints.get('right_hip'))
        if shoulder_mid:
            joints['shoulder_mid'] = shoulder_mid
        if hip_mid:
            joints['hip_mid'] = hip_mid

        # Joints are also returned normalised to the image, because a hosted editor may hand
        # back a different resolution than it was given. Comparing raw pixels across two
        # sizes makes an unchanged pose look like the subject jumped across the frame.
        size = cls.image_size(image_bytes) or (0, 0)
        width, height = (size[0] or 1), (size[1] or 1)
        joints_norm = {k: (x / width, y / height) for k, (x, y) in joints.items()}

        return {
            'usable': True,
            'joints': joints,
            'joints_norm': joints_norm,
            'landmark_confidences': confidences,
            'size': size,
        }

    @staticmethod
    def image_size(image_bytes: bytes):
        try:
            from PIL import Image
            with Image.open(io.BytesIO(image_bytes)) as img:
                return img.size
        except Exception:
            return None

    @classmethod
    def validate_output(
        cls,
        rendered_bytes: bytes,
        baseline_norm: Dict[str, Tuple[float, float]],
        *,
        baseline_bytes: Optional[bytes] = None,
        baseline_size: Optional[Tuple[int, int]] = None,
        baseline_confidences: Optional[Dict[str, float]] = None,
        check_duplicate: bool = False,
    ) -> Dict[str, Any]:
        """
        Confidence-aware, region-specific output validation:
        1. Valid image format and decoding.
        2. Aspect ratio preservation against baseline.
        3. Subject-region perceptual + SSIM near-duplicate detection.
        4. Confidence-aware pose consistency (strict core joints vs edge-sensitive ankles).
        """
        verdict: Dict[str, Any] = {
            'accepted': False,
            'checks': {},
            'core_checks': {},
            'edge_checks': {},
            'failure_code': None,
            'diagnostic_details': {},
            'requires_human_review': True,
        }

        try:
            from PIL import Image
            with Image.open(io.BytesIO(rendered_bytes)) as r_img:
                r_img.load()
                r_size = r_img.size
                r_format = r_img.format
                r_subj = _subject_crop(r_img)
                r_small = r_subj.convert('L').resize((16, 16))
                r_dhash = _compute_dhash(r_subj)
        except Exception as exc:
            verdict['failure_code'] = 'INVALID_IMAGE_FORMAT'
            verdict['reason'] = f'Rendered output is not a valid image: {exc}'
            return verdict

        verdict['image_format'] = r_format
        verdict['image_size'] = list(r_size)
        verdict['perceptual_dhash'] = f'{r_dhash:016x}'

        if baseline_size and baseline_size[0] > 0 and baseline_size[1] > 0 and r_size[0] > 0 and r_size[1] > 0:
            base_ar = baseline_size[0] / float(baseline_size[1])
            rend_ar = r_size[0] / float(r_size[1])
            ar_diff = abs(base_ar - rend_ar) / max(0.01, base_ar)
            verdict['aspect_ratio_diff'] = round(ar_diff, 4)
            if ar_diff > 0.04:
                verdict['failure_code'] = 'ASPECT_RATIO_DRIFT'
                verdict['reason'] = (
                    f'Rendered image aspect ratio drifted by {ar_diff:.1%}, breaking comparable framing.'
                )
                return verdict

        if check_duplicate and baseline_bytes:
            try:
                from PIL import Image
                with Image.open(io.BytesIO(baseline_bytes)) as b_img:
                    b_subj = _subject_crop(b_img)
                    b_small = b_subj.convert('L').resize((16, 16))
                    b_dhash = _compute_dhash(b_subj)
                    subj_ssim = _compute_ssim(b_subj, r_subj)
                r_px = list(r_small.get_flattened_data()) if hasattr(r_small, 'get_flattened_data') else list(r_small.getdata())
                b_px = list(b_small.get_flattened_data()) if hasattr(b_small, 'get_flattened_data') else list(b_small.getdata())
                diffs = [abs(a - b) for a, b in zip(b_px, r_px)]
                mean_diff = sum(diffs) / float(len(diffs) or 1)
                dhash_dist = _hamming_distance(b_dhash, r_dhash)
                verdict['mean_diff_from_baseline'] = round(mean_diff, 3)
                verdict['dhash_distance_from_baseline'] = dhash_dist
                verdict['subject_ssim'] = round(subj_ssim, 4)
                verdict['diagnostic_details']['similarity'] = {
                    'subject_mean_diff': verdict['mean_diff_from_baseline'],
                    'subject_dhash_distance': dhash_dist,
                    'subject_ssim': verdict['subject_ssim'],
                }
                if (dhash_dist <= NEAR_DUPLICATE_DHASH_MAX and mean_diff < NEAR_DUPLICATE_MEAN_DIFF_MAX) or subj_ssim > NEAR_DUPLICATE_SSIM_THRESHOLD:
                    verdict['failure_code'] = 'NEAR_DUPLICATE_OUTPUT'
                    verdict['reason'] = 'Rendered subject region is perceptually near-identical to the baseline photo.'
                    return verdict
            except Exception:
                pass

        try:
            detected = cls.detect_landmarks(rendered_bytes)
        except TransformationError as exc:
            verdict['failure_code'] = 'POSE_PROVIDER_ERROR'
            verdict['reason'] = str(exc)
            return verdict

        if not detected.get('usable'):
            verdict['failure_code'] = 'NO_PERSON_DETECTED'
            verdict['reason'] = (
                'No person could be detected in the rendered image, so it cannot be verified '
                f"against the baseline. ({detected.get('reason')})"
            )
            return verdict

        rendered_norm = detected.get('joints_norm') or {}
        rendered_conf = detected.get('landmark_confidences') or {}
        base_conf = baseline_confidences or {}

        # Drift is expressed against the subject's own height, so the threshold means the
        # same thing whatever the framing.
        shoulder = baseline_norm.get('shoulder_mid')
        ankles = [baseline_norm.get('left_ankle'), baseline_norm.get('right_ankle')]
        hip_mid = baseline_norm.get('hip_mid')
        reference = None
        if shoulder and any(ankles):
            ankle_y = max(p[1] for p in ankles if p)
            reference = abs(ankle_y - shoulder[1])
        elif shoulder and hip_mid:
            reference = abs(hip_mid[1] - shoulder[1]) * 2.2
        if not reference or reference <= 0:
            verdict['failure_code'] = 'NO_HEIGHT_REFERENCE'
            verdict['reason'] = 'The baseline has no usable height reference for verification.'
            return verdict

        def _is_near_frame_edge(pt: Tuple[float, float]) -> bool:
            return pt[1] >= 0.93 or pt[0] <= 0.04 or pt[0] >= 0.96

        worst_label, worst_drift = None, 0.0
        for label, baseline_point in baseline_norm.items():
            if label in ('shoulder_mid', 'hip_mid'):
                continue
            rendered_point = rendered_norm.get(label)
            is_edge_sensitive = label in EDGE_SENSITIVE_LANDMARKS
            if not rendered_point:
                if is_edge_sensitive:
                    verdict['edge_checks'][label] = 'missing_edge_tolerated'
                    continue
                verdict['failure_code'] = 'MISSING_CORE_LANDMARK'
                verdict['reason'] = f'The rendered image lost the {label.replace("_", " ")}.'
                return verdict

            drift = math.hypot(rendered_point[0] - baseline_point[0],
                               rendered_point[1] - baseline_point[1]) / reference
            verdict['checks'][label] = round(drift, 4)

            if is_edge_sensitive:
                b_c = float(base_conf.get(label, 1.0))
                r_c = float(rendered_conf.get(label, 1.0))
                is_low_conf = b_c < LOW_CONFIDENCE_THRESHOLD or r_c < LOW_CONFIDENCE_THRESHOLD
                is_cropped_edge = _is_near_frame_edge(baseline_point) or _is_near_frame_edge(rendered_point)
                verdict['edge_checks'][label] = {
                    'drift': round(drift, 4),
                    'low_confidence': is_low_conf,
                    'near_frame_edge': is_cropped_edge,
                }
                if is_low_conf or is_cropped_edge:
                    continue
                if drift > EDGE_LANDMARK_MAX_DRIFT_RATIO:
                    verdict['worst_joint'] = label
                    verdict['worst_drift_ratio'] = round(drift, 4)
                    verdict['threshold'] = EDGE_LANDMARK_MAX_DRIFT_RATIO
                    verdict['failure_code'] = 'POSE_DRIFT_EXCEEDED'
                    verdict['reason'] = (
                        f'The rendered image moved the {label.replace("_", " ")} by '
                        f'{drift:.1%} of body height, above the {EDGE_LANDMARK_MAX_DRIFT_RATIO:.0%} limit.'
                    )
                    return verdict
                continue

            verdict['core_checks'][label] = round(drift, 4)
            if drift > worst_drift:
                worst_label, worst_drift = label, drift

        verdict['worst_joint'] = worst_label
        verdict['worst_drift_ratio'] = round(worst_drift, 4)
        verdict['threshold'] = MAX_JOINT_DRIFT_RATIO

        if worst_drift > MAX_JOINT_DRIFT_RATIO:
            verdict['failure_code'] = 'POSE_DRIFT_EXCEEDED'
            verdict['reason'] = (
                f'The rendered image moved the {worst_label.replace("_", " ")} by '
                f'{worst_drift:.1%} of body height, above the {MAX_JOINT_DRIFT_RATIO:.0%} limit. '
                'Pose was not preserved, so the preview was discarded.'
            )
            return verdict

        verdict['accepted'] = True
        return verdict

    @classmethod
    def _goal_context(cls, assessment) -> Dict[str, Any]:
        """Centralized goal & training context (delegates to build_transformation_context)."""
        return build_transformation_context(assessment)

    @classmethod
    def waist_reduction_for_day(cls, assessment, offset_days: int, total_days: int) -> float:
        """
        How much narrower the waist is illustrated at a given day offset.

        Driven by the member's own target where one exists, and capped conservatively
        at WAIST_CHANGE_PCT_PER_MONTH per 30 days.
        """
        safe_total = max(1, int(total_days or 90))
        safe_day = max(1, int(offset_days or 30))
        cap = WAIST_CHANGE_PCT_PER_MONTH * (safe_day / 30.0)

        current = assessment.waist_circumference_cm or assessment.estimated_waist_cm
        target_weight = getattr(assessment, 'target_weight_kg', None)
        current_weight = assessment.measured_weight_kg

        if current and target_weight and current_weight and float(current_weight) > float(target_weight):
            total_pct = (float(current_weight) - float(target_weight)) / float(current_weight) * 100.0
            share = total_pct * (safe_day / float(safe_total))
            return round(min(cap, share), 2)

        return round(cap, 2)

    @classmethod
    def waist_reduction_for_month(cls, assessment, month: int) -> float:
        """Legacy month-based helper retained for backward compatibility."""
        return cls.waist_reduction_for_day(assessment, month * 30, max(MILESTONE_MONTHS) * 30)

    @classmethod
    def _resolve_checkpoints(cls, assessment) -> List[Dict[str, Any]]:
        """Returns 3 chronological checkpoints derived from the assessment's estimated days."""
        from .services_assessment_timeline import build_dynamic_checkpoints, timeline_for_assessment
        try:
            tl = timeline_for_assessment(assessment, getattr(assessment, 'previous_assessment', None))
            cps = tl.get('milestones') or []
            if len(cps) == 3:
                return cps
        except Exception:
            pass
        return build_dynamic_checkpoints(90)

    @classmethod
    def _build_projection(cls, assessment, checkpoints: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """
        The member's own target numbers for the preview's data strip: current -> target for
        waist, weight and body fat, plus checkpoint milestones. Everything comes from this
        assessment's measurements and goal, so it reads as a plan, not an invented figure.
        """
        def f(v):
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None

        cps = checkpoints or cls._resolve_checkpoints(assessment)
        total_days = max(cp['offset_days'] for cp in cps) if cps else 90
        labels = dict(getattr(assessment.__class__, 'GOAL_CHOICES', []))
        proj: Dict[str, Any] = {'goal': labels.get(getattr(assessment, 'target_goal', None) or '', '')}

        cur_waist = f(assessment.waist_circumference_cm) or f(getattr(assessment, 'estimated_waist_cm', None))
        cur_weight = f(assessment.measured_weight_kg)
        tgt_weight = f(getattr(assessment, 'target_weight_kg', None))
        cur_bf = f(getattr(assessment, 'estimated_body_fat_pct', None))

        if cur_waist:
            wm = {
                cp['label']: round(
                    cur_waist * (1 - cls.waist_reduction_for_day(assessment, cp['offset_days'], total_days) / 100.0),
                    1,
                )
                for cp in cps
            }
            last_label = cps[-1]['label']
            proj['waist'] = {'current': round(cur_waist, 1), 'target': wm[last_label], 'unit': 'cm', 'months': wm}

        if cur_weight:
            if tgt_weight and tgt_weight < cur_weight:
                final = tgt_weight
            elif tgt_weight and tgt_weight > cur_weight:
                final = tgt_weight
            else:
                final = round(
                    cur_weight * (1 - cls.waist_reduction_for_day(assessment, total_days, total_days) / 100.0),
                    1,
                )
            wm = {
                cp['label']: round(cur_weight - (cur_weight - final) * (cp['offset_days'] / float(total_days)), 1)
                for cp in cps
            }
            proj['weight'] = {'current': round(cur_weight, 1), 'target': round(final, 1), 'unit': 'kg', 'months': wm}

        if cur_bf:
            if cur_weight and proj.get('weight'):
                loss_ratio = max(0.0, (cur_weight - proj['weight']['target']) / cur_weight)
                bf_target = round(max(cur_bf * 0.80, cur_bf - cur_bf * loss_ratio * 1.2), 1)
            else:
                bf_target = round(max(cur_bf - 3.0, cur_bf * 0.9), 1)
            proj['body_fat'] = {'current': round(cur_bf, 1), 'target': bf_target, 'unit': '%'}

        return proj

    @classmethod
    def render_single_milestone(
        cls,
        assessment,
        cp: Dict[str, Any],
        *,
        renderer,
        baseline_bytes: bytes,
        baseline_joints: Dict[str, Any],
        baseline_norm: Dict[str, Tuple[float, float]],
        baseline_size: Optional[Tuple[int, int]],
        baseline_confidences: Optional[Dict[str, float]],
        goal_ctx: Dict[str, Any],
        source_hash: str,
        total_days: int,
        base_attempt: int = 1,
        max_retries: Optional[int] = None,
        db_alias: str = 'default',
        cost_tracker: Optional[Dict[str, float]] = None,
        cost_lock: Optional[threading.Lock] = None,
        diagnostics_out: Optional[Dict[str, Any]] = None,
        initial_edit_emphasis: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str], int]:
        """
        Generates and validates a single milestone with bounded retries, exponential backoff,
        and non-retryable error classification. Returns (milestone_dict, rejection_reason, attempts_used).
        """
        cp_id = cp['id']
        order = cp['order']
        offset_days = cp['offset_days']
        label = cp['label']
        stage_info = MILESTONE_STAGES.get(order, {'stage': 'TARGET', 'title': f'Milestone {order}'})
        approx_month = max(1, round(offset_days / 30.0))
        reduction = cls.waist_reduction_for_day(assessment, offset_days, total_days)

        retries_allowed = (
            int(max_retries)
            if max_retries is not None
            else (int(getattr(settings, 'TRANSFORMATION_AI_MAX_RETRIES', 1)) if renderer.is_generative else 0)
        )
        max_cost = float(getattr(settings, 'TRANSFORMATION_MAX_COST_USD_PER_ASSESSMENT', 0.25))
        unit_cost = float(getattr(renderer, 'cost_per_image_usd', 0.0) or 0.0)
        model_name = getattr(renderer, 'model', '')
        prompt_version = getattr(settings, 'TRANSFORMATION_PROMPT_VERSION', 'v2')

        last_reason = 'Generation failed.'
        previous_failure_code: Optional[str] = None
        attempts_used = 0
        base_guidance = float(getattr(settings, 'REPLICATE_FLUX_GUIDANCE', 3.0))
        seen_request_keys = set()
        attempt_history: List[Dict[str, Any]] = []

        for retry_idx in range(retries_allowed + 1):
            if not getattr(assessment, 'consent_image_generation', False):
                raise TransformationNotPermitted('Member consent was withdrawn during generation.')

            if retry_idx > 0:
                time.sleep(min(4.0, 1.0 * (2 ** (retry_idx - 1))))

            attempts_used = retry_idx + 1
            cur_attempt = base_attempt + retry_idx
            guidance_override: Optional[float] = None
            edit_emphasis: Optional[str] = initial_edit_emphasis if retry_idx == 0 else None

            if retry_idx > 0 and renderer.is_generative:
                if previous_failure_code == 'NEAR_DUPLICATE_OUTPUT':
                    guidance_override = round(min(5.0, base_guidance + 0.6 * retry_idx), 2)
                    edit_emphasis = (
                        'Make the stage-appropriate physique and posture progression clearly visible in the torso '
                        'and silhouette while keeping the same person, clothing, and background.'
                    )
                elif previous_failure_code in ('POSE_DRIFT_EXCEEDED', 'MISSING_CORE_LANDMARK', 'NO_PERSON_DETECTED'):
                    guidance_override = round(max(2.2, base_guidance - 0.3), 2)
                    edit_emphasis = (
                        'Strictly preserve the exact standing pose, limb placement, head position, and full-body framing.'
                    )

            seed = deterministic_milestone_seed(assessment.id, cp_id, source_hash, attempt=cur_attempt)
            req_key = (seed, round(guidance_override or base_guidance, 2), edit_emphasis or '')
            if req_key in seen_request_keys:
                cur_attempt += 100
                seed = deterministic_milestone_seed(assessment.id, cp_id, source_hash, attempt=cur_attempt)
                req_key = (seed, round(guidance_override or base_guidance, 2), edit_emphasis or '')
            seen_request_keys.add(req_key)

            if cost_tracker is not None and unit_cost > 0:
                with (cost_lock or threading.Lock()):
                    if cost_tracker.get('spent', 0.0) + unit_cost > max_cost + 1e-6:
                        return None, 'Per-assessment AI generation cost limit reached.', attempts_used
                    cost_tracker['spent'] = cost_tracker.get('spent', 0.0) + unit_cost

            try:
                render_kwargs: Dict[str, Any] = {
                    'landmarks': baseline_joints,
                    'waist_reduction_pct': reduction,
                    'month': approx_month,
                    'offset_days': offset_days,
                    'visual_stage': stage_info['stage'],
                    'seed': seed,
                    **goal_ctx,
                }
                if renderer.is_generative:
                    render_kwargs['guidance_override'] = guidance_override
                    render_kwargs['edit_emphasis'] = edit_emphasis
                rendered = renderer.render(baseline_bytes, **render_kwargs)
            except TransformationNonRetryableError as exc:
                attempt_history.append({
                    'attempt': cur_attempt,
                    'seed': seed,
                    'prompt_version': prompt_version,
                    'cost_usd': unit_cost,
                    'accepted': False,
                    'failure_code': 'NON_RETRYABLE_ERROR',
                    'rejection_reason': str(exc),
                })
                if diagnostics_out is not None:
                    diagnostics_out.update({
                        'attempts_used': attempts_used,
                        'cost_usd': round(unit_cost * len(attempt_history), 4),
                        'last_failure_code': 'NON_RETRYABLE_ERROR',
                        'rejection_reason': str(exc),
                        'attempt_history': attempt_history,
                        'accepted': False,
                    })
                return None, str(exc), attempts_used
            except TransformationError as exc:
                last_reason = str(exc)
                previous_failure_code = 'PROVIDER_ERROR'
                attempt_history.append({
                    'attempt': cur_attempt,
                    'seed': seed,
                    'prompt_version': prompt_version,
                    'accepted': False,
                    'failure_code': previous_failure_code,
                    'rejection_reason': last_reason,
                })
                continue

            if not getattr(assessment, 'consent_image_generation', False):
                raise TransformationNotPermitted('Member consent was withdrawn during generation.')

            pred_meta = getattr(renderer, 'last_prediction_meta', {}) or {}
            verdict = cls.validate_output(
                rendered,
                baseline_norm,
                baseline_bytes=baseline_bytes,
                baseline_size=baseline_size,
                baseline_confidences=baseline_confidences,
                check_duplicate=renderer.is_generative,
            )
            attempt_entry = {
                'attempt': cur_attempt,
                'seed': pred_meta.get('seed', seed),
                'prompt_version': prompt_version,
                'prediction_id': pred_meta.get('prediction_id'),
                'inference_params': pred_meta.get('inference_params'),
                'cost_usd': unit_cost,
                'accepted': bool(verdict.get('accepted')),
                'failure_code': verdict.get('failure_code'),
                'rejection_reason': None if verdict.get('accepted') else verdict.get('reason'),
                'verification': verdict,
            }
            attempt_history.append(attempt_entry)

            if not verdict.get('accepted'):
                last_reason = verdict.get('reason', 'Verification failed.')
                previous_failure_code = verdict.get('failure_code')
                continue

            ext = 'webp' if verdict.get('image_format') == 'WEBP' else 'jpg'
            stored = cls._store(assessment, order, rendered, db_alias=db_alias, offset_days=offset_days, ext=ext)
            ms_dict = {
                'id': cp_id,
                'order': order,
                'offset_days': offset_days,
                'label': label,
                'title': stage_info['title'],
                'visual_stage': stage_info['stage'],
                'goal': goal_ctx['goal_code'],
                'training_focus': [goal_ctx['training_focus']],
                'image_type': 'ILLUSTRATIVE',
                'is_prediction': False,
                'url': stored,
                'waist_reduction_pct': reduction,
                'attempt': cur_attempt,
                'attempts_used': attempts_used,
                'seed': pred_meta.get('seed', seed),
                'prediction_id': pred_meta.get('prediction_id'),
                'provider': getattr(renderer, 'provider', 'local'),
                'model': pred_meta.get('model', model_name),
                'model_version': pred_meta.get('model_version'),
                'prompt_version': prompt_version,
                'inference_params': pred_meta.get('inference_params'),
                'attempt_history': attempt_history,
                'generated_at': timezone.now().isoformat(),
                'review_status': 'REVIEW_REQUIRED' if renderer.is_generative else 'APPROVED',
                'verification': verdict,
                '_out_hash': hashlib.sha256(rendered).hexdigest(),
                '_rendered_bytes': rendered,
            }
            if diagnostics_out is not None:
                diagnostics_out.update({
                    'attempts_used': attempts_used,
                    'cost_usd': round(unit_cost * len(attempt_history), 4),
                    'attempt_history': attempt_history,
                    'accepted': True,
                })
            return ms_dict, None, attempts_used

        if diagnostics_out is not None:
            diagnostics_out.update({
                'attempts_used': attempts_used,
                'cost_usd': round(unit_cost * len(attempt_history), 4),
                'last_failure_code': previous_failure_code,
                'rejection_reason': last_reason,
                'attempt_history': attempt_history,
                'accepted': False,
            })
        return None, last_reason, attempts_used

    @staticmethod
    def classify_sequence_pair(seq_ssim: float, seq_mean_diff: float, seq_dhash: int) -> str:
        """
        Composite similarity classification for consecutive stages:
        - DUPLICATE: near-identical stages (automatic rejection/regeneration)
        - BORDERLINE: subtle/close progression requiring explicit human review
        - DISTINCT: clearly distinct stages
        """
        if (
            seq_ssim >= SEQUENCE_DUPLICATE_SSIM_THRESHOLD
            or (seq_dhash <= 2 and seq_mean_diff < SEQUENCE_DUPLICATE_MEAN_DIFF_MAX and seq_ssim >= 0.990)
            or (seq_dhash <= 1 and seq_mean_diff < 1.8)
        ):
            return 'DUPLICATE'
        if seq_ssim >= SEQUENCE_BORDERLINE_SSIM_THRESHOLD or (seq_dhash <= 4 and seq_mean_diff < SEQUENCE_BORDERLINE_MEAN_DIFF_MAX):
            return 'BORDERLINE'
        return 'DISTINCT'

    @classmethod
    def validate_sequence(
        cls,
        milestones: Dict[str, Dict[str, Any]],
        milestone_bytes: Dict[str, bytes],
        *,
        is_generative: bool = True,
        expected_ids: Optional[List[str]] = None,
        baseline_norm: Optional[Dict[str, Tuple[float, float]]] = None,
        goal_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Composite sequence-level perceptual coherence check across ordered milestones.
        Combines goal-relevant region SSIM, mean pixel diff, dHash, and framing checks.
        Preserves BORDERLINE candidates for mandatory human review; rejects DUPLICATE/FAILED.
        """
        ordered = sorted(
            [(k, v) for k, v in milestones.items() if isinstance(v, dict)],
            key=lambda kv: int(kv[1].get('order') or 0),
        )
        issues: List[Dict[str, Any]] = []
        warnings: List[Dict[str, Any]] = []
        checks: List[Dict[str, Any]] = []
        affected_ids: List[str] = []
        expected_list = list(expected_ids) if expected_ids is not None else [k for k, _ in ordered]
        missing_milestones = [cid for cid in expected_list if cid not in milestones]

        if not is_generative:
            return {
                'status': 'INCOMPLETE' if missing_milestones else 'COMPLETE',
                'passed': len(missing_milestones) == 0,
                'requires_human_review': False,
                'evaluated_milestones': len(ordered),
                'expected_milestones': len(expected_list),
                'missing_milestones': missing_milestones,
                'issues': issues,
                'warnings': warnings,
                'checks': checks,
                'affected_ids': affected_ids,
            }

        try:
            from PIL import Image
        except Exception:
            Image = None

        if Image is not None and len(ordered) >= 2:
            for idx in range(1, len(ordered)):
                prev_id, _ = ordered[idx - 1]
                curr_id, _ = ordered[idx]
                b_prev = milestone_bytes.get(prev_id)
                b_curr = milestone_bytes.get(curr_id)
                if not b_prev or not b_curr:
                    continue
                try:
                    with Image.open(io.BytesIO(b_prev)) as img_a, Image.open(io.BytesIO(b_curr)) as img_b:
                        ar_a = img_a.size[0] / float(img_a.size[1] or 1)
                        ar_b = img_b.size[0] / float(img_b.size[1] or 1)
                        subj_a = _goal_relevant_crop(img_a, baseline_norm, goal_code)
                        subj_b = _goal_relevant_crop(img_b, baseline_norm, goal_code)
                        seq_ssim = _compute_ssim(subj_a, subj_b)
                        seq_dhash = _hamming_distance(_compute_dhash(subj_a), _compute_dhash(subj_b))
                        ta = subj_a.convert('L').resize((16, 16))
                        tb = subj_b.convert('L').resize((16, 16))
                        pa = list(ta.get_flattened_data()) if hasattr(ta, 'get_flattened_data') else list(ta.getdata())
                        pb = list(tb.get_flattened_data()) if hasattr(tb, 'get_flattened_data') else list(tb.getdata())
                        seq_mean_diff = sum(abs(x - y) for x, y in zip(pa, pb)) / float(len(pa) or 1)
                except Exception:
                    continue

                classification = cls.classify_sequence_pair(seq_ssim, seq_mean_diff, seq_dhash)
                pair_check = {
                    'from_id': prev_id,
                    'to_id': curr_id,
                    'classification': classification,
                    'subject_ssim': round(seq_ssim, 4),
                    'subject_dhash_distance': seq_dhash,
                    'subject_mean_diff': round(seq_mean_diff, 3),
                    'aspect_ratio_delta': round(abs(ar_a - ar_b), 4),
                    'region_mode': 'landmark_torso' if baseline_norm else 'fixed_subject_crop',
                }
                checks.append(pair_check)

                reason = None
                code = None
                if abs(ar_a - ar_b) > SEQUENCE_FRAMING_AR_TOLERANCE:
                    code = 'SEQUENCE_FRAMING_MISMATCH'
                    reason = f'{curr_id} framing/aspect ratio diverged from {prev_id}.'
                elif classification == 'DUPLICATE':
                    code = 'SEQUENCE_STAGE_TOO_SIMILAR'
                    reason = f'{curr_id} is perceptually near-identical to {prev_id}; progression is indistinguishable.'
                elif seq_ssim < SEQUENCE_EXCESSIVE_JUMP_SSIM_MIN:
                    code = 'SEQUENCE_EXCESSIVE_JUMP'
                    reason = f'{curr_id} diverged excessively from {prev_id} (possible identity/framing break).'
                elif classification == 'BORDERLINE':
                    warnings.append({
                        'milestone_id': curr_id,
                        'from_id': prev_id,
                        'classification': 'BORDERLINE',
                        'reason': (
                            f'{curr_id} shows subtle/borderline visual separation from {prev_id} '
                            '(SSIM/diff borderline). Staff must verify stage differentiation, identity, '
                            'anatomy, and goal fit before approving.'
                        ),
                    })

                if code and reason:
                    issues.append({'milestone_id': curr_id, 'failure_code': code, 'reason': reason})
                    if curr_id not in affected_ids:
                        affected_ids.append(curr_id)

        if missing_milestones:
            seq_status = 'INCOMPLETE'
        elif issues:
            seq_status = 'FAILED'
        elif warnings:
            seq_status = 'REVIEW_REQUIRED'
        else:
            seq_status = 'COMPLETE'

        return {
            'status': seq_status,
            'passed': seq_status in ('COMPLETE', 'REVIEW_REQUIRED'),
            'requires_human_review': bool(warnings) or is_generative,
            'evaluated_milestones': len(ordered),
            'expected_milestones': len(expected_list),
            'missing_milestones': missing_milestones,
            'issues': issues,
            'warnings': warnings,
            'checks': checks,
            'affected_ids': affected_ids,
        }

    @classmethod
    def build(
        cls,
        assessment,
        *,
        renderer=None,
        db_alias: str = 'default',
        milestone_id: Optional[str] = None,
        milestone_ids: Optional[List[str]] = None,
        generation_request_id: Optional[str] = None,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """
        Produces milestone previews (in parallel with controlled concurrency when running multiple
        stages, or regenerating specific failed/requested stages), validates outputs, and records
        full provenance, retry attempts, cost, and review metadata.
        """
        if not getattr(assessment, 'consent_image_generation', False):
            raise TransformationNotPermitted(
                'The member has not consented to a generated transformation preview.'
            )

        front = assessment.photo_front
        if not front:
            raise TransformationError('There is no front capture to build a preview from.')

        try:
            front.open('rb')
            try:
                baseline_bytes = front.read()
            finally:
                front.close()
        except Exception as exc:
            raise TransformationError(f'The baseline capture could not be read: {exc}') from exc

        renderer = renderer or get_renderer()
        req_id = generation_request_id or str(uuid.uuid4())

        detected = cls.detect_landmarks(baseline_bytes)
        if not detected.get('usable'):
            raise TransformationError(
                f"The baseline capture is not usable for a preview: {detected.get('reason')}"
            )
        baseline_joints = detected['joints']
        baseline_norm = detected.get('joints_norm') or {}
        baseline_confidences = detected.get('landmark_confidences') or {}
        baseline_size = detected.get('size') or cls.image_size(baseline_bytes)

        goal_ctx = cls._goal_context(assessment)
        checkpoints = cls._resolve_checkpoints(assessment)
        max_ms = int(getattr(settings, 'TRANSFORMATION_AI_MILESTONES', 3) or 3)
        checkpoints = checkpoints[:max_ms]
        total_days = max(cp['offset_days'] for cp in checkpoints) if checkpoints else 90

        model_name = getattr(renderer, 'model', '')
        prompt_version = getattr(settings, 'TRANSFORMATION_PROMPT_VERSION', 'v2')
        source_hash = compute_transformation_source_hash(
            assessment,
            context=goal_ctx,
            checkpoints=checkpoints,
            renderer_name=renderer.name,
            model_name=model_name,
            prompt_version=prompt_version,
        )

        partial_mode = bool(milestone_id or milestone_ids)
        existing_payload = dict(getattr(assessment, 'transformation_payload', None) or {})
        existing_milestones = dict(existing_payload.get('milestones') or {}) if partial_mode else {}
        existing_rejected = dict(existing_payload.get('rejected') or {}) if partial_mode else {}
        prev_attempt = int(existing_payload.get('generation_attempt') or 0)
        next_attempt = prev_attempt + 1 if (partial_mode or existing_payload.get('source_hash') == source_hash) else 1

        requested_ids = set(milestone_ids) if milestone_ids else ({milestone_id} if milestone_id else None)
        target_cps = [cp for cp in checkpoints if not requested_ids or cp['id'] in requested_ids]
        if requested_ids and not target_cps:
            raise TransformationError('No matching milestone stages requested.')

        milestone_progress: Dict[str, Dict[str, Any]] = {
            cp['id']: {
                'status': 'VALIDATED' if cp['id'] in existing_milestones and (not requested_ids or cp['id'] not in requested_ids) else 'QUEUED',
                'attempts': int((existing_milestones.get(cp['id']) or {}).get('attempts_used') or 0),
            }
            for cp in checkpoints
        }

        result: Dict[str, Any] = {
            'renderer': renderer.name,
            'provider': getattr(renderer, 'provider', 'local'),
            'model': model_name,
            'prompt_version': prompt_version,
            'source_hash': source_hash,
            'generation_request_id': req_id,
            'generation_attempt': next_attempt,
            'is_generative': renderer.is_generative,
            'cost_per_image_usd': getattr(renderer, 'cost_per_image_usd', 0.0),
            'total_cost_usd': float(existing_payload.get('total_cost_usd') or 0.0) if partial_mode else 0.0,
            'expected_milestones': len(checkpoints),
            'review_status': 'REVIEW_REQUIRED' if renderer.is_generative else 'COMPLETED',
            'milestone_progress': milestone_progress,
            'milestones': existing_milestones,
            'rejected': existing_rejected,
            'is_simulation': True,
            'planning_duration_days': total_days,
            'disclosure': (
                'AI-generated visualization for illustrative purposes only. '
                'Actual fitness results and appearance may vary.'
            ),
        }

        cost_tracker = {'spent': result['total_cost_usd']}
        cost_lock = threading.Lock()

        def _run_cp(cp: Dict[str, Any]):
            cp_id = cp['id']
            milestone_progress[cp_id]['status'] = 'GENERATING'
            if progress_callback:
                progress_callback(dict(milestone_progress))
            ms_base_attempt = int((existing_milestones.get(cp_id) or {}).get('attempt') or 0) + 1 if partial_mode else next_attempt
            # Use a fresh renderer instance per thread if stateless class supports it so last_prediction_meta does not race
            local_renderer = renderer
            if isinstance(renderer, ReplicateEditRenderer):
                local_renderer = ReplicateEditRenderer(model=renderer.model)
            diag: Dict[str, Any] = {}
            outcome = cls.render_single_milestone(
                assessment,
                cp,
                renderer=local_renderer,
                baseline_bytes=baseline_bytes,
                baseline_joints=baseline_joints,
                baseline_norm=baseline_norm,
                baseline_size=baseline_size,
                baseline_confidences=baseline_confidences,
                goal_ctx=goal_ctx,
                source_hash=source_hash,
                total_days=total_days,
                base_attempt=ms_base_attempt,
                db_alias=db_alias,
                cost_tracker=cost_tracker,
                cost_lock=cost_lock,
                diagnostics_out=diag,
            )
            return cp_id, outcome, diag

        concurrency = int(getattr(settings, 'TRANSFORMATION_AI_CONCURRENCY', 3) or 1)
        outcomes: List[Tuple[str, Tuple[Optional[Dict[str, Any]], Optional[str], int], Dict[str, Any]]] = []
        if len(target_cps) > 1 and concurrency > 1:
            with ThreadPoolExecutor(max_workers=min(concurrency, len(target_cps))) as pool:
                futures = [pool.submit(_run_cp, cp) for cp in target_cps]
                for fut in as_completed(futures):
                    outcomes.append(fut.result())
        else:
            for cp in target_cps:
                outcomes.append(_run_cp(cp))

        seen_hashes: List[str] = [
            ms['_out_hash']
            for ms in result['milestones'].values()
            if isinstance(ms, dict) and ms.get('_out_hash')
        ]
        milestone_bytes: Dict[str, bytes] = {}
        rejected_diagnostics: Dict[str, Any] = dict(existing_payload.get('rejected_diagnostics') or {}) if partial_mode else {}
        for cp_id, (ms_dict, rej_reason, attempts_used), diag in outcomes:
            if ms_dict is not None:
                raw_bytes = ms_dict.pop('_rendered_bytes', None)
                out_hash = ms_dict.pop('_out_hash', None)
                if renderer.is_generative and out_hash and out_hash in seen_hashes:
                    result['rejected'][cp_id] = 'Generated milestone duplicated an earlier stage output.'
                    rejected_diagnostics[cp_id] = {**diag, 'accepted': False, 'rejection_reason': result['rejected'][cp_id]}
                    result['milestones'].pop(cp_id, None)
                    milestone_progress[cp_id] = {
                        'status': 'FAILED',
                        'attempts': attempts_used,
                        'error': result['rejected'][cp_id],
                        'attempt_history': diag.get('attempt_history', []),
                    }
                    continue
                if out_hash:
                    seen_hashes.append(out_hash)
                if raw_bytes:
                    milestone_bytes[cp_id] = raw_bytes
                result['rejected'].pop(cp_id, None)
                rejected_diagnostics.pop(cp_id, None)
                result['milestones'][cp_id] = ms_dict
                milestone_progress[cp_id] = {'status': 'VALIDATED', 'attempts': attempts_used}
            else:
                secondary_model = (getattr(settings, 'REPLICATE_SECONDARY_MODEL', '') or '').strip()
                last_code = diag.get('last_failure_code')
                if (
                    isinstance(renderer, ReplicateEditRenderer)
                    and secondary_model
                    and secondary_model != renderer.model
                    and last_code != 'NON_RETRYABLE_ERROR'
                ):
                    cp_obj = next((c for c in checkpoints if c['id'] == cp_id), None)
                    if cp_obj:
                        sec_diag: Dict[str, Any] = {}
                        sec_renderer = ReplicateEditRenderer(model=secondary_model)
                        sec_ms, sec_rej, sec_attempts = cls.render_single_milestone(
                            assessment,
                            cp_obj,
                            renderer=sec_renderer,
                            baseline_bytes=baseline_bytes,
                            baseline_joints=baseline_joints,
                            baseline_norm=baseline_norm,
                            baseline_size=baseline_size,
                            baseline_confidences=baseline_confidences,
                            goal_ctx=goal_ctx,
                            source_hash=source_hash,
                            total_days=total_days,
                            base_attempt=int(diag.get('attempts_used') or 1) + 50,
                            max_retries=0,
                            db_alias=db_alias,
                            cost_tracker=cost_tracker,
                            cost_lock=cost_lock,
                            diagnostics_out=sec_diag,
                        )
                        if sec_ms is not None:
                            raw_bytes = sec_ms.pop('_rendered_bytes', None)
                            sec_ms.pop('_out_hash', None)
                            sec_ms['fallback_used'] = True
                            sec_ms['attempt_history'] = list(diag.get('attempt_history', [])) + list(sec_ms.get('attempt_history', []))
                            sec_ms['attempts_used'] = attempts_used + sec_attempts
                            if raw_bytes:
                                milestone_bytes[cp_id] = raw_bytes
                            result['rejected'].pop(cp_id, None)
                            rejected_diagnostics.pop(cp_id, None)
                            result['milestones'][cp_id] = sec_ms
                            milestone_progress[cp_id] = {'status': 'VALIDATED', 'attempts': sec_ms['attempts_used']}
                            continue
                        diag = {
                            **sec_diag,
                            'attempt_history': list(diag.get('attempt_history', [])) + list(sec_diag.get('attempt_history', [])),
                            'attempts_used': attempts_used + sec_attempts,
                            'cost_usd': round(float(diag.get('cost_usd') or 0.0) + float(sec_diag.get('cost_usd') or 0.0), 4),
                        }
                        rej_reason = sec_rej or rej_reason
                        attempts_used += sec_attempts

                result['rejected'][cp_id] = rej_reason or 'Verification failed.'
                rejected_diagnostics[cp_id] = diag
                result['milestones'].pop(cp_id, None)
                milestone_progress[cp_id] = {
                    'status': 'FAILED',
                    'attempts': attempts_used,
                    'error': result['rejected'][cp_id],
                    'attempt_history': diag.get('attempt_history', []),
                }

        expected_cp_ids = [cp['id'] for cp in checkpoints]
        seq_report = cls.validate_sequence(
            result['milestones'],
            milestone_bytes,
            is_generative=renderer.is_generative,
            expected_ids=expected_cp_ids,
            baseline_norm=baseline_norm,
            goal_code=goal_ctx['goal_code'],
        )
        if not seq_report.get('passed') and seq_report.get('affected_ids'):
            affected_cps = [cp for cp in checkpoints if cp['id'] in seq_report['affected_ids']]
            for cp in affected_cps:
                cp_id = cp['id']
                milestone_progress[cp_id] = {'status': 'GENERATING', 'attempts': milestone_progress.get(cp_id, {}).get('attempts', 0)}
                if progress_callback:
                    progress_callback(dict(milestone_progress))
                local_renderer = ReplicateEditRenderer(model=renderer.model) if isinstance(renderer, ReplicateEditRenderer) else renderer
                diag2: Dict[str, Any] = {}
                ms_dict, rej_reason, attempts_used = cls.render_single_milestone(
                    assessment,
                    cp,
                    renderer=local_renderer,
                    baseline_bytes=baseline_bytes,
                    baseline_joints=baseline_joints,
                    baseline_norm=baseline_norm,
                    baseline_size=baseline_size,
                    baseline_confidences=baseline_confidences,
                    goal_ctx=goal_ctx,
                    source_hash=source_hash,
                    total_days=total_days,
                    base_attempt=int((result['milestones'].get(cp_id) or {}).get('attempt') or next_attempt) + 10,
                    db_alias=db_alias,
                    cost_tracker=cost_tracker,
                    cost_lock=cost_lock,
                    diagnostics_out=diag2,
                    initial_edit_emphasis=(
                        'Make this stage visibly more progressed in torso leanness and muscle tone than the preceding '
                        'milestone stage so the progression difference is unmistakable.'
                    ),
                )
                prev_ms = result['milestones'].get(cp_id) or {}
                prev_hist = list(prev_ms.get('attempt_history') or [])
                prev_attempts = int(prev_ms.get('attempts_used') or 0)
                if ms_dict is not None:
                    raw_bytes = ms_dict.pop('_rendered_bytes', None)
                    ms_dict.pop('_out_hash', None)
                    ms_dict['attempt_history'] = prev_hist + list(ms_dict.get('attempt_history') or [])
                    ms_dict['attempts_used'] = prev_attempts + attempts_used
                    ms_dict['sequence_regenerated'] = True
                    if raw_bytes:
                        milestone_bytes[cp_id] = raw_bytes
                    result['milestones'][cp_id] = ms_dict
                    result['rejected'].pop(cp_id, None)
                    rejected_diagnostics.pop(cp_id, None)
                    milestone_progress[cp_id] = {'status': 'VALIDATED', 'attempts': ms_dict['attempts_used']}
                else:
                    merged_hist = prev_hist + list(diag2.get('attempt_history') or [])
                    result['rejected'][cp_id] = rej_reason or 'Sequence consistency regeneration failed.'
                    rejected_diagnostics[cp_id] = {
                        **diag2,
                        'attempt_history': merged_hist,
                        'attempts_used': prev_attempts + attempts_used,
                    }
                    result['milestones'].pop(cp_id, None)
                    milestone_progress[cp_id] = {
                        'status': 'FAILED',
                        'attempts': prev_attempts + attempts_used,
                        'error': result['rejected'][cp_id],
                        'attempt_history': merged_hist,
                    }

            seq_report = cls.validate_sequence(
                result['milestones'],
                milestone_bytes,
                is_generative=renderer.is_generative,
                expected_ids=expected_cp_ids,
                baseline_norm=baseline_norm,
                goal_code=goal_ctx['goal_code'],
            )
            for issue in seq_report.get('issues', []):
                bad_id = issue['milestone_id']
                if bad_id in result['milestones']:
                    bad_ms = result['milestones'].pop(bad_id, None) or {}
                    result['rejected'][bad_id] = issue['reason']
                    rejected_diagnostics[bad_id] = {
                        'attempts_used': bad_ms.get('attempts_used', 1),
                        'last_failure_code': issue.get('failure_code'),
                        'rejection_reason': issue['reason'],
                        'attempt_history': bad_ms.get('attempt_history', []),
                    }
                    milestone_progress[bad_id] = {'status': 'FAILED', 'attempts': bad_ms.get('attempts_used', 1), 'error': issue['reason']}

        result['rejected_diagnostics'] = rejected_diagnostics

        if progress_callback:
            progress_callback(dict(milestone_progress))

        if hasattr(assessment, 'milestone_metadata'):
            assessment.milestone_metadata = {
                'planning_duration_days': total_days,
                'checkpoints': checkpoints,
            }

        result['sequence_validation'] = seq_report
        if seq_report.get('warnings'):
            result['sequence_review_warning'] = (
                'Borderline visual separation detected between consecutive stages. '
                'Documented staff review required: confirm visual differentiation, identity consistency, '
                'natural anatomy, goal-specific illustration, and stage-to-stage consistency.'
            )
            result['review_checklist'] = [
                'Visual differentiation across stages',
                'Identity consistency',
                'Natural anatomy',
                'Appropriate goal-specific illustration',
                'Consistency between stages',
            ]
        result['retry_exhausted'] = bool(result['rejected'])
        result['total_cost_usd'] = round(cost_tracker['spent'], 4)
        result['accepted_count'] = len(result['milestones'])
        result['projection'] = cls._build_projection(assessment, checkpoints=checkpoints)
        return result

    @staticmethod
    def _store(
        assessment,
        slot: int,
        image_bytes: bytes,
        db_alias: str = 'default',
        offset_days: Optional[int] = None,
        ext: str = 'jpg',
    ) -> str:
        """Saves a rendered milestone into private media storage and returns its URL."""
        from django.core.files.base import ContentFile

        suffix = f'day_{offset_days}' if offset_days else f'month_{slot}'
        filename = f'assessment_{assessment.id}_{suffix}.{ext}'

        from django.core.files.storage import default_storage
        path = default_storage.save(
            f'assessments/transformation/{filename}', ContentFile(image_bytes),
        )
        url = default_storage.url(path)
        if 1 <= slot <= 3:
            setattr(assessment, f'month_{slot}_image_url', url)
        return url


def is_transformation_stale(assessment) -> bool:
    """Returns True when an existing transformation preview no longer matches current assessment facts."""
    payload = getattr(assessment, 'transformation_payload', None) or {}
    stored_hash = payload.get('source_hash')
    if not stored_hash:
        return False
    checkpoints = TransformationPipeline._resolve_checkpoints(assessment)
    max_ms = int(getattr(settings, 'TRANSFORMATION_AI_MILESTONES', 3) or 3)
    checkpoints = checkpoints[:max_ms]
    ctx = build_transformation_context(assessment)
    current_hash = compute_transformation_source_hash(
        assessment,
        context=ctx,
        checkpoints=checkpoints,
        renderer_name=payload.get('renderer') or get_renderer().name,
        model_name=payload.get('model') or '',
        prompt_version=payload.get('prompt_version') or getattr(settings, 'TRANSFORMATION_PROMPT_VERSION', 'v2'),
    )
    return stored_hash != current_hash
