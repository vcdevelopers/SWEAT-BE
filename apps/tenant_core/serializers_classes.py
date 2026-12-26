from django.utils import timezone
from django.core.exceptions import ObjectDoesNotExist
import logging

from rest_framework import serializers
from .models_classes import (
    ClassCategory, ClassTemplate, ClassPrice, ClassBranchAvailability,
    ClassScheduleRule, ClassOccurrence, ClassOccurrenceTrainer,
    PackageClassAccessRule, ClassSpecialtyRequirement,
    ClassScheduleImportBatch, ClassScheduleImportRow,
    ClassContentItem, ClassContentMapping, ClassContentAssignment,
    ClassDemandEvent, ClassDemandPlanningRun, ClassScheduleRecommendation,
)


from .serializers_catalog import _generate_unique_code

logger = logging.getLogger(__name__)


class ClassCategorySerializer(serializers.ModelSerializer):
    code = serializers.CharField(required=False, allow_blank=True, max_length=100)

    class Meta:
        model = ClassCategory
        fields = ['id', 'organization', 'code', 'name', 'description', 'display_order', 'status', 'created_at', 'updated_at']
        read_only_fields = ['id', 'organization', 'created_at', 'updated_at']
        extra_kwargs = {
            'code': {'required': False, 'allow_blank': True},
        }
        validators = []

    def create(self, validated_data):
        if not validated_data.get('code'):
            req = self.context.get('request')
            alias = getattr(getattr(req, 'user', None), '_db_alias', None) or self.context.get('db_alias')
            org = validated_data.get('organization') or getattr(req, 'organization', None) or self.context.get('organization')
            validated_data['code'] = _generate_unique_code(ClassCategory, org, validated_data.get('name', 'CATEGORY'), db_alias=alias)
        return super().create(validated_data)

    def update(self, instance, validated_data):
        if 'code' in validated_data and not validated_data['code']:
            validated_data.pop('code')
        return super().update(instance, validated_data)


