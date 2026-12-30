from apps.tenant_core import views_cms
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    OrganizationViewSet, LocationViewSet, BranchViewSet, CompanyEntityViewSet,
    TenantUserViewSet, DepartmentViewSet, RoleViewSet, RoleAssignmentViewSet, UserBranchViewSet,
    ModuleCatalogViewSet, SubmoduleCatalogViewSet, PermissionViewSet,
    BranchModuleViewSet, RolePermissionSetViewSet,
    OrganizationSettingsViewSet, BranchSettingsViewSet,
    NotificationTemplateViewSet, TenantAuditEventViewSet,
    BranchWorkingHoursViewSet, BranchOperatingExceptionViewSet,
    VerifyAccessView, TenantDatabaseHealthView,
)
from .views_voice_agent import (
    VoiceAgentBranchesView,
    VoiceAgentClassesView,
    VoiceAgentBookTrialView,
    VoiceAgentLeadContextView,
    VoiceAgentRescheduleTrialView,
    VoiceAgentCancelTrialView,
    VoiceAgentCallOutcomeView,
    VoiceAgentCallbackView,
    VoiceAgentTransferCallView,
    VoiceAgentStudioFaqView,
)
from .views_activity_audit import ActivityAuditLogViewSet
from .views_storage import (
    FileViewSet,
    StorageConfirmUploadView,
    StoragePresignDownloadView,
    StoragePresignUploadView,
)
from .views_privacy import (
    ProcessingPurposeViewSet,
    ConsentRecordViewSet,
    PrivacyRequestViewSet,
)
from .views_integrations import TenantIntegrationViewSet
from .views_security_policy import SecurityPolicyView
from . import views_telephony
from . import views_telephony_dial_events
from . import views_public_trial
from . import views_pos
from . import views_mobile
from .views_audit_outbox import (
    BusinessAuditEventViewSet,
    IdempotencyRecordViewSet,
    DomainOutboxEventViewSet,
    ReasonCodeViewSet,
)
from .views_workforce import (
    UserProfileViewSet,
    EmployeeProfileViewSet,
    TrainerProfileViewSet,
    SalesProfileViewSet,
    EmployeeWorkScheduleViewSet,
    EmployeeScheduleExceptionViewSet,
    TrainerSpecialtyViewSet,
    TrainerSpecialtyAssignmentViewSet,
)
from .views_whatsapp import WhatsAppAutomationPolicyViewSet
from .views_crm import (
    LeadSourceViewSet,
    LeadViewSet,
    LeadAttributionViewSet,
    LeadStatusHistoryViewSet,
    LeadAssignmentViewSet,
    LeadNoteViewSet,
    LeadActivityViewSet,
    IntakeFormViewSet,
    IntakeQuestionViewSet,
    IntakeQuestionOptionViewSet,
    IntakeSubmissionViewSet,
    TrialBookingViewSet,
    TrialStatusHistoryViewSet,
    LeadConversionViewSet,
    SalesFollowupTaskViewSet,
    CRMStageSlaPolicyViewSet,
    CRMStageAutomationRuleViewSet,
    CRMTrialReminderPolicyViewSet,
    CRMAttentionPolicyViewSet,
    CRMAgentAssignmentConfigViewSet,
    CRMCommunicationChannelsViewSet,
    CommunicationMessageViewSet,
    CRMCampaignPerformanceViewSet,
    CRMDashboardViewSet,
    InAppNotificationViewSet,
    LeadTransferViewSet,
)
from .views_automation import (
    AutomationWorkflowViewSet,
    AutomationExecutionViewSet,
)
from .views_catalog import (
    TermsDocumentViewSet,
    TermsDocumentVersionViewSet,
    TermsAcceptanceViewSet,
    ProgramCategoryViewSet,
    ProgramTypeViewSet,
    ProgramViewSet,
    ProgramBranchAvailabilityViewSet,
    PackageViewSet,
    PackageVersionViewSet,
    PackagePriceViewSet,
    PackageBranchAvailabilityViewSet,
    PackageEntitlementDefinitionViewSet,
)
from .views_classes import (
    ClassesMetadataView,
    ClassCategoryViewSet,
    ClassTemplateViewSet,
    ClassPriceViewSet,
    ClassBranchAvailabilityViewSet,
    ClassScheduleRuleViewSet,
    ClassOccurrenceViewSet,
    ClassOccurrenceTrainerViewSet,
    PackageClassAccessRuleViewSet,
    ClassSpecialtyRequirementViewSet,
    ClassScheduleImportBatchViewSet,
    ClassScheduleImportRowViewSet,
    ClassContentItemViewSet,
    ClassContentMappingViewSet,
    ClassContentAssignmentViewSet,
    ClassDemandEventViewSet,
    ClassDemandPlanningRunViewSet,
    ClassScheduleRecommendationViewSet,
    ClassScheduleBulkImportViewSet,
    ClassVideoBulkImportViewSet,
)
from .views_appointments import (
    AppointmentTypeViewSet,
    AppointmentTypeSpecialtyRequirementViewSet,
    AppointmentViewSet,
    AppointmentTrainerViewSet,
)
from .views_commerce import (
    OrderViewSet,
    OrderItemViewSet,
    PaymentTransactionViewSet,
    RefundViewSet,
    MemberInvoiceViewSet,
    PaymentLinkViewSet,
)
from .views_discounts import (
    DiscountCampaignViewSet,
    DiscountCodeViewSet,
    DiscountEligibilityRuleViewSet,
    DiscountRedemptionViewSet,
)
from .views_memberships import (
    MembershipViewSet,
    MembershipEntitlementViewSet,
    MembershipEntitlementLedgerViewSet,
    MembershipFreezeViewSet,
    MembershipRenewalPolicyViewSet,
    MembershipChangePolicyViewSet,
    MembershipChangeRequestViewSet,
    MembershipBranchHistoryViewSet,
    MembershipExtensionViewSet,
    MembershipPolicyConfigViewSet,
)
from .views_pulsecube import PulseCubeViewSet
from .views_members import MemberViewSet
from .views_bookings import (
    BookingViewSet,
    BookingPolicySetViewSet,
    BookingCancellationRuleViewSet,
    BookingPolicyViewSet,
    RewardRedemptionRuleViewSet,
    AttendancePolicySetViewSet,
    AttendancePenaltyRuleViewSet,
    MemberAttendanceStateViewSet,
    AttendanceRecordViewSet,
    AccessEventViewSet,
    AccessControlBulkIngestView,
    AccessControlSyncPassesView,
    TurnstileVerifyPunchView,
    CRMClassPassScanView,
)
from .views_turnstile import (
    TurnstileActiveTokensView,
    TurnstileDeviceListView,
    TurnstileStaleTokensView,
)
from .views_rewards import (
    ReferralProgramViewSet,
    ReferralIdentifierViewSet,
    ReferralViewSet,
    ReferralQualificationRuleViewSet,
    ReferralBenefitRuleViewSet,
    RewardAccountViewSet,
    RewardLedgerViewSet,
    OrderRewardRedemptionViewSet,
)
from .views_approvals import (
    ApprovalRequestViewSet,
    ApprovalActionViewSet,
)

