"""
Regression tests for AgentWebRTCCredentialsView RBAC alignment with frontend canAccessTelephony().
"""

from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.tenant_core.views_telephony import AgentWebRTCCredentialsView


class AgentWebRTCCredentialsRBACTests(SimpleTestCase):
    """Ensure telephony, AI-calling, and CRM lead permissions all grant WebRTC credentials."""

    def setUp(self):
        self.factory = APIRequestFactory()
        self.view = AgentWebRTCCredentialsView.as_view()
        self.user = SimpleNamespace(
            id='11111111-1111-1111-1111-111111111111',
            pk='11111111-1111-1111-1111-111111111111',
            email='sairaj@gmail.com',
            is_authenticated=True,
            is_superuser=False,
            is_staff=False,
        )

    def _call_view(self):
        request = self.factory.get('/api/v1/tenant/crm/telephony/webrtc-credentials/')
        force_authenticate(request, user=self.user)
        return self.view(request)

    @patch('apps.tenant_core.views_telephony.TelephonyConfigService.get_agent_webrtc_credentials')
    @patch('apps.tenant_core.views_telephony.resolve_telephony_tenant_context')
    @patch('apps.tenant_core.rbac_engine.RBACAuthorizationEngine.evaluate')
    def test_telephony_access_without_leads_view_is_allowed(self, mock_eval, mock_ctx, mock_get_creds):
        mock_ctx.return_value.__enter__.return_value = None
        mock_ctx.return_value.__exit__.return_value = False
        mock_get_creds.return_value = {'username': 'crm123', 'is_registered_endpoint': True}

        def eval_side_effect(*, required_permission=None, **kwargs):
            if required_permission == 'crm.telephony.access':
                return True, 'Access granted.', 'ALL_CHECKS_PASSED'
            return False, 'Denied', 'CHECK_10_PERMISSION_DENIED'

        mock_eval.side_effect = eval_side_effect

        response = self._call_view()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['username'], 'crm123')

    @patch('apps.tenant_core.views_telephony.TelephonyConfigService.get_agent_webrtc_credentials')
    @patch('apps.tenant_core.views_telephony.resolve_telephony_tenant_context')
    @patch('apps.tenant_core.rbac_engine.RBACAuthorizationEngine.evaluate')
    def test_ai_calling_view_without_leads_view_is_allowed(self, mock_eval, mock_ctx, mock_get_creds):
        mock_ctx.return_value.__enter__.return_value = None
        mock_ctx.return_value.__exit__.return_value = False
        mock_get_creds.return_value = {'username': 'crm456', 'is_registered_endpoint': True}

        def eval_side_effect(*, required_permission=None, **kwargs):
            if required_permission == 'crm.ai-calling.view':
                return True, 'Access granted.', 'ALL_CHECKS_PASSED'
            return False, 'Denied', 'CHECK_10_PERMISSION_DENIED'

        mock_eval.side_effect = eval_side_effect

        response = self._call_view()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['username'], 'crm456')

    @patch('apps.tenant_core.rbac_engine.RBACAuthorizationEngine.evaluate')
    def test_user_without_any_telephony_or_crm_permission_is_denied(self, mock_eval):
        mock_eval.return_value = (False, 'Permission denied', 'CHECK_10_PERMISSION_DENIED')

        response = self._call_view()
        self.assertEqual(response.status_code, 403)
        self.assertIn('error', response.data)


class VobizCreateEndpointAliasTests(SimpleTestCase):
    """Ensure VobizVoiceAdapter.create_endpoint enforces Vobiz's 50-char alias limit."""

    @patch('apps.tenant_core.communication.adapters.voice_vobiz.VobizVoiceAdapter._api_request')
    def test_long_alias_is_truncated_to_50_chars(self, mock_api):
        from apps.tenant_core.communication.adapters.voice_vobiz import VobizVoiceAdapter

        mock_api.return_value = {'ok': True, 'data': {'username': 'crme9ca9c02fab7'}}
        adapter = VobizVoiceAdapter(configuration={'auth_id': 'id', 'auth_token': 'tok'})
        long_alias = 'Hybrid Trainer (hybrid.trainer.test@sweatfitwellness.com)'
        self.assertGreater(len(long_alias), 50)

        res = adapter.create_endpoint(username='crme9ca9c02fab7', password='secret', alias=long_alias)
        self.assertTrue(res['ok'])
        sent_payload = mock_api.call_args.kwargs['payload']
        self.assertLessEqual(len(sent_payload['alias']), 50)
        self.assertEqual(sent_payload['alias'], long_alias[:50])

    @patch('apps.tenant_core.communication.adapters.voice_vobiz.VobizVoiceAdapter._api_request')
    def test_whitespace_only_alias_is_omitted(self, mock_api):
        from apps.tenant_core.communication.adapters.voice_vobiz import VobizVoiceAdapter

        mock_api.return_value = {'ok': True, 'data': {'username': 'crm123'}}
        adapter = VobizVoiceAdapter(configuration={'auth_id': 'id', 'auth_token': 'tok'})

        adapter.create_endpoint(username='crm123', password='secret', alias='   ')
        sent_payload = mock_api.call_args.kwargs['payload']
        self.assertNotIn('alias', sent_payload)