class ClassSpecialtyRequirementSerializer(serializers.ModelSerializer):
    specialty_name = serializers.CharField(source='trainer_specialty.name', read_only=True)
    specialty_code = serializers.CharField(source='trainer_specialty.code', read_only=True)

    class Meta:
        model = ClassSpecialtyRequirement
        fields = [
            'id', 'class_template', 'trainer_specialty', 'specialty_name',
            'specialty_code', 'minimum_proficiency_level', 'is_mandatory', 'status', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']


class ClassPriceSerializer(serializers.ModelSerializer):
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    version_number = serializers.IntegerField(required=False)
    effective_from = serializers.DateField(required=False)

    class Meta:
        model = ClassPrice
        fields = [
            'id', 'class_template', 'branch', 'branch_name', 'version_number',
            'currency', 'price', 'tax_percent', 'effective_from', 'effective_until',
            'status', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class ClassBranchAvailabilitySerializer(serializers.ModelSerializer):
    branch_name = serializers.CharField(source='branch.name', read_only=True)

    class Meta:
        model = ClassBranchAvailability
        fields = [
            'id', 'class_template', 'branch', 'branch_name', 'status',
            'capacity_override', 'trial_capacity_override', 'waitlist_capacity_override',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        class_template = attrs.get('class_template') or getattr(self.instance, 'class_template', None)
        branch = attrs.get('branch') or getattr(self.instance, 'branch', None)
        status_val = attrs.get('status') or getattr(self.instance, 'status', 'ENABLED')

        if class_template and branch and status_val == 'ENABLED' and class_template.program:
            from .models_catalog import ProgramBranchAvailability
            request = self.context.get('request')
            alias = getattr(request, '_tenant_db_alias', None) or 'default'
            if hasattr(branch, '_state') and branch._state.db:
                alias = branch._state.db

            is_available = ProgramBranchAvailability.objects.using(alias).filter(
                program=class_template.program,
                branch=branch,
                is_active=True
            ).exists()
            if not is_available:
                raise serializers.ValidationError({
                    'branch': f"Cannot make class '{class_template.name}' available at '{branch.name}' because its program '{class_template.program.name}' is not active at this branch."
                })
        return attrs


class ClassTemplateSerializer(serializers.ModelSerializer):
    code = serializers.CharField(required=False, allow_blank=True, max_length=100)
    name = serializers.CharField(required=False, allow_blank=True, max_length=200)
    category_name = serializers.CharField(source='category.name', read_only=True)
    category_code = serializers.CharField(source='category.code', read_only=True)
    program_name = serializers.CharField(source='program.name', read_only=True)
    specialty_requirements = ClassSpecialtyRequirementSerializer(many=True, read_only=True)
    branch_availabilities = ClassBranchAvailabilitySerializer(many=True, read_only=True)

    class Meta:
        model = ClassTemplate
        fields = [
            'id', 'organization', 'category', 'category_name', 'category_code', 'program', 'program_name',
            'code', 'name', 'description', 'default_duration_minutes', 'default_capacity',
            'default_trial_capacity', 'default_waitlist_capacity', 'default_delivery_mode',
            'allow_booking', 'allow_trial', 'allow_waitlist', 'allow_reschedule',
            'min_age', 'max_age', 'image_url', 'status', 'specialty_requirements', 'branch_availabilities', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'organization', 'created_at', 'updated_at']
        extra_kwargs = {
            'code': {'required': False, 'allow_blank': True},
            'name': {'required': False, 'allow_blank': True},
            'min_age': {'required': False, 'allow_null': True},
            'max_age': {'required': False, 'allow_null': True},
            'image_url': {'required': False, 'allow_null': True, 'allow_blank': True},
        }
        validators = []

    def validate(self, attrs):
        # Default the name only on create (or an explicitly blank name) - a partial edit that
        # doesn't send the name must keep the current one, not rename it to the category.
        if not attrs.get('name') and (self.instance is None or 'name' in attrs):
            category = attrs.get('category')
            if category:
                attrs['name'] = category.name
            elif self.instance and self.instance.category:
                attrs['name'] = self.instance.category.name
            elif self.instance and self.instance.name:
                attrs['name'] = self.instance.name
            else:
                raise serializers.ValidationError({'category': 'Please select a Class Name.'})
        # Block duplicates: an ACTIVE class with the same name in the same category.
        inst = self.instance
        new_status = attrs.get('status', getattr(inst, 'status', 'ACTIVE') if inst else 'ACTIVE')
        name_changed = inst is None or ('name' in attrs and attrs['name'] != inst.name) or \
            ('category' in attrs and attrs.get('category') != getattr(inst, 'category', None))
        reactivating = inst is not None and inst.status != 'ACTIVE' and new_status == 'ACTIVE'
        if new_status == 'ACTIVE' and (name_changed or reactivating):
            from .services_classes import find_duplicate_class_template
            from .context import get_tenant_db_alias
            req = self.context.get('request')
            alias = (get_tenant_db_alias() or getattr(getattr(req, 'user', None), '_db_alias', None)
                     or getattr(req, '_tenant_db_alias', None) or self.context.get('db_alias') or 'default')
            cat = attrs.get('category', getattr(inst, 'category', None) if inst else None)
            dup = find_duplicate_class_template(alias, attrs.get('name') or getattr(inst, 'name', ''),
                                                getattr(cat, 'id', None), exclude_id=getattr(inst, 'id', None))
            if dup is not None:
                raise serializers.ValidationError({'name': f'A class named "{dup.name}" already exists '
                                                           f'(code {dup.code}). Use or edit that one instead.'})
        return attrs

    def _save_branch_capacities(self, instance):
        branch_capacities = self.initial_data.get('branch_capacities') or self.initial_data.get('branch_availabilities')
        if not branch_capacities or not isinstance(branch_capacities, list):
            return
        req = self.context.get('request')
        alias = getattr(getattr(req, 'user', None), '_db_alias', None) or self.context.get('db_alias') or 'default'
        for b_item in branch_capacities:
            branch_id = b_item.get('branch_id') or b_item.get('branch')
            if not branch_id:
                continue
            is_enabled = b_item.get('is_enabled', True)
            status_val = 'ENABLED' if is_enabled and b_item.get('status') != 'DISABLED' else 'DISABLED'
            cap = b_item.get('capacity_override')
            trial_cap = b_item.get('trial_capacity_override')
            wait_cap = b_item.get('waitlist_capacity_override')

            ClassBranchAvailability.objects.using(alias).update_or_create(
                class_template=instance,
                branch_id=branch_id,
                defaults={
                    'status': status_val,
                    'capacity_override': int(cap) if cap is not None and str(cap).strip() != '' else None,
                    'trial_capacity_override': int(trial_cap) if trial_cap is not None and str(trial_cap).strip() != '' else None,
                    'waitlist_capacity_override': int(wait_cap) if wait_cap is not None and str(wait_cap).strip() != '' else None,
                }
            )

    def create(self, validated_data):
        if not validated_data.get('name'):
            cat = validated_data.get('category')
            if cat:
                validated_data['name'] = cat.name
        if not validated_data.get('code'):
            req = self.context.get('request')
            alias = getattr(getattr(req, 'user', None), '_db_alias', None) or self.context.get('db_alias')
            org = validated_data.get('organization') or getattr(req, 'organization', None) or self.context.get('organization')
            validated_data['code'] = _generate_unique_code(ClassTemplate, org, validated_data.get('name', 'CLASS'), db_alias=alias)
        instance = super().create(validated_data)
        self._save_branch_capacities(instance)
        return instance

    def update(self, instance, validated_data):
        if 'code' in validated_data and not validated_data['code']:
            validated_data.pop('code')
        if not validated_data.get('name') and validated_data.get('category'):
            validated_data['name'] = validated_data['category'].name
        instance = super().update(instance, validated_data)
        self._save_branch_capacities(instance)
        return instance


class ClassScheduleRuleSerializer(serializers.ModelSerializer):
    class_name = serializers.CharField(source='class_template.name', read_only=True)
    category = serializers.UUIDField(source='class_template.category_id', read_only=True)
    category_name = serializers.CharField(source='class_template.category.name', read_only=True)
    category_code = serializers.CharField(source='class_template.category.code', read_only=True)
    program = serializers.UUIDField(source='class_template.program_id', read_only=True)
    program_name = serializers.CharField(source='class_template.program.name', read_only=True)
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    recurrence_type = serializers.CharField(required=False, default='WEEKLY')
    delivery_mode = serializers.CharField(required=False, default='OFFLINE')
    status = serializers.CharField(required=False, default='ACTIVE')

    class Meta:
        model = ClassScheduleRule
        fields = [
            'id', 'class_template', 'class_name', 'category', 'category_name', 'category_code',
            'program', 'program_name', 'branch', 'branch_name',
            'recurrence_type', 'days_of_week', 'start_time', 'end_time',
            'valid_from', 'valid_until', 'delivery_mode', 'title_override', 'capacity_override',
            'trial_capacity_override', 'waitlist_capacity_override', 'status',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        if getattr(instance, 'title_override', None) and instance.title_override.strip():
            ret['class_name'] = instance.title_override.strip()
        raw_days = ret.get('days_of_week')
        if not raw_days:
            ret['days_of_week'] = []
        elif isinstance(raw_days, list):
            ret['days_of_week'] = [int(d) for d in raw_days if str(d).isdigit()]
        elif isinstance(raw_days, dict):
            if 'days' in raw_days and isinstance(raw_days['days'], list):
                ret['days_of_week'] = [int(d) for d in raw_days['days'] if str(d).isdigit()]
            else:
                ret['days_of_week'] = [int(k) for k in raw_days.keys() if str(k).isdigit()]
        elif isinstance(raw_days, str):
            import json
            try:
                parsed = json.loads(raw_days)
                if isinstance(parsed, list):
                    ret['days_of_week'] = [int(d) for d in parsed if str(d).isdigit()]
                else:
                    ret['days_of_week'] = []
            except Exception:
                ret['days_of_week'] = [int(s.strip()) for s in raw_days.split(',') if s.strip().isdigit()]
        else:
            ret['days_of_week'] = []
        return ret

    def validate(self, attrs):
        start_time = attrs.get('start_time') or (self.instance.start_time if self.instance else None)
        end_time = attrs.get('end_time') or (self.instance.end_time if self.instance else None)
        branch = attrs.get('branch') or (self.instance.branch if self.instance else None)
        days_of_week = attrs.get('days_of_week') if 'days_of_week' in attrs else (self.instance.days_of_week if self.instance else [])
        valid_from = attrs.get('valid_from') or (self.instance.valid_from if self.instance else None)
        valid_until = attrs.get('valid_until') if 'valid_until' in attrs else (self.instance.valid_until if self.instance else None)

        target_status = attrs.get('status') or (self.instance.status if self.instance else 'ACTIVE')

        if not attrs.get('recurrence_type'):
            attrs['recurrence_type'] = 'WEEKLY'
        if not attrs.get('delivery_mode'):
            attrs['delivery_mode'] = 'OFFLINE'
        if not attrs.get('status'):
            attrs['status'] = 'ACTIVE'

        if start_time and end_time and end_time <= start_time:
            raise serializers.ValidationError({"end_time": "End time must be strictly greater than start time."})

        if valid_from and valid_until and valid_until < valid_from:
            raise serializers.ValidationError({"valid_until": "Valid until date must be on or after valid from date."})

        # Operational validations only apply when the rule is ACTIVE.
        # Deactivating an inactive or past rule must never be blocked.
        if target_status == 'ACTIVE':
            if valid_until and valid_until < timezone.now().date():
                raise serializers.ValidationError({"valid_until": "Recurring schedule period cannot be entirely in the past."})

            if branch:
                if getattr(branch, 'status', None) and branch.status != 'ACTIVE':
                    raise serializers.ValidationError({"branch": f"Branch '{branch.name}' is not ACTIVE."})

                class_template = attrs.get('class_template') or getattr(self.instance, 'class_template', None)
                if class_template and not self.instance and getattr(class_template, 'status', 'ACTIVE') != 'ACTIVE':
                    raise serializers.ValidationError({
                        "class_template": f"Cannot create schedule rule for class '{class_template.name}' because it is not ACTIVE."
                    })
                if class_template and class_template.program:
                    from .models_catalog import ProgramBranchAvailability
                    from .context import get_tenant_db_alias
                    chk_alias = get_tenant_db_alias() or 'default'
                    if hasattr(branch, '_state') and branch._state.db:
                        chk_alias = branch._state.db
                    if class_template.program.status != 'ACTIVE':
                        raise serializers.ValidationError({
                            "branch": f"Cannot schedule class '{class_template.name}' because its program '{class_template.program.name}' is not ACTIVE."
                        })
                    pba_qs = ProgramBranchAvailability.objects.using(chk_alias).filter(program=class_template.program)
                    if pba_qs.exists():
                        is_pba_active = pba_qs.filter(branch=branch, is_active=True).exists()
                        if not is_pba_active:
                            raise serializers.ValidationError({
                                "branch": f"Cannot schedule class '{class_template.name}' at '{branch.name}' because its program '{class_template.program.name}' is not active at this branch."
                            })

                # Check branch working hours (including split-shift support)
                from .models_govern import BranchWorkingHours, BranchOperatingException
                from .context import get_tenant_db_alias
                alias = get_tenant_db_alias() or 'default'
                day_names = {1: 'Monday', 2: 'Tuesday', 3: 'Wednesday', 4: 'Thursday', 5: 'Friday', 6: 'Saturday', 7: 'Sunday'}
                for dow in (days_of_week or []):
                    wh = BranchWorkingHours.objects.using(alias).filter(branch=branch, day_of_week=dow).first()
                    if wh:
                        d_name = day_names.get(dow, f'Day {dow}')
                        if not wh.is_open:
                            raise serializers.ValidationError({"branch": f"Branch '{branch.name}' is closed on {d_name}."})
                        if not wh.is_24_hours:
                            fits_s1 = bool(wh.open_time and wh.close_time and start_time >= wh.open_time and end_time <= wh.close_time)
                            fits_s2 = bool(
                                getattr(wh, 'has_split_shift', False) and
                                getattr(wh, 'open_time_2', None) and
                                getattr(wh, 'close_time_2', None) and
                                start_time >= wh.open_time_2 and
                                end_time <= wh.close_time_2
                            )
                            if getattr(wh, 'has_split_shift', False) and getattr(wh, 'open_time_2', None) and getattr(wh, 'close_time_2', None):
                                if not (fits_s1 or fits_s2):
                                    raise serializers.ValidationError({
                                        "start_time": (
                                            f"Class ({start_time.strftime('%H:%M')}–{end_time.strftime('%H:%M')}) falls outside branch operating shifts "
                                            f"({wh.open_time.strftime('%H:%M')}–{wh.close_time.strftime('%H:%M')} & "
                                            f"{wh.open_time_2.strftime('%H:%M')}–{wh.close_time_2.strftime('%H:%M')}) on {d_name}."
                                        )
                                    })
                            else:
                                if wh.open_time and start_time and start_time < wh.open_time:
                                    raise serializers.ValidationError(
                                        {"start_time": f"Class start time ({start_time.strftime('%H:%M')}) is before branch opening time ({wh.open_time.strftime('%H:%M')}) on {d_name}."}
                                    )
                                if wh.close_time and end_time and end_time > wh.close_time:
                                    raise serializers.ValidationError(
                                        {"end_time": f"Class end time ({end_time.strftime('%H:%M')}) is after branch closing time ({wh.close_time.strftime('%H:%M')}) on {d_name}."}
                                    )

                # Prevent duplicate active recurring rule for the same template, branch, time, and overlapping days
                if not self.instance and branch and class_template and start_time and end_time and target_status == 'ACTIVE':
                    existing_rules = ClassScheduleRule.objects.using(alias).filter(
                        branch=branch,
                        class_template=class_template,
                        start_time=start_time,
                        end_time=end_time,
                        status='ACTIVE',
                    )
                    target_days = set(days_of_week or [])
                    for er in existing_rules:
                        er_days = set(er.days_of_week or [])
                        common_days = target_days.intersection(er_days)
                        if common_days:
                            common_names = [day_names.get(d, f"Day {d}") for d in sorted(common_days)]
                            raise serializers.ValidationError({
                                "start_time": (
                                    f"An active recurring rule for '{class_template.name}' at '{branch.name}' already exists "
                                    f"from {start_time.strftime('%H:%M')} to {end_time.strftime('%H:%M')} on {', '.join(common_names)}."
                                )
                            })

                # Check holiday exceptions when valid_from is single date or short range
                if valid_from:
                    end_check = valid_until or valid_from
                    # If exact single day rule falls on a closed holiday
                    if valid_from == end_check:
                        holiday = BranchOperatingException.objects.using(alias).filter(
                            branch=branch, exception_date=valid_from, is_closed=True
                        ).first()
                        if holiday:
                            raise serializers.ValidationError({
                                "valid_from": f"Branch '{branch.name}' is closed on {valid_from} ({holiday.reason or 'Holiday/Maintenance'})."
                            })

        return attrs


class ClassOccurrenceTrainerSerializer(serializers.ModelSerializer):
    trainer_name = serializers.SerializerMethodField()
    trainer_code = serializers.SerializerMethodField()
    role_label = serializers.SerializerMethodField()

    class Meta:
        model = ClassOccurrenceTrainer
        fields = [
            'id', 'occurrence', 'trainer_profile', 'trainer_code', 'trainer_name',
            'trainer_role', 'role_label', 'status', 'assigned_at', 'created_at'
        ]
        read_only_fields = ['id', 'assigned_at', 'created_at']

    def get_role_label(self, obj):
        """The assignee's actual system role (e.g. Trainer, Admin) for display, instead of
        the per-occurrence LEAD/ASSISTANT role. Falls back to user_type, then 'Trainer'."""
        try:
            tp = obj.trainer_profile
            emp = getattr(tp, 'employee_profile', None) if tp else None
            up = getattr(emp, 'user_profile', None) if emp else None
            user = getattr(up, 'user', None) if up else None
            if not user:
                return 'Trainer'
            alias = obj._state.db or 'default'
            ra = (user.role_assignments.using(alias)
                  .filter(is_active=True, status='ACTIVE', role__is_active=True)
                  .select_related('role').order_by('assigned_at').first())
            if ra and ra.role and ra.role.name:
                return ra.role.name
            return getattr(user, 'user_type', None) or 'Trainer'
        except Exception:
            return 'Trainer'

    def get_trainer_code(self, obj):
        try:
            tp = obj.trainer_profile
            return tp.trainer_code if tp else ''
        except (ObjectDoesNotExist, AttributeError):
            return ''
        except Exception:
            return ''

    def get_trainer_name(self, obj):
        try:
            tp = obj.trainer_profile
            if not tp:
                return 'Trainer'
            emp = getattr(tp, 'employee_profile', None)
            up = getattr(emp, 'user_profile', None) if emp else None
            if up:
                first = getattr(up, 'first_name_snapshot', '') or ''
                last = getattr(up, 'last_name_snapshot', '') or ''
                full = f"{first} {last}".strip()
                if full and full.lower() not in ['sweat', 'sweat demo', 'demo']:
                    return full
                u = getattr(up, 'user', None)
                if u:
                    u_full = getattr(u, 'full_name', '') or ''
                    if u_full and u_full.lower() not in ['sweat', 'sweat demo', 'demo']:
                        return u_full
                    u_name = f"{getattr(u, 'first_name', '')} {getattr(u, 'last_name', '')}".strip()
                    if u_name and u_name.lower() not in ['sweat', 'sweat demo', 'demo']:
                        return u_name
                if full:
                    return f"{full} ({tp.trainer_code})"
            return tp.trainer_code or 'Trainer'
        except (ObjectDoesNotExist, AttributeError):
            return 'Trainer'
        except Exception:
            return 'Trainer'

    def validate(self, attrs):
        attrs = super().validate(attrs)
        occ = attrs.get('occurrence') or getattr(self.instance, 'occurrence', None)
        trainer = attrs.get('trainer_profile') or getattr(self.instance, 'trainer_profile', None)
        status_val = attrs.get('status') or getattr(self.instance, 'status', 'ASSIGNED')

        if occ and trainer and status_val in ['ASSIGNED', 'CONFIRMED']:
            from datetime import timedelta
            db_alias = getattr(occ._state, 'db', None) or 'default'
            if 'request' in self.context:
                from .views_classes import _get_db
                try:
                    db_alias = _get_db(self.context['request'])
                except Exception:
                    pass
            # At the same branch, back-to-back classes (end_at == next_start_at) are permitted (zero gap).
            # Across different branches, travel buffer (minimum_schedule_buffer_minutes) is enforced.
            buffer_min = getattr(trainer, 'minimum_schedule_buffer_minutes', 0) or 0
            from datetime import timedelta
            from django.db.models import Q
            buffer_delta = timedelta(minutes=buffer_min)

            target_start = occ.start_at - buffer_delta
            target_end = occ.end_at + buffer_delta

            if occ.branch_id:
                time_filter = (
                    (Q(occurrence__branch_id=occ.branch_id) & Q(occurrence__start_at__lt=occ.end_at, occurrence__end_at__gt=occ.start_at)) |
                    (~Q(occurrence__branch_id=occ.branch_id) & Q(occurrence__start_at__lt=target_end, occurrence__end_at__gt=target_start))
                )
            else:
                time_filter = Q(occurrence__start_at__lt=target_end, occurrence__end_at__gt=target_start)

            conflicts = ClassOccurrenceTrainer.objects.using(db_alias).filter(
                Q(trainer_profile=trainer) &
                Q(status__in=['ASSIGNED', 'CONFIRMED']) &
                time_filter
            )
            if self.instance and self.instance.pk:
                conflicts = conflicts.exclude(pk=self.instance.pk)
            conflicts = conflicts.exclude(occurrence=occ).exclude(occurrence__status__in=['CANCELLED', 'DEACTIVATED'])

            if conflicts.exists():
                c = conflicts.select_related('occurrence__branch', 'occurrence__class_template').first()
                c_occ = c.occurrence
                c_branch = c_occ.branch.name if c_occ.branch else 'Unknown'
                raise serializers.ValidationError({
                    'trainer_profile': (
                        f"Trainer {trainer.trainer_code} already has an overlapping class assignment "
                        f"({c_occ.class_template.name if c_occ.class_template else 'Class'} at {c_branch} "
                        f"from {c_occ.start_at.strftime('%H:%M')} to {c_occ.end_at.strftime('%H:%M')})."
                    )
                })
        return attrs


# Booking statuses that occupy a seat, used for the displayed "Booked" count only.
# NO_SHOW still counts: the member held a seat and never cancelled it.
# CANCELLED / RESCHEDULED / WAITLISTED are excluded because the seat is released.
# Capacity enforcement lives in services_bookings and is intentionally not changed.
SEAT_HOLDING_BOOKING_STATUSES = frozenset({
    'CONFIRMED', 'RESERVED', 'COMPLETED', 'ATTENDED', 'BOOKED', 'NO_SHOW',
})


class ClassOccurrenceSerializer(serializers.ModelSerializer):
    class_name = serializers.CharField(source='class_template.name', read_only=True)
    description = serializers.CharField(source='class_template.description', read_only=True)
    category = serializers.UUIDField(source='class_template.category_id', read_only=True)
    category_name = serializers.CharField(source='class_template.category.name', read_only=True)
    category_code = serializers.CharField(source='class_template.category.code', read_only=True)
    program = serializers.UUIDField(source='class_template.program_id', read_only=True)
    program_name = serializers.CharField(source='class_template.program.name', read_only=True)
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    branch_latitude = serializers.DecimalField(source='branch.latitude', max_digits=10, decimal_places=7, read_only=True)
    branch_longitude = serializers.DecimalField(source='branch.longitude', max_digits=10, decimal_places=7, read_only=True)
    branch_geofence_radius_meters = serializers.IntegerField(source='branch.geofence_radius_meters', read_only=True)
    branch_geofence_enforcement = serializers.CharField(source='branch.geofence_enforcement', read_only=True)
    trainers = serializers.SerializerMethodField()

    def get_trainers(self, obj):
        if obj.status in ('CANCELLED', 'DEACTIVATED'):
            return []
        assignments = []
        try:
            for a in obj.trainer_assignments.all():
                if a.status in ['ASSIGNED', 'CONFIRMED']:
                    try:
                        if a.trainer_profile:
                            assignments.append(a)
                    except (ObjectDoesNotExist, AttributeError):
                        continue
        except Exception:
            pass
        return ClassOccurrenceTrainerSerializer(assignments, many=True, context=self.context).data
    active_content = serializers.SerializerMethodField()
    trainer_checked_in = serializers.SerializerMethodField()
    trainer_check_in_details = serializers.SerializerMethodField()
    booking_count = serializers.SerializerMethodField()
    member_booking_count = serializers.SerializerMethodField()
    trial_booking_count = serializers.SerializerMethodField()
    waitlist_count = serializers.SerializerMethodField()
    start_time = serializers.TimeField(write_only=True, required=False)
    end_time = serializers.TimeField(write_only=True, required=False)
    is_eligible = serializers.SerializerMethodField()
    ineligibility_reason = serializers.SerializerMethodField()
    ineligibility_code = serializers.SerializerMethodField()

    def _get_eligibility(self, obj):
        if not hasattr(obj, '_cached_eligibility'):
            membership = self.context.get('membership')
            user_profile = self.context.get('user_profile')
            db_alias = self.context.get('db_alias')
            is_staff = self.context.get('is_staff', False)
            if membership or user_profile:
                from .services_bookings import BookingWaitlistAttendanceService
                obj._cached_eligibility = BookingWaitlistAttendanceService.evaluate_occurrence_eligibility(
                    occurrence=obj,
                    membership=membership,
                    user_profile=user_profile,
                    db_alias=db_alias,
                    is_staff=is_staff,
                )
            else:
                obj._cached_eligibility = {'eligible': True, 'reason_code': None, 'reason_message': None}
        return obj._cached_eligibility

    def get_is_eligible(self, obj):
        return self._get_eligibility(obj)['eligible']

    def get_ineligibility_reason(self, obj):
        return self._get_eligibility(obj)['reason_message']

    def get_ineligibility_code(self, obj):
        return self._get_eligibility(obj)['reason_code']

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        tz_name = getattr(instance.branch, 'timezone', None) or 'Asia/Kolkata'
        try:
            from zoneinfo import ZoneInfo
            branch_tz = ZoneInfo(tz_name)
        except Exception:
            branch_tz = None

        if instance.start_at:
            dt = instance.start_at.astimezone(branch_tz) if branch_tz else instance.start_at
            ret['start_time'] = dt.strftime('%H:%M:%S')
        if instance.end_at:
            dt = instance.end_at.astimezone(branch_tz) if branch_tz else instance.end_at
            ret['end_time'] = dt.strftime('%H:%M:%S')

        # Real-time lifecycle status evaluation
        now = timezone.now()
        if instance.status in ('CANCELLED', 'DEACTIVATED'):
            ret['status'] = instance.status
        elif instance.end_at and now >= instance.end_at:
            ret['status'] = 'COMPLETED'
        elif instance.start_at and instance.end_at and instance.start_at <= now < instance.end_at:
            ret['status'] = 'IN_PROGRESS'
        else:
            ret['status'] = instance.status or 'SCHEDULED'

        # Ensure consistent class name and trainer name aliases across frontend callers
        tmpl_name = (
            getattr(instance.class_template, 'name', None)
            or ret.get('class_name')
            or 'Class Session'
        )
        custom_title = (getattr(instance, 'title_override', None) or '').strip()
        ret['class_name'] = custom_title or tmpl_name
        ret['template_name'] = tmpl_name
        ret['class_template_name'] = tmpl_name
        ret['title_override'] = custom_title

        trainers_list = ret.get('trainers') or []
        lead_t = next((t.get('trainer_name') for t in trainers_list if t.get('trainer_name') and t.get('trainer_name') != 'Trainer'), None)
        if not lead_t and trainers_list:
            lead_t = trainers_list[0].get('trainer_name')
        if instance.status in ('CANCELLED', 'DEACTIVATED'):
            ret['trainer_name'] = 'Unassigned'
            ret['trainers'] = []
        else:
            ret['trainer_name'] = lead_t or getattr(instance, 'lead_trainer_snapshot', None) or 'Unassigned'

        if ret.get('online_join_url') == '__NONE__' or getattr(instance, 'online_provider', None) == 'NO_VIDEO':
            ret['online_join_url'] = ''
        elif not ret.get('online_join_url'):
            if ret.get('active_content') and ret['active_content'].get('external_url'):
                ret['online_join_url'] = ret['active_content']['external_url']
            elif instance.occurrence_date and getattr(instance, 'class_template_id', None):
                try:
                    from .models_wod import WorkoutContentItem
                    occ_dt_str = str(instance.occurrence_date)
                    tmpl = getattr(instance, 'class_template', None)
                    tmpl_name = (tmpl.name if tmpl else '').strip()
                    cat_name = (tmpl.category.name if tmpl and tmpl.category else '').upper()
                    
                    wod_qs = WorkoutContentItem.objects.using(instance._state.db or 'default').filter(
                        raw_import_data__date=occ_dt_str,
                        status='ACTIVE',
                    )
                    if 'PILATES' in cat_name:
                        wod_match = (
                            wod_qs.filter(raw_import_data__category_code='PILATES').first()
                            or wod_qs.filter(movement_name__icontains='Sweat Total').first()
                        )
                    else:
                        wod_match = wod_qs.filter(movement_name__icontains=tmpl_name).first() if tmpl_name else None

                    if wod_match and wod_match.video_url:
                        ret['online_join_url'] = wod_match.video_url
                except Exception:
                    pass

        return ret

    def get_trainer_checked_in(self, obj):
        try:
            return any(t.status == 'CONFIRMED' for t in obj.trainer_assignments.all())
        except Exception:
            return False

    def get_trainer_check_in_details(self, obj):
        if obj.status in ('CANCELLED', 'DEACTIVATED'):
            return {
                'checked_in': False,
                'trainer_name': None,
                'status': 'UNASSIGNED',
            }
        try:
            valid_trainers = []
            try:
                for t in obj.trainer_assignments.all():
                    if t.status in ['ASSIGNED', 'CONFIRMED']:
                        try:
                            if t.trainer_profile:
                                valid_trainers.append(t)
                        except (ObjectDoesNotExist, AttributeError):
                            continue
            except Exception:
                valid_trainers = []

            confirmed = next((t for t in valid_trainers if t.status == 'CONFIRMED'), None)
            if confirmed:
                t_name = None
                try:
                    tp = confirmed.trainer_profile
                    if tp and getattr(tp, 'employee_profile', None):
                        up = getattr(tp.employee_profile, 'user_profile', None)
                        if up and getattr(up, 'user', None):
                            t_name = up.user.full_name or up.user.email
                    if not t_name and tp:
                        t_name = tp.trainer_code
                except (ObjectDoesNotExist, AttributeError):
                    pass
                return {
                    'checked_in': True,
                    'trainer_name': t_name or 'Trainer',
                    'status': 'CONFIRMED',
                }
            assigned = next((t for t in valid_trainers if t.status in ['ASSIGNED', 'CONFIRMED']), None)
            if assigned:
                t_name = None
                try:
                    tp = assigned.trainer_profile
                    if tp and getattr(tp, 'employee_profile', None):
                        up = getattr(tp.employee_profile, 'user_profile', None)
                        if up and getattr(up, 'user', None):
                            t_name = up.user.full_name or up.user.email
                    if not t_name and tp:
                        t_name = tp.trainer_code
                except (ObjectDoesNotExist, AttributeError):
                    pass
                return {
                    'checked_in': False,
                    'trainer_name': t_name or 'Trainer',
                    'status': 'PENDING',
                }
            return {
                'checked_in': False,
                'trainer_name': None,
                'status': 'UNASSIGNED',
            }
        except Exception:
            return {'checked_in': False, 'status': 'UNKNOWN'}

    @staticmethod
    def _member_seat_count(obj) -> int:
        """Seat-holding member/class bookings (Booking rows) for this occurrence."""
        return sum(1 for b in obj.bookings.all() if b.status in SEAT_HOLDING_BOOKING_STATUSES)

    def get_booking_count(self, obj):
        if getattr(obj, 'annotated_booking_count', None) is not None:
            return obj.annotated_booking_count
        try:
            member_count = self._member_seat_count(obj)
        except Exception:
            return 0
        # Trial bookings live in a separate table; the class list view annotates their count.
        return member_count + self.get_trial_booking_count(obj)

    def get_member_booking_count(self, obj) -> int:
        try:
            return self._member_seat_count(obj)
        except Exception:
            logger.warning('member_booking_count failed for occurrence %s', getattr(obj, 'pk', None), exc_info=True)
            return 0

    def get_trial_booking_count(self, obj) -> int:
        return getattr(obj, 'annotated_trial_count', None) or 0

    def get_waitlist_count(self, obj):
        if getattr(obj, 'annotated_waitlist_count', None) is not None:
            return obj.annotated_waitlist_count
        try:
            return sum(1 for b in obj.bookings.all() if b.status == 'WAITLISTED')
        except Exception:
            return 0

    def get_active_content(self, obj):
        try:
            cache = getattr(obj, '_prefetched_objects_cache', None)
            if cache and 'content_assignments' in cache:
                active_list = [ca for ca in cache['content_assignments'] if ca.status == 'ACTIVE' and ca.content_item]
                active_list.sort(key=lambda ca: ca.assigned_at or timezone.now(), reverse=True)
                latest = active_list[0] if active_list else None
            else:
                latest = obj.content_assignments.filter(status='ACTIVE').select_related('content_item').order_by('-assigned_at').first()
            if latest and latest.content_item:
                return {
                    'id': str(latest.id),
                    'title': latest.content_item.title,
                    'content_type': latest.content_item.content_type,
                    'external_url': latest.content_item.external_url,
                    'rotation_cycle_number': latest.rotation_cycle_number,
                }
        except Exception:
            pass
        return None

    class Meta:
        model = ClassOccurrence
        fields = [
            'id', 'class_template', 'class_name', 'category', 'category_name', 'category_code',
            'program', 'program_name', 'schedule_rule', 'branch', 'branch_name',
            'branch_latitude', 'branch_longitude', 'branch_geofence_radius_meters', 'branch_geofence_enforcement',
            'occurrence_date', 'start_at', 'end_at', 'start_time', 'end_time', 'delivery_mode', 'title_override',
            'online_provider', 'online_join_url', 'capacity', 'trial_capacity',
            'waitlist_capacity', 'booking_open_at', 'booking_close_at',
            'cancellation_cutoff_at', 'status', 'is_manual', 'is_override',
            'trainers', 'trainer_checked_in', 'trainer_check_in_details', 'booking_count',
            'member_booking_count', 'trial_booking_count', 'waitlist_count',
            'active_content', 'is_eligible', 'ineligibility_reason', 'ineligibility_code', 'description', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
        extra_kwargs = {
            'start_at': {'required': False},
            'end_at': {'required': False},
            'occurrence_date': {'required': False},
            'capacity': {'required': False, 'allow_null': True},
            'trial_capacity': {'required': False, 'allow_null': True},
            'waitlist_capacity': {'required': False, 'allow_null': True},
        }

    def validate(self, attrs):
        start_time = attrs.pop('start_time', None)
        end_time = attrs.pop('end_time', None)
        occ_date = attrs.get('occurrence_date') or (self.instance.occurrence_date if self.instance else None)
        tpl = attrs.get('class_template') or (self.instance.class_template if self.instance else None)
        branch = attrs.get('branch') or (self.instance.branch if self.instance else None)

        if start_time and end_time and occ_date:
            if end_time <= start_time:
                raise serializers.ValidationError({"end_time": "end_time must be strictly greater than start_time."})
            import datetime
            import zoneinfo
            from django.utils import timezone
            branch_tz = zoneinfo.ZoneInfo(getattr(branch, 'timezone', None) or 'Asia/Kolkata')
            attrs['start_at'] = timezone.make_aware(datetime.datetime.combine(occ_date, start_time), timezone=branch_tz)
            attrs['end_at'] = timezone.make_aware(datetime.datetime.combine(occ_date, end_time), timezone=branch_tz)

        start_at = attrs.get('start_at') or (self.instance.start_at if self.instance else None)
        end_at = attrs.get('end_at') or (self.instance.end_at if self.instance else None)

        if start_at and end_at and end_at <= start_at:
            raise serializers.ValidationError({"end_at": "end_at must be strictly greater than start_at."})

        if start_at and not occ_date:
            attrs['occurrence_date'] = start_at.date()
            occ_date = start_at.date()

        # On UPDATE, a capacity field that was not sent keeps its current value (editing a session's
        # trainer/time must not reset a custom trial/waitlist capacity back to the defaults).
        if self.instance is not None:
            for _cap_field in ('capacity', 'trial_capacity', 'waitlist_capacity'):
                if _cap_field not in attrs or attrs.get(_cap_field) is None:
                    attrs[_cap_field] = getattr(self.instance, _cap_field)

        if tpl:
            if not self.instance and getattr(tpl, 'status', 'ACTIVE') != 'ACTIVE':
                raise serializers.ValidationError({"class_template": "Cannot schedule an occurrence for an inactive or non-active class template."})
            branch_avail = None
            if branch:
                from .models_classes import ClassBranchAvailability
                from .context import get_tenant_db_alias
                alias = get_tenant_db_alias() or getattr(getattr(self.context.get('request'), 'user', None), '_db_alias', None) or self.context.get('db_alias') or 'default'
                branch_avail = ClassBranchAvailability.objects.using(alias).filter(
                    class_template=tpl,
                    branch=branch,
                    status='ENABLED'
                ).first()

            if attrs.get('capacity') is None:
                attrs['capacity'] = (
                    branch_avail.capacity_override
                    if branch_avail and branch_avail.capacity_override is not None
                    else tpl.default_capacity
                )
            if attrs.get('trial_capacity') is None:
                attrs['trial_capacity'] = (
                    branch_avail.trial_capacity_override
                    if branch_avail and branch_avail.trial_capacity_override is not None
                    else tpl.default_trial_capacity
                )
            if attrs.get('waitlist_capacity') is None:
                attrs['waitlist_capacity'] = (
                    branch_avail.waitlist_capacity_override
                    if branch_avail and branch_avail.waitlist_capacity_override is not None
                    else tpl.default_waitlist_capacity
                )
            if 'delivery_mode' not in attrs or not attrs.get('delivery_mode'):
                attrs['delivery_mode'] = tpl.default_delivery_mode
        else:
            if attrs.get('capacity') is None:
                attrs['capacity'] = 20
            if attrs.get('trial_capacity') is None:
                attrs['trial_capacity'] = 0
            if attrs.get('waitlist_capacity') is None:
                attrs['waitlist_capacity'] = 0

        _cap, _trial = attrs.get('capacity'), attrs.get('trial_capacity')
        if _cap is not None and _trial is not None and int(_trial) > int(_cap):
            raise serializers.ValidationError({"trial_capacity": f"Trial spots ({_trial}) cannot be more than the class capacity ({_cap})."})

        if branch and occ_date and start_at and end_at:
            from .services_schedule import BranchScheduleService
            from .context import get_tenant_db_alias
            alias = get_tenant_db_alias() or 'default'
            eff = BranchScheduleService.get_effective_schedule_for_date(branch, occ_date, alias)
            if not eff.get('is_open', True):
                raise serializers.ValidationError({"branch": f"Branch '{branch.name}' is closed on {occ_date} ({eff.get('reason') or 'Closed'})."})
            if not eff.get('is_24_hours', False):
                st_time = start_at.time()
                et_time = end_at.time()
                if eff.get('open_time') and st_time < eff['open_time']:
                    raise serializers.ValidationError({"start_at": f"Class start time {st_time.strftime('%H:%M')} is before branch opening time {eff['open_time'].strftime('%H:%M')}."})
                if eff.get('close_time') and et_time > eff['close_time']:
                    raise serializers.ValidationError({"end_at": f"Class end time {et_time.strftime('%H:%M')} is after branch closing time {eff['close_time'].strftime('%H:%M')}."})

        return attrs


class PackageClassAccessRuleSerializer(serializers.ModelSerializer):
    class_name = serializers.CharField(source='class_template.name', read_only=True)
    category_name = serializers.CharField(source='class_category.name', read_only=True)

    class Meta:
        model = PackageClassAccessRule
        fields = [
            'id', 'package_version', 'class_template', 'class_name',
            'class_category', 'category_name', 'branch', 'access_type',
            'entitlement_type', 'units_per_booking', 'status', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']


class ClassScheduleImportBatchSerializer(serializers.ModelSerializer):
    class Meta:
        model = ClassScheduleImportBatch
        fields = [
            'id', 'organization', 'branch', 'file', 'import_source', 'status',
            'total_rows', 'valid_rows', 'invalid_rows', 'imported_rows',
            'uploaded_at', 'completed_at', 'created_at'
        ]
        read_only_fields = ['id', 'uploaded_at', 'completed_at', 'created_at']


class ClassScheduleImportRowSerializer(serializers.ModelSerializer):
    class Meta:
        model = ClassScheduleImportRow
        fields = [
            'id', 'import_batch', 'row_number', 'class_name_input', 'class_template',
            'branch', 'trainer_name_input', 'trainer_profile', 'start_time', 'end_time',
            'days_of_week', 'valid_from', 'valid_until', 'delivery_mode',
            'validation_status', 'validation_errors', 'created_schedule_rule', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']


class ClassContentItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = ClassContentItem
        fields = [
            'id', 'organization', 'title', 'description', 'content_type',
            'external_url', 'file', 'display_order', 'status', 'created_at'
        ]
        read_only_fields = ['id', 'organization', 'created_at']


class ClassContentMappingSerializer(serializers.ModelSerializer):
    content_title = serializers.CharField(source='content_item.title', read_only=True)

    class Meta:
        model = ClassContentMapping
        fields = [
            'id', 'content_item', 'content_title', 'class_template',
            'class_category', 'program', 'trainer_specialty', 'branch',
            'delivery_mode', 'status', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']


class ClassContentAssignmentSerializer(serializers.ModelSerializer):
    content_title = serializers.CharField(source='content_item.title', read_only=True)

    class Meta:
        model = ClassContentAssignment
        fields = [
            'id', 'occurrence', 'content_item', 'content_title', 'trainer_profile',
            'rotation_cycle_number', 'rotation_position', 'assignment_method',
            'status', 'viewed_at', 'assigned_at', 'created_at'
        ]
        read_only_fields = ['id', 'assigned_at', 'created_at']


class ClassDemandEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = ClassDemandEvent
        fields = [
            'id', 'class_template', 'occurrence', 'branch', 'user_profile',
            'booking_id', 'event_type', 'event_at', 'metadata', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']


class ClassScheduleRecommendationSerializer(serializers.ModelSerializer):
    class_name = serializers.CharField(source='class_template.name', read_only=True)

    class Meta:
        model = ClassScheduleRecommendation
        fields = [
            'id', 'planning_run', 'branch', 'class_template', 'class_name',
            'recommended_day_of_week', 'recommended_date', 'recommended_start_time',
            'recommended_end_time', 'recommended_delivery_mode', 'recommended_capacity',
            'demand_score', 'recommendation_type', 'reason_codes', 'status',
            'manager_comment', 'reviewed_at', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']


class ClassDemandPlanningRunSerializer(serializers.ModelSerializer):
    recommendations = ClassScheduleRecommendationSerializer(many=True, read_only=True)

    class Meta:
        model = ClassDemandPlanningRun
        fields = [
            'id', 'organization', 'branch', 'planning_type', 'analysis_from',
            'analysis_to', 'planning_from', 'planning_to', 'status',
            'generated_by_type', 'recommendation_count', 'recommendations',
            'approved_at', 'created_at'
        ]
        read_only_fields = ['id', 'organization', 'created_at']