router = DefaultRouter()
router.register(r'approval-requests', ApprovalRequestViewSet, basename='approval-request')
router.register(r'approval-actions', ApprovalActionViewSet, basename='approval-action')

router.register(r'referral-programs', ReferralProgramViewSet, basename='referral-program')
router.register(r'referral-identifiers', ReferralIdentifierViewSet, basename='referral-identifier')
router.register(r'referrals', ReferralViewSet, basename='referral')
router.register(r'referral-qualification-rules', ReferralQualificationRuleViewSet, basename='referral-qualification-rule')
router.register(r'referral-benefit-rules', ReferralBenefitRuleViewSet, basename='referral-benefit-rule')
router.register(r'reward-accounts', RewardAccountViewSet, basename='reward-account')
router.register(r'reward-ledgers', RewardLedgerViewSet, basename='reward-ledger')
router.register(r'order-reward-redemptions', OrderRewardRedemptionViewSet, basename='order-reward-redemption')

router.register(r'bookings', BookingViewSet, basename='booking')
router.register(r'booking-policy', BookingPolicyViewSet, basename='booking-policy')
router.register(r'booking-policy-sets', BookingPolicySetViewSet, basename='booking-policy-set')
router.register(r'booking-cancellation-rules', BookingCancellationRuleViewSet, basename='booking-cancellation-rule')
router.register(r'reward-redemption-rules', RewardRedemptionRuleViewSet, basename='reward-redemption-rule')
router.register(r'attendance-policy-sets', AttendancePolicySetViewSet, basename='attendance-policy-set')
router.register(r'attendance-penalty-rules', AttendancePenaltyRuleViewSet, basename='attendance-penalty-rule')
router.register(r'member-attendance-states', MemberAttendanceStateViewSet, basename='member-attendance-state')
router.register(r'attendance-records', AttendanceRecordViewSet, basename='attendance-record')
router.register(r'access-events', AccessEventViewSet, basename='access-event')

router.register(r'memberships', MembershipViewSet, basename='membership')
router.register(r'members', MemberViewSet, basename='member')
router.register(r'membership-entitlements', MembershipEntitlementViewSet, basename='membership-entitlement')
router.register(r'membership-entitlement-ledgers', MembershipEntitlementLedgerViewSet, basename='membership-entitlement-ledger')
router.register(r'membership-freezes', MembershipFreezeViewSet, basename='membership-freeze')
router.register(r'membership-renewal-policies', MembershipRenewalPolicyViewSet, basename='membership-renewal-policy')
router.register(r'membership-change-policies', MembershipChangePolicyViewSet, basename='membership-change-policy')
router.register(r'membership-change-requests', MembershipChangeRequestViewSet, basename='membership-change-request')
router.register(r'membership-branch-histories', MembershipBranchHistoryViewSet, basename='membership-branch-history')
router.register(r'membership-extensions', MembershipExtensionViewSet, basename='membership-extension')
router.register(r'membership-policy-configs', MembershipPolicyConfigViewSet, basename='membership-policy-config')
router.register(r'pulsecube-events', PulseCubeViewSet, basename='pulsecube-event')

router.register(r'discount-campaigns', DiscountCampaignViewSet, basename='discount-campaign')
router.register(r'discount-codes', DiscountCodeViewSet, basename='discount-code')
router.register(r'discount-eligibility-rules', DiscountEligibilityRuleViewSet, basename='discount-eligibility-rule')
router.register(r'discount-redemptions', DiscountRedemptionViewSet, basename='discount-redemption')

router.register(r'orders', OrderViewSet, basename='order')
router.register(r'order-items', OrderItemViewSet, basename='order-item')
router.register(r'payment-transactions', PaymentTransactionViewSet, basename='payment-transaction')
router.register(r'refunds', RefundViewSet, basename='refund')
router.register(r'member-invoices', MemberInvoiceViewSet, basename='member-invoice')
router.register(r'payment-links', PaymentLinkViewSet, basename='payment-link')

router.register(r'appointment-types', AppointmentTypeViewSet, basename='appointment-type')
router.register(r'appointment-type-specialties', AppointmentTypeSpecialtyRequirementViewSet, basename='appointment-type-specialty')
router.register(r'appointments', AppointmentViewSet, basename='appointment')
router.register(r'appointment-trainers', AppointmentTrainerViewSet, basename='appointment-trainer')
router.register(r'class-categories', ClassCategoryViewSet, basename='class-category')
router.register(r'class-templates', ClassTemplateViewSet, basename='class-template')
router.register(r'class-prices', ClassPriceViewSet, basename='class-price')
router.register(r'class-branch-availability', ClassBranchAvailabilityViewSet, basename='class-branch-availability')
router.register(r'class-branch-availabilities', ClassBranchAvailabilityViewSet, basename='class-branch-availabilities')
router.register(r'class-schedule-rules', ClassScheduleRuleViewSet, basename='class-schedule-rule')
router.register(r'class-occurrences', ClassOccurrenceViewSet, basename='class-occurrence')
router.register(r'class-occurrence-trainers', ClassOccurrenceTrainerViewSet, basename='class-occurrence-trainer')
router.register(r'package-class-access-rules', PackageClassAccessRuleViewSet, basename='package-class-access-rule')
router.register(r'class-specialty-requirements', ClassSpecialtyRequirementViewSet, basename='class-specialty-requirement')
router.register(r'class-schedule-import-batches', ClassScheduleImportBatchViewSet, basename='class-schedule-import-batch')
router.register(r'class-schedule-import-rows', ClassScheduleImportRowViewSet, basename='class-schedule-import-row')
router.register(r'class-content-items', ClassContentItemViewSet, basename='class-content-item')
router.register(r'class-content-mappings', ClassContentMappingViewSet, basename='class-content-mapping')
router.register(r'class-content-assignments', ClassContentAssignmentViewSet, basename='class-content-assignment')
router.register(r'class-demand-events', ClassDemandEventViewSet, basename='class-demand-event')
router.register(r'class-demand-planning-runs', ClassDemandPlanningRunViewSet, basename='class-demand-planning-run')
router.register(r'class-schedule-recommendations', ClassScheduleRecommendationViewSet, basename='class-schedule-recommendation')
router.register(r'class-schedule-bulk-import', ClassScheduleBulkImportViewSet, basename='class-schedule-bulk-import')
router.register(r'class-video-bulk-import', ClassVideoBulkImportViewSet, basename='class-video-bulk-import')

router.register(r'terms-documents', TermsDocumentViewSet, basename='terms-document')
router.register(r'terms-document-versions', TermsDocumentVersionViewSet, basename='terms-document-version')
router.register(r'terms-acceptances', TermsAcceptanceViewSet, basename='terms-acceptance')
router.register(r'program-categories', ProgramCategoryViewSet, basename='program-category')
router.register(r'program-types', ProgramTypeViewSet, basename='program-type')
router.register(r'programs', ProgramViewSet, basename='program')
router.register(r'program-branch-availability', ProgramBranchAvailabilityViewSet, basename='program-branch-availability')
router.register(r'program-branch-availabilities', ProgramBranchAvailabilityViewSet, basename='program-branch-availabilities')
router.register(r'packages', PackageViewSet, basename='package')
router.register(r'package-versions', PackageVersionViewSet, basename='package-version')
router.register(r'package-prices', PackagePriceViewSet, basename='package-price')
router.register(r'package-branch-availability', PackageBranchAvailabilityViewSet, basename='package-branch-availability')
router.register(r'package-branch-availabilities', PackageBranchAvailabilityViewSet, basename='package-branch-availabilities')

router.register(r'package-entitlement-definitions', PackageEntitlementDefinitionViewSet, basename='package-entitlement-definition')

router.register(r'business-audit-events', BusinessAuditEventViewSet, basename='business-audit-event')
router.register(r'idempotency-records', IdempotencyRecordViewSet, basename='idempotency-record')
router.register(r'outbox-events', DomainOutboxEventViewSet, basename='outbox-event')
router.register(r'reason-codes', ReasonCodeViewSet, basename='reason-code')
router.register(r'user-profiles', UserProfileViewSet, basename='user-profile')
router.register(r'employee-profiles', EmployeeProfileViewSet, basename='employee-profile')
router.register(r'trainer-profiles', TrainerProfileViewSet, basename='trainer-profile')
router.register(r'sales-profiles', SalesProfileViewSet, basename='sales-profile')
router.register(r'work-schedules', EmployeeWorkScheduleViewSet, basename='work-schedule')
router.register(r'schedule-exceptions', EmployeeScheduleExceptionViewSet, basename='schedule-exception')
router.register(r'trainer-specialties', TrainerSpecialtyViewSet, basename='trainer-specialty')
router.register(r'trainer-specialty-assignments', TrainerSpecialtyAssignmentViewSet, basename='trainer-specialty-assignment')
router.register(r'lead-sources', LeadSourceViewSet, basename='lead-source')
router.register(r'leads', LeadViewSet, basename='lead')
router.register(r'lead-attributions', LeadAttributionViewSet, basename='lead-attribution')
router.register(r'lead-status-history', LeadStatusHistoryViewSet, basename='lead-status-history')
router.register(r'lead-assignments', LeadAssignmentViewSet, basename='lead-assignment')
router.register(r'lead-notes', LeadNoteViewSet, basename='lead-note')
router.register(r'lead-activities', LeadActivityViewSet, basename='lead-activity')
router.register(r'intake-forms', IntakeFormViewSet, basename='intake-form')
router.register(r'intake-questions', IntakeQuestionViewSet, basename='intake-question')
router.register(r'intake-question-options', IntakeQuestionOptionViewSet, basename='intake-question-option')
router.register(r'intake-submissions', IntakeSubmissionViewSet, basename='intake-submission')
router.register(r'trial-bookings', TrialBookingViewSet, basename='trial-booking')
router.register(r'trial-status-history', TrialStatusHistoryViewSet, basename='trial-status-history')
router.register(r'lead-conversions', LeadConversionViewSet, basename='lead-conversion')
router.register(r'sales-followup-tasks', SalesFollowupTaskViewSet, basename='sales-followup-task')
router.register(r'crm/sla-policies', CRMStageSlaPolicyViewSet, basename='crm-sla-policy')
router.register(r'crm/stage-automation-rules', CRMStageAutomationRuleViewSet, basename='crm-stage-automation-rule')
router.register(r'crm/trial-reminder-policy', CRMTrialReminderPolicyViewSet, basename='crm-trial-reminder-policy')
router.register(r'crm/attention-policy', CRMAttentionPolicyViewSet, basename='crm-attention-policy')
router.register(r'crm/agent-assignment-config', CRMAgentAssignmentConfigViewSet, basename='crm-agent-assignment-config')
router.register(r'crm/lead-transfers', LeadTransferViewSet, basename='crm-lead-transfer')
router.register(r'crm/channels', CRMCommunicationChannelsViewSet, basename='crm-channel')
router.register(r'crm/whatsapp-policy', WhatsAppAutomationPolicyViewSet, basename='crm-whatsapp-policy')
router.register(r'crm/communications', CommunicationMessageViewSet, basename='crm-communication')
router.register(r'crm/campaigns', CRMCampaignPerformanceViewSet, basename='crm-campaign')
router.register(r'crm/dashboard', CRMDashboardViewSet, basename='crm-dashboard')
router.register(r'automation/workflows', AutomationWorkflowViewSet, basename='automation-workflow')
router.register(r'automation/executions', AutomationExecutionViewSet, basename='automation-execution')
router.register(r'organizations', OrganizationViewSet, basename='organization')
router.register(r'company-entities', CompanyEntityViewSet, basename='company-entity')
router.register(r'locations', LocationViewSet, basename='location')
router.register(r'branches', BranchViewSet, basename='branch')
router.register(r'users', TenantUserViewSet, basename='user')
router.register(r'user-branches', UserBranchViewSet, basename='user-branch')
router.register(r'departments', DepartmentViewSet, basename='department')
router.register(r'roles', RoleViewSet, basename='role')
router.register(r'role-assignments', RoleAssignmentViewSet, basename='role-assignment')
router.register(r'modules', ModuleCatalogViewSet, basename='module')
router.register(r'module-catalog', ModuleCatalogViewSet, basename='module-catalog')
router.register(r'submodules', SubmoduleCatalogViewSet, basename='submodule')
router.register(r'permissions', PermissionViewSet, basename='permission')
router.register(r'branch-modules', BranchModuleViewSet, basename='branch-module')
router.register(r'permission-sets', RolePermissionSetViewSet, basename='permission-set')
router.register(r'organization-settings', OrganizationSettingsViewSet, basename='organization-settings')
router.register(r'branch-settings', BranchSettingsViewSet, basename='branch-settings')
router.register(r'branch-working-hours', BranchWorkingHoursViewSet, basename='branch-working-hours')
router.register(r'branch-operating-exceptions', BranchOperatingExceptionViewSet, basename='branch-operating-exceptions')
router.register(r'notification-templates', NotificationTemplateViewSet, basename='notification-template')
router.register(r'audit-events', TenantAuditEventViewSet, basename='audit-event')
router.register(r'activity-logs', ActivityAuditLogViewSet, basename='activity-log')
router.register(r'files', FileViewSet, basename='file')
router.register(r'processing-purposes', ProcessingPurposeViewSet, basename='processing-purpose')
router.register(r'consent-records', ConsentRecordViewSet, basename='consent-record')
router.register(r'privacy-requests', PrivacyRequestViewSet, basename='privacy-request')
router.register(r'integrations', TenantIntegrationViewSet, basename='integration')
router.register(r'in-app-notifications', InAppNotificationViewSet, basename='in-app-notification')
router.register(r'notifications', InAppNotificationViewSet, basename='notification')

from .views_meta_leads import MetaLeadMappingViewSet, MetaLeadImportViewSet
router.register(r'meta-lead-mappings', MetaLeadMappingViewSet, basename='meta-lead-mapping')
router.register(r'meta-lead-imports', MetaLeadImportViewSet, basename='meta-lead-import')

from .views_wod import WorkoutContentItemViewSet, WorkoutTagViewSet
router.register(r'wod/content-items', WorkoutContentItemViewSet, basename='wod-content-item')
router.register(r'wod/tags', WorkoutTagViewSet, basename='wod-tag')

from .views_inventory import ProductViewSet, RetailOrderViewSet, InventoryMovementViewSet, SupplierViewSet
from . import views_community

router.register(r'products', ProductViewSet, basename='product')
router.register(r'retail-orders', RetailOrderViewSet, basename='retail-order')
router.register(r'inventory-movements', InventoryMovementViewSet, basename='inventory-movement')
router.register(r'suppliers', SupplierViewSet, basename='supplier')

from .views_assessment import AssessmentSessionViewSet, AssessmentProgressionViewSet, StudioScreenPairingView
router.register(r'assessments', AssessmentSessionViewSet, basename='assessment')
router.register(r'assessment-progressions', AssessmentProgressionViewSet, basename='assessment-progression')

from .views_tickets import SupportTicketViewSet
router.register(r'tickets', SupportTicketViewSet, basename='ticket')

from .views_import_engine import UniversalImportViewSet
router.register(r'excel-imports', UniversalImportViewSet, basename='excel-imports')


# CMS (Content Management System)
router.register(r'cms/banners', views_cms.CMSBannerViewSet, basename='cms-banner')
router.register(r'cms/categories', views_cms.ProgramCategoryMediaViewSet, basename='cms-category')
router.register(r'cms/media', views_cms.CMSMediaAssetViewSet, basename='cms-media')

app_name = 'tenant_core'

from .views_invoice import WebOrderInvoiceView, WebInvoiceRenderView

urlpatterns = [
    path('members/<uuid:pk>/renewal-remark/', MemberViewSet.as_view({'post': 'renewal_remark', 'patch': 'renewal_remark'}), name='member-renewal-remark'),
    path('members/<uuid:pk>/billing/', MemberViewSet.as_view({'get': 'billing', 'post': 'billing', 'patch': 'billing'}), name='member-billing'),
    path('members/<uuid:pk>/renewal-followup/', MemberViewSet.as_view({'post': 'renewal_followup', 'patch': 'renewal_followup'}), name='member-renewal-followup'),
    path('database-health/', TenantDatabaseHealthView.as_view(), name='tenant-database-health'),
    path('verify-access/', VerifyAccessView.as_view(), name='verify-access'),
    path('security-policy/current/', SecurityPolicyView.as_view(), name='tenant-security-policy'),
    path('storage/presign-upload/', StoragePresignUploadView.as_view(), name='storage-presign-upload'),
    path('storage/confirm-upload/', StorageConfirmUploadView.as_view(), name='storage-confirm-upload'),
    path('storage/presign-download/<uuid:id>/', StoragePresignDownloadView.as_view(), name='storage-presign-download'),
    path('classes/metadata/', ClassesMetadataView.as_view(), name='classes-metadata'),
    path('voice-agent/context/', VoiceAgentLeadContextView.as_view(), name='tenant-voice-agent-context'),
    path('voice-agent/branches/', VoiceAgentBranchesView.as_view(), name='tenant-voice-agent-branches'),
    path('voice-agent/studio-faq/', VoiceAgentStudioFaqView.as_view(), name='tenant-voice-agent-studio-faq'),
    path('voice-agent/classes/', VoiceAgentClassesView.as_view(), name='tenant-voice-agent-classes'),
    path('voice-agent/book-trial/', VoiceAgentBookTrialView.as_view(), name='tenant-voice-agent-book-trial'),
    path('voice-agent/reschedule-trial/', VoiceAgentRescheduleTrialView.as_view(), name='tenant-voice-agent-reschedule-trial'),
    path('voice-agent/cancel-trial/', VoiceAgentCancelTrialView.as_view(), name='tenant-voice-agent-cancel-trial'),
    path('voice-agent/callback/', VoiceAgentCallbackView.as_view(), name='tenant-voice-agent-callback'),
    path('voice-agent/transfer/', VoiceAgentTransferCallView.as_view(), name='tenant-voice-agent-transfer'),
    path('voice-agent/call-outcome/', VoiceAgentCallOutcomeView.as_view(), name='tenant-voice-agent-call-outcome'),
    path('access-control/events/bulk/', AccessControlBulkIngestView.as_view(), name='access-control-bulk-ingest'),
    path('access-control/sync/', AccessControlSyncPassesView.as_view(), name='access-control-sync-passes'),
    path('access/turnstile/verify-punch/', TurnstileVerifyPunchView.as_view(), name='tenant-turnstile-verify-punch'),
    # Staff-operated manual pass scan for a class session (front-desk fallback until turnstile is live)
    path('access/class-pass-scan/', CRMClassPassScanView.as_view(), name='tenant-class-pass-scan'),
    # Turnstile fleet management — used by studio daemons
    path('access/turnstile/active-tokens/', TurnstileActiveTokensView.as_view(), name='tenant-turnstile-active-tokens'),
    path('access/turnstile/devices/', TurnstileDeviceListView.as_view(), name='tenant-turnstile-devices'),
    path('access/turnstile/stale-tokens/', TurnstileStaleTokensView.as_view(), name='tenant-turnstile-stale-tokens'),

    # Admin Community & Social Transformations Engine
    path('community/overview/', views_community.CommunityAdminOverviewView.as_view(), name='admin-community-overview'),
    path('community/media/upload/', views_community.CommunityMediaUploadView.as_view(), name='admin-community-media-upload'),
    path('community/posts/', views_community.CommunityAdminPostsView.as_view(), name='admin-community-posts'),
    path('community/posts/<uuid:pk>/', views_community.CommunityAdminPostsView.as_view(), name='admin-community-posts-detail'),
    path('community/reports/', views_community.CommunityAdminReportsView.as_view(), name='admin-community-reports'),
    path('community/reports/<uuid:pk>/resolve/', views_community.CommunityAdminReportsView.as_view(), name='admin-community-reports-resolve'),
    path('community/requests/', views_community.CommunityAdminRequestsView.as_view(), name='admin-community-requests'),
    path('community/requests/<uuid:pk>/', views_community.CommunityAdminRequestsView.as_view(), name='admin-community-requests-detail'),
    path('community/users/<uuid:user_id>/sanction/', views_community.CommunityAdminSanctionsView.as_view(), name='admin-community-sanction-user'),
    path('community/audit-logs/', views_community.CommunityAdminAuditLogsView.as_view(), name='admin-community-audit-logs'),

    path('assessments/test-library/', AssessmentSessionViewSet.as_view({'get': 'test_library'}), name='assessment-test-library'),
    path('assessments/my-report/', AssessmentSessionViewSet.as_view({'get': 'my_report'}), name='assessment-my-report'),
    path('assessments/estimate-timeline/', AssessmentSessionViewSet.as_view({'post': 'estimate_timeline'}), name='assessment-estimate-timeline'),
    path('assessments/food-search/', AssessmentSessionViewSet.as_view({'get': 'food_search'}), name='assessment-food-search'),
    path('assessments/register-lead/', AssessmentSessionViewSet.as_view({'post': 'register_lead'}), name='assessment-register-lead'),
    path('assessments/<uuid:pk>/capture/', AssessmentSessionViewSet.as_view({'post': 'capture_photos'}), name='assessment-capture'),
    path('assessments/<uuid:pk>/transformation/', AssessmentSessionViewSet.as_view({'post': 'transformation', 'get': 'transformation_status_view'}), name='assessment-transformation'),
    path('assessments/<uuid:pk>/transformation/review/', AssessmentSessionViewSet.as_view({'post': 'transformation_review'}), name='assessment-transformation-review'),
    path('assessments/<uuid:pk>/scan/', AssessmentSessionViewSet.as_view({'get': 'scan_status_view'}), name='assessment-scan-status'),
    path('assessments/<uuid:pk>/rescan/', AssessmentSessionViewSet.as_view({'post': 'rescan'}), name='assessment-rescan'),
    path('assessments/<uuid:pk>/nutrition/generate/', AssessmentSessionViewSet.as_view({'post': 'generate_nutrition'}), name='assessment-nutrition-generate'),
    path('assessments/<uuid:pk>/nutrition/review/', AssessmentSessionViewSet.as_view({'post': 'review_nutrition'}), name='assessment-nutrition-review'),
    path('assessments/<uuid:pk>/nutrition/lifecycle/', AssessmentSessionViewSet.as_view({'post': 'nutrition_lifecycle'}), name='assessment-nutrition-lifecycle'),
    path('assessments/<uuid:pk>/sales-outcome/', AssessmentSessionViewSet.as_view({'post': 'sales_outcome'}), name='assessment-sales-outcome'),
    path('assessments/<uuid:pk>/commitment/generate/', AssessmentSessionViewSet.as_view({'post': 'generate_commitment'}), name='assessment-commitment-generate'),
    path('assessments/<uuid:pk>/commitment/review/', AssessmentSessionViewSet.as_view({'post': 'review_commitment'}), name='assessment-commitment-review'),
    path('assessments/<uuid:pk>/commitment/event/', AssessmentSessionViewSet.as_view({'post': 'commitment_event'}), name='assessment-commitment-event'),
    path('assessments/<uuid:pk>/recommendations/', AssessmentSessionViewSet.as_view({'get': 'recommendations'}), name='assessment-recommendations'),
    path('assessments/<uuid:pk>/select-package/', AssessmentSessionViewSet.as_view({'post': 'select_package'}), name='assessment-select-package'),
    path('assessments/<uuid:pk>/approve-and-send/', AssessmentSessionViewSet.as_view({'post': 'approve_and_send'}), name='assessment-approve'),
    path('assessments/pair/', StudioScreenPairingView.as_view(), name='assessment-pair'),

    # Vobiz & Sales CRM Telephony Routes
    path('telephony/inbound/', views_telephony.VobizInboundWebhookView.as_view(), name='telephony-inbound'),
    path('telephony/dial-fallback/', views_telephony.VobizInboundFallbackWebhookView.as_view(), name='telephony-dial-fallback'),
    path('telephony/dial-events/', views_telephony_dial_events.VobizDialEventView.as_view(), name='telephony-dial-events'),
    path('telephony/hangup/', views_telephony.VobizHangupWebhookView.as_view(), name='telephony-hangup'),
    path('telephony/recording/', views_telephony.VobizRecordingWebhookView.as_view(), name='telephony-recording'),
    path('telephony/agent-answer-bridge/', views_telephony.AgentAnswerBridgeXmlView.as_view(), name='telephony-agent-answer-bridge'),
    path('crm/telephony/click-to-call/', views_telephony.ClickToCallView.as_view(), name='crm-telephony-click-to-call'),
    path('crm/telephony/disposition/', views_telephony.CallDispositionView.as_view(), name='crm-telephony-disposition'),
    path('crm/telephony/events/', views_telephony.TelephonyEventsSseView.as_view(), name='crm-telephony-events'),
    path('crm/telephony/missed-calls/', views_telephony.MissedCallsQueueView.as_view(), name='crm-telephony-missed-calls'),
    path('crm/telephony/presence/', views_telephony.AgentPresenceView.as_view(), name='crm-telephony-presence'),
    path('crm/telephony/active/', views_telephony.ActiveInboundCallPollView.as_view(), name='crm-telephony-active'),
    path('crm/telephony/recordings/<uuid:session_id>/stream/', views_telephony.CallRecordingStreamView.as_view(), name='crm-telephony-recording-stream'),
    path('crm/telephony/webrtc-credentials/', views_telephony.AgentWebRTCCredentialsView.as_view(), name='crm-telephony-webrtc-credentials'),
    path('crm/telephony/config/', views_telephony.TelephonyConfigView.as_view(), name='crm-telephony-config'),
    path('crm/telephony/analytics/', views_telephony.TelephonyAnalyticsView.as_view(), name='crm-telephony-analytics'),
    path('crm/telephony/export/', views_telephony.TelephonyExportView.as_view(), name='crm-telephony-export'),

    # 1-Tap Public WhatsApp Action Endpoints (Confirm, Reschedule, Pass)
    path('trials/public/confirm/<str:token>/', views_public_trial.PublicTrialConfirmationView.as_view(), name='trial-public-confirm'),
    path('trials/public/confirm/<str:token>', views_public_trial.PublicTrialConfirmationView.as_view(), name='trial-public-confirm-noslash'),
    path('trials/public/reschedule/<str:token>/', views_public_trial.PublicTrialRescheduleView.as_view(), name='trial-public-reschedule'),
    path('trials/public/reschedule/<str:token>', views_public_trial.PublicTrialRescheduleView.as_view(), name='trial-public-reschedule-noslash'),
    path('trials/public/pass/<str:token>/', views_public_trial.PublicTrialPassView.as_view(), name='trial-public-pass'),
    path('trials/public/pass/<str:token>', views_public_trial.PublicTrialPassView.as_view(), name='trial-public-pass-noslash'),

    # POS Card Machine Routes
    path('pos/terminals/', views_pos.BranchPOSTerminalsView.as_view(), name='pos-branch-terminals'),
    path('pos/initiate/', views_pos.InitiatePOSPaymentView.as_view(), name='pos-initiate-payment'),
    path('pos/status/<str:external_ref_id>/', views_pos.POSPaymentStatusView.as_view(), name='pos-payment-status'),
    path('pos/cancel/<str:external_ref_id>/', views_pos.CancelPOSPaymentView.as_view(), name='pos-cancel-payment'),

    # Unified Quotation Engine
    path('pricing/quote/', views_mobile.MobilePricingQuoteView.as_view(), name='tenant-pricing-quote'),

    path('invoice/order/<uuid:order_id>/', WebOrderInvoiceView.as_view(), name='web-order-invoice'),
    path('invoice/<uuid:invoice_id>/', WebInvoiceRenderView.as_view(), name='web-invoice-render'),
    path('', include(router.urls)),
]
