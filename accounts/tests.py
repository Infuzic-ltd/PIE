import json
from unittest import mock

from django.test import TestCase, override_settings

from .models import Notification, Property, User, WhatsAppFailure, WhatsAppMessage
from .whatsapp import notify_new_listing


def fake_instantconvo(calls, fail_send=False):
    """Stand-in for requests.post: records each call and answers like InstantConvo."""
    def post(url, json=None, data=None, headers=None, timeout=None):
        calls.append((url, json if json is not None else data, headers))
        r = mock.Mock(status_code=200, text='{}')
        if fail_send and '/send/' in url:
            import requests
            r.status_code, r.text = 500, 'boom'
            r.raise_for_status.side_effect = requests.HTTPError('500 boom', response=r)
        if url.endswith('/contacts'):
            r.json.return_value = {'success': True, 'data': {'id': json['phone'].lstrip('+')}}
        else:
            r.json.return_value = {'success': True}
        return r
    return post


@override_settings(WHATSAPP_API_TOKEN='tok', WHATSAPP_WEBHOOK_KEY='hook')
@mock.patch('accounts.whatsapp.time.sleep', lambda s: None)
class WhatsAppNewListingTests(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user(username='a', email='a@x.pk', password='x', phone='0312-2211828', first_name='Ahmed', last_name='Raza')
        User.objects.create_user(username='b', email='b@x.pk', password='x')  # no phone -> skipped
        User.objects.create_user(username='c', email='c@x.pk', password='x', phone='03001234567',
                                 role=User.ROLE_AFFILIATE, affiliate_status=User.AFFILIATE_STATUS_APPROVED)
        self.prop = Property.objects.create(title='3-Bed Apartment, DHA Phase 6', price=12_000_000, area_size=10,
                                            city='Karachi', location='DHA', created_by=self.agent, show_to_affiliates=False)

    def test_three_step_send_and_failure_callback(self):
        calls = []
        with mock.patch('accounts.whatsapp.requests.post', side_effect=fake_instantconvo(calls)):
            notify_new_listing(self.prop)

        msg = WhatsAppMessage.objects.get()  # affiliate excluded: property not shared with affiliates
        (u1, contact, h1), (u2, custom, _), (u3, _, _) = calls
        self.assertEqual(u1, 'https://chat.theinstantconvo.com/api/contacts')
        self.assertEqual(h1, {'X-ACCESS-TOKEN': 'tok'})
        self.assertEqual(contact['phone'], '+923122211828')
        values = {a['field_name']: a['value'] for a in contact['actions']}
        self.assertEqual(values, {
            'tpl_property_ref': self.prop.property_id, 'tpl_property_summary': '3-Bed Apartment, DHA Phase 6 — PKR 1.20 Cr',
            'tpl_listed_by': 'Ahmed Raza', 'tpl_event_time': values['tpl_event_time'], 'tpl_property_id_path': f'{self.prop.pk}/',
        })
        self.assertEqual(u2, 'https://chat.theinstantconvo.com/api/contacts/923122211828/custom_fields/216066')
        self.assertEqual(custom, {'value': str(msg.message_id)})
        self.assertEqual(u3, 'https://chat.theinstantconvo.com/api/contacts/923122211828/send/1788774002369')

        # InstantConvo echoes custom field 216066 under its own key name; key accepted via ?key= too
        payload = json.dumps({'custom_field': str(msg.message_id), 'error': 'undeliverable'})
        self.assertEqual(self.client.post('/api/whatsapp/failed/', payload, content_type='application/json',
                                          HTTP_X_API_KEY='wrong').status_code, 401)
        for _ in range(2):  # repeated callback must not double-notify
            r = self.client.post('/api/whatsapp/failed/?key=hook', payload, content_type='application/json')
            self.assertEqual(r.status_code, 200)
        msg.refresh_from_db()
        self.assertEqual((msg.status, msg.error), (WhatsAppMessage.STATUS_FAILED, 'undeliverable'))
        self.assertEqual(Notification.objects.filter(recipient=self.agent).count(), 1)
        self.assertEqual(WhatsAppFailure.objects.filter(whatsapp_message=msg, source=WhatsAppFailure.SOURCE_CALLBACK).count(), 2)

    def test_send_error_marks_failed_and_notifies(self):
        with mock.patch('accounts.whatsapp.requests.post', side_effect=fake_instantconvo([], fail_send=True)):
            notify_new_listing(self.prop)
        msg = WhatsAppMessage.objects.get()
        self.assertEqual(msg.status, WhatsAppMessage.STATUS_FAILED)
        self.assertEqual(WhatsAppFailure.objects.get().payload, {'status_code': 500, 'body': 'boom'})
        self.assertEqual(Notification.objects.filter(recipient=self.agent).count(), 1)

    def test_price_and_status_edits_send_their_templates(self):
        self.client.force_login(self.agent)
        with mock.patch('accounts.whatsapp.requests.post', side_effect=fake_instantconvo([])):
            self.client.post(f'/crm/properties/{self.prop.pk}/set-status/', {'status': Property.STATUS_SOLD})
        self.assertEqual(list(WhatsAppMessage.objects.values_list('template_name', flat=True)), ['property_status_change'])

    def test_recommendation_button_and_failure_line(self):
        from .models import Lead
        lead = Lead.objects.create(full_name='Sana Malik', phone='03331234567', assigned_to=self.agent, created_by=self.agent)
        self.client.force_login(self.agent)
        with mock.patch('accounts.whatsapp.requests.post', side_effect=fake_instantconvo(calls := [])):
            r = self.client.post(f'/crm/leads/{lead.pk}/whatsapp/recommend/{self.prop.pk}/')
        body = r.json()
        self.assertEqual((body['ok'], body['status']), (True, 'sent'))
        self.assertEqual(calls[0][1]['phone'], '+923331234567')
        status_url = f'/crm/whatsapp/messages/{body["message_id"]}/'
        self.assertEqual(self.client.get(status_url).json()['status'], 'sent')

        self.client.post('/api/whatsapp/failed/', json.dumps({'message_id': body['message_id']}),
                         content_type='application/json', HTTP_X_API_KEY='hook')
        self.assertEqual(self.client.get(status_url).json()['status'], 'failed')
        # client message failed -> the agent who sent it is told
        self.assertTrue(Notification.objects.filter(recipient=self.agent, title__startswith='WhatsApp not delivered').exists())
        page = self.client.get(f'/crm/leads/{lead.pk}/')
        self.assertContains(page, 'Last send not delivered')
        self.assertContains(page, 'id="shareModalSendApi"')

    def test_webhook_errors_return_json(self):
        post = lambda body: self.client.post('/api/whatsapp/failed/', body, content_type='application/json', HTTP_X_API_KEY='hook')
        self.assertEqual(post('[1, 2]').status_code, 400)
        self.assertEqual(post('{"message_id": "not-a-uuid"}').status_code, 400)
        ok_id = '{"message_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7"}'
        self.assertEqual(post(ok_id).status_code, 404)
        self.assertTrue(WhatsAppFailure.objects.filter(whatsapp_message=None, message_id='7c9e6679-7425-40de-944b-e07fc1f90ae7').exists())
        from django.db import ProgrammingError
        with mock.patch('accounts.whatsapp.WhatsAppMessage.objects.select_related', side_effect=ProgrammingError('no table')):
            r = post(ok_id)
        self.assertEqual(r.status_code, 503)
        self.assertIn('error', r.json())


class TeamWebsiteProfileTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username='adm', email='adm@x.pk', password='x', role=User.ROLE_ADMIN, first_name='Sara', last_name='Admin')
        self.agent = User.objects.create_user(username='ag', email='ag@x.pk', password='x', first_name='Ahmed', last_name='Raza')

    def test_slug_from_name_unique_and_follows_rename(self):
        twin = User.objects.create_user(username='ag2', email='ag2@x.pk', password='x', first_name='Ahmed', last_name='Raza')
        self.assertEqual((self.agent.slug, twin.slug), ('ahmed-raza', 'ahmed-raza-2'))
        self.agent.last_name = 'Khan'
        self.agent.save()
        self.assertEqual(self.agent.slug, 'ahmed-khan')
        twin.save()  # unchanged name keeps its slug
        self.assertEqual(twin.slug, 'ahmed-raza-2')

    def test_publish_toggle_controls_homepage_and_profile(self):
        url = '/team/ahmed-raza/'
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertNotContains(self.client.get('/'), url)

        self.client.force_login(self.admin)
        self.client.post(f'/crm/team/{self.agent.pk}/toggle-website/')
        self.agent.refresh_from_db()
        self.assertTrue(self.agent.show_on_website)

        self.assertContains(self.client.get('/'), url)
        r = self.client.get(url)
        self.assertContains(r, 'Ahmed Raza')

        self.client.post(f'/crm/team/{self.agent.pk}/toggle-website/')
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_toggle_is_admin_only(self):
        self.client.force_login(self.agent)
        self.client.post(f'/crm/team/{self.agent.pk}/toggle-website/')
        self.agent.refresh_from_db()
        self.assertFalse(self.agent.show_on_website)


@override_settings(LEAD_API_KEY='lk')
class LeadApiAgentPhoneTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user(username='m', email='m@x.pk', password='x', role=User.ROLE_MANAGER, phone='+92 3008929319')
        self.agent = User.objects.create_user(username='a', email='a@x.pk', password='x', role=User.ROLE_AGENT, phone='')

    def post(self, agent_phone):
        return self.client.post('/api/leads/create/', json.dumps({'full_name': 'Ali', 'phone': '03211234567', 'agent_phone': agent_phone}),
                                content_type='application/json', HTTP_X_API_KEY='lk')

    def test_any_format_matches_manager(self):
        for fmt in ('0300 8929319', '+92 300 8929319', '0092-300-8929319', '3008929319'):
            r = self.post(fmt)
            self.assertEqual(r.status_code, 201, fmt)
            self.assertEqual(r.json()['assigned_agent']['assignment'], 'explicit', fmt)
            self.assertNotIn('warning', r.json())

    def test_unknown_number_still_creates_lead_and_auto_assigns(self):
        for fmt in ('0316 5939101', '12'):
            r = self.post(fmt)
            self.assertEqual(r.status_code, 201, fmt)
            body = r.json()
            self.assertEqual(body['assigned_agent']['assignment'], 'auto')
            self.assertIn(body['assigned_agent']['name'], {self.agent.get_full_name(), self.manager.get_full_name()})
            self.assertIn('warning', body)


@override_settings(LEAD_API_KEY='lk')
class LeadApiNeverLosesLeadTests(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user(username='a', email='a@x.pk', password='x', role=User.ROLE_AGENT)

    def send(self, body, content_type='application/json'):
        r = self.client.post('/api/leads/create/', body, content_type=content_type, HTTP_X_API_KEY='lk')
        self.assertEqual(r.status_code, 201, r.content)
        from .models import Lead
        return r.json(), Lead.objects.get(pk=r.json()['id'])

    def test_unknown_source_becomes_chatbot(self):
        body, lead = self.send(json.dumps({'full_name': 'Ali', 'phone': '0321', 'source': 'chat bot widget', 'lead_type': 'buyerr'}))
        self.assertEqual((lead.source, lead.lead_type, lead.assigned_to), ('chatbot', 'buyer', self.agent))
        self.assertIn('chatbot', body['warning'])

    def test_assigned_api_lead_is_marked_assigned(self):
        body, lead = self.send(json.dumps({'full_name': 'Ali', 'phone': '03211234567'}))
        self.assertEqual((lead.assigned_to, lead.status, body['status']), (self.agent, 'assigned', 'assigned'))

    def test_missing_name_and_phone_still_saved(self):
        body, lead = self.send(json.dumps({'email': 'x@y.pk'}))
        self.assertEqual((lead.full_name, lead.phone, lead.email), ('Unknown', '', 'x@y.pk'))

    def test_invalid_json_kept_in_notes(self):
        body, lead = self.send('name=Ali; phone=0300 {broken', content_type='application/json')
        self.assertIn('phone=0300', lead.notes)

    def test_json_without_json_content_type(self):
        body, lead = self.send(json.dumps({'full_name': 'Sana', 'phone': '0333'}), content_type='text/plain')
        self.assertEqual((lead.full_name, lead.phone), ('Sana', '0333'))

    def test_out_of_range_budget_ignored(self):
        body, lead = self.send(json.dumps({'full_name': 'Big', 'phone': '0300', 'budget_min': '1' + '0' * 30, 'budget_max': 'NaN'}))
        self.assertEqual((lead.budget_min, lead.budget_max), (None, None))

    def test_failed_save_falls_back_to_minimal_lead(self):
        from .models import Lead
        real_save, calls = Lead.save, []
        def flaky_save(obj, *a, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise ValueError('db rejected a field')
            return real_save(obj, *a, **kw)
        with mock.patch.object(Lead, 'save', flaky_save):
            body, lead = self.send(json.dumps({'full_name': 'Ali', 'phone': '0300', 'area_preferences': 'DHA'}))
        self.assertEqual((lead.full_name, lead.phone), ('Ali', '0300'))
        self.assertIn('area_preferences', lead.notes)
        self.assertIn('original payload', body['warning'])

    def test_notification_failure_does_not_lose_lead(self):
        with mock.patch('accounts.views.notify_user', side_effect=RuntimeError('push down')):
            body, lead = self.send(json.dumps({'full_name': 'Ali', 'phone': '0300'}))
        self.assertEqual(lead.full_name, 'Ali')

    def test_wrong_key_still_refused(self):
        r = self.client.post('/api/leads/create/', '{}', content_type='application/json', HTTP_X_API_KEY='nope')
        self.assertEqual(r.status_code, 401)


class WhatsAppRecommendFiveTests(TestCase):
    @override_settings(WHATSAPP_API_TOKEN='tok')
    @mock.patch('accounts.whatsapp.time.sleep', lambda s: None)
    def test_five_properties_sent_as_five_messages(self):
        from .models import Lead
        agent = User.objects.create_user(username='a', email='a@x.pk', password='x', phone='03122211828', first_name='Ahmed')
        lead = Lead.objects.create(full_name='Sana Malik', phone='03331234567', assigned_to=agent, created_by=agent)
        props = [Property.objects.create(title=f'House {i}', price=10_000_000 + i, area_size=5, city='Karachi',
                                         location='Naya Nazimabad', created_by=agent) for i in range(5)]
        self.client.force_login(agent)
        calls = []
        with mock.patch('accounts.whatsapp.requests.post', side_effect=fake_instantconvo(calls)):
            for p in props:  # the dialog sends them one request at a time
                self.assertEqual(self.client.post(f'/crm/leads/{lead.pk}/whatsapp/recommend/{p.pk}/').json()['status'], 'sent')
        msgs = WhatsAppMessage.objects.filter(lead=lead, template_name='property_recommendation')
        self.assertEqual(sorted(msgs.values_list('property_id', flat=True)), sorted(p.pk for p in props))
        paths = [{a['field_name']: a['value'] for a in body['actions']}['tpl_property_id_path']
                 for url, body, _ in calls if url.endswith('/contacts')]
        self.assertEqual(paths, [f'{p.pk}/' for p in props])
        self.assertEqual(len([u for u, _, _ in calls if '/send/1788774297339' in u]), 5)


@override_settings(WHATSAPP_API_TOKEN='tok')
@mock.patch('accounts.whatsapp.time.sleep', lambda s: None)
class WhatsAppLeadTriggerTests(TestCase):
    def test_milestone_to_client_and_deal_lost_to_agent_and_admins(self):
        from .models import Lead
        from .whatsapp import on_lead_status_changed
        agent = User.objects.create_user(username='a', email='a@x.pk', password='x', phone='03122211828')
        admin = User.objects.create_user(username='ad', email='ad@x.pk', password='x', phone='03001112223', role=User.ROLE_ADMIN)
        lead = Lead.objects.create(full_name='Sana Malik', phone='03331234567', assigned_to=agent, status=Lead.STATUS_BOOKING_CONFIRMED)
        calls = []
        with mock.patch('accounts.whatsapp.requests.post', side_effect=fake_instantconvo(calls)):
            on_lead_status_changed(lead, Lead.STATUS_NEGOTIATION)
            lead.status, lead.lost_reason = Lead.STATUS_DEAL_LOST, 'Budget'
            on_lead_status_changed(lead, Lead.STATUS_BOOKING_CONFIRMED)
        sent = sorted(WhatsAppMessage.objects.values_list('template_name', 'phone'))
        self.assertEqual(sent, [('client_milestone_alert', '923331234567'), ('customer_feeback', '923331234567'),
                                ('fyi_internal_alert', '923001112223'), ('fyi_internal_alert', '923122211828')])
        milestone = {a['field_name']: a['value'] for a in calls[0][1]['actions']}
        self.assertEqual(milestone['tpl_milestone_text'], 'Your booking for your property has been confirmed.')


class LeadPropertySearchTests(TestCase):
    def test_search_any_active_property_with_last_send(self):
        from .models import Lead
        agent = User.objects.create_user(username='a', email='a@x.pk', password='x', phone='03122211828')
        lead = Lead.objects.create(full_name='Sana', phone='03331234567', assigned_to=agent, created_by=agent)
        dha = Property.objects.create(title='Villa DHA', price=1, area_size=1, city='Karachi', location='DHA', created_by=agent)
        Property.objects.create(title='Flat Clifton', price=1, area_size=1, city='Karachi', location='Clifton', created_by=agent)
        Property.objects.create(title='Sold DHA', price=1, area_size=1, city='Karachi', location='DHA', status=Property.STATUS_SOLD, created_by=agent)
        WhatsAppMessage.objects.create(lead=lead, property=dha, phone='923331234567', template_name='property_recommendation',
                                       status=WhatsAppMessage.STATUS_FAILED, error='undeliverable')
        self.client.force_login(agent)
        url = f'/crm/leads/{lead.pk}/properties/search/'
        res = self.client.get(url, {'q': 'dha'}).json()['results']
        self.assertEqual([r['title'] for r in res], ['Villa DHA'])  # sold excluded
        self.assertEqual((res[0]['last_status'], res[0]['last_error']), ('failed', 'undeliverable'))
        self.assertEqual(res[0]['send_url'], f'/crm/leads/{lead.pk}/whatsapp/recommend/{dha.pk}/')
        self.assertEqual([r['title'] for r in self.client.get(url, {'q': dha.property_id}).json()['results']], ['Villa DHA'])
        self.assertEqual(len(self.client.get(url).json()['results']), 2)
        self.assertContains(self.client.get(f'/crm/leads/{lead.pk}/'), 'id="openAllPropsBtn"')


class HomepageTeamExpandTests(TestCase):
    def test_four_cards_shown_rest_behind_toggle(self):
        for i in range(6):
            User.objects.create_user(username=f'u{i}', email=f'u{i}@x.pk', password='x', first_name=f'Agent{i}', show_on_website=True)
        page = self.client.get('/').content.decode()
        self.assertEqual(page.count('agent-card agent-extra'), 2)
        self.assertIn('View all 6 specialists', page)
        User.objects.filter(username__in=['u4', 'u5']).update(show_on_website=False)
        self.assertNotIn('id="agentsToggle"', self.client.get('/').content.decode())


@override_settings(LEAD_API_KEY='lk')
class AssignLeadsToggleTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username='ad', email='ad@x.pk', password='x', role=User.ROLE_ADMIN,
                                              can_receive_leads=False)
        self.on = User.objects.create_user(username='on', email='on@x.pk', password='x', role=User.ROLE_AGENT)
        self.off = User.objects.create_user(username='off', email='off@x.pk', password='x', role=User.ROLE_AGENT,
                                            phone='03008929319', can_receive_leads=False)

    def test_agents_default_on(self):
        self.assertTrue(self.on.can_receive_leads)

    def test_auto_assign_and_api_skip_disabled_agent(self):
        from .views import _auto_assign_agent
        self.on.assigned_leads.model.objects.create(full_name='x', phone='1', assigned_to=self.on)
        self.assertEqual(_auto_assign_agent(), self.on)  # 'off' has fewer leads but is excluded
        r = self.client.post('/api/leads/create/', json.dumps({'full_name': 'Ali', 'phone': '0321', 'agent_phone': '03008929319'}),
                             content_type='application/json', HTTP_X_API_KEY='lk')
        self.assertEqual(r.json()['assigned_agent']['assignment'], 'auto')
        self.assertEqual(r.json()['assigned_agent']['name'], self.on.get_full_name())

    def test_auto_assign_ignores_role_and_follows_checkbox(self):
        from .views import _auto_assign_agent
        self.on.assigned_leads.model.objects.create(full_name='x', phone='1', assigned_to=self.on)
        manager = User.objects.create_user(username='m', email='m@x.pk', password='x', role=User.ROLE_MANAGER)
        self.assertEqual(_auto_assign_agent(), manager)

    def test_newcomer_joins_rotation_without_catching_up(self):
        from .views import _auto_assign_agent
        from .models import Lead
        for _ in range(5):  # veteran with a big backlog of past leads
            Lead.objects.create(full_name='x', phone='1', assigned_to=self.on)
        new = User.objects.create_user(username='n', email='n@x.pk', password='x', role=User.ROLE_MANAGER)
        picks = []
        for _ in range(4):
            agent = _auto_assign_agent()
            picks.append(agent)
            Lead.objects.create(full_name='y', phone='2', assigned_to=agent)
        self.assertEqual(picks, [new, self.on, new, self.on])

    def test_unapproved_affiliate_gets_no_auto_leads(self):
        from .views import _auto_assign_agent
        self.on.assigned_leads.model.objects.create(full_name='x', phone='1', assigned_to=self.on)
        aff = User.objects.create_user(username='f', email='f@x.pk', password='x', role=User.ROLE_AFFILIATE,
                                       affiliate_status=User.AFFILIATE_STATUS_PENDING)
        self.assertEqual(_auto_assign_agent(), self.on)
        aff.affiliate_status = User.AFFILIATE_STATUS_APPROVED
        aff.save()
        self.assertEqual(_auto_assign_agent(), aff)

    def test_team_form_validates_and_normalizes_phone(self):
        self.client.force_login(self.admin)
        data = {'first_name': 'A', 'last_name': 'B', 'email': 'on@x.pk', 'role': 'agent',
                'assigned_role': '', 'is_active': 'True', 'badge': '', 'can_receive_leads': 'on'}
        url = f'/crm/team/{self.on.pk}/edit/'
        for bad in ('+92311002884', '0311 00288', '04211234567', 'abc'):
            r = self.client.post(url, {**data, 'phone': bad})
            self.assertContains(r, 'valid Pakistani mobile number', msg_prefix=bad)
        r = self.client.post(url, {**data, 'phone': '+92 300 892-9319'})  # same as self.off
        self.assertContains(r, 'already used by')
        for good in ('0311 0028840', '+92 311 0028840', '00923110028840', '923110028840'):
            self.client.post(url, {**data, 'phone': good})
            self.on.refresh_from_db()
            self.assertEqual(self.on.phone, '+923110028840', good)
        self.client.post(url, {**data, 'phone': '03110028840'})  # re-saving own number isn't a clash
        self.on.refresh_from_db()
        self.assertEqual(self.on.phone, '+923110028840')

    def test_lead_form_hides_disabled_agent_but_keeps_current_assignee(self):
        from .forms import LeadForm
        from .models import Lead
        self.assertNotIn(self.off, LeadForm(user=self.admin).fields['assigned_to'].queryset)
        lead = Lead.objects.create(full_name='x', phone='1', assigned_to=self.off)
        self.assertIn(self.off, LeadForm(instance=lead, user=self.admin).fields['assigned_to'].queryset)

    def test_team_form_toggles_flag(self):
        self.client.force_login(self.admin)
        data = {'first_name': 'A', 'last_name': 'B', 'email': 'on@x.pk', 'phone': '', 'role': 'agent',
                'assigned_role': '', 'is_active': 'True', 'badge': ''}
        self.client.post(f'/crm/team/{self.on.pk}/edit/', data)
        self.on.refresh_from_db()
        self.assertFalse(self.on.can_receive_leads)


class CustomerFeedbackTests(TestCase):
    def setUp(self):
        from .models import Lead, SiteSettings
        self.admin = User.objects.create_user(username='ad', email='ad@x.pk', password='x', role=User.ROLE_ADMIN)
        self.agent = User.objects.create_user(username='a', email='a@x.pk', password='x', first_name='Ahmed', last_name='Raza')
        self.lead = Lead.objects.create(full_name='Sana Malik', phone='03331234567', assigned_to=self.agent, lead_type=Lead.TYPE_SELLER)
        s = SiteSettings.load()
        s.instagram_url = 'https://instagram.com/pieestate'
        s.save()

    def data(self, **kw):
        return {'name': 'Ali', 'rating': '4', 'recommend': 'yes', 'improve': 'Faster replies', **kw}

    def test_submit_notifies_admins_and_thanks_page_shows_socials(self):
        from .models import CustomerFeedback
        self.assertContains(self.client.get('/feedback/'), 'name="rating"')
        r = self.client.post('/feedback/', self.data())
        self.assertRedirects(r, '/feedback/?thanks=1')
        fb = CustomerFeedback.objects.get()
        self.assertEqual((fb.rating, fb.improve, fb.lead), (4, 'Faster replies', None))
        self.assertTrue(Notification.objects.filter(recipient=self.admin, title='New Customer Feedback').exists())
        self.assertContains(self.client.get('/feedback/?thanks=1'), 'https://instagram.com/pieestate')

    def test_rating_required_and_honeypot_blocks_bots(self):
        from .models import CustomerFeedback
        self.assertContains(self.client.post('/feedback/', self.data(rating='')), 'Please choose a star rating.')
        self.client.post('/feedback/', self.data(website='spam.example'))
        self.assertFalse(CustomerFeedback.objects.exists())

    def test_whatsapp_token_prefills_and_links_lead_and_agent(self):
        from .models import CustomerFeedback
        url = f'/feedback/?t={self.lead.feedback_token()}'
        page = self.client.get(url)
        self.assertContains(page, 'value="Sana Malik"')
        self.assertContains(page, 'value="selling" checked')
        self.client.post(url, self.data(name='Sana Malik'))
        fb = CustomerFeedback.objects.get()
        self.assertEqual((fb.lead, fb.agent), (self.lead, self.agent))  # agent isn't public, still recorded

    def test_tampered_token_is_ignored(self):
        self.assertNotContains(self.client.get(f'/feedback/?t={self.lead.pk}:bad'), 'Sana Malik')

    def test_crm_list_admin_only(self):
        from .models import CustomerFeedback
        CustomerFeedback.objects.create(name='Ali', rating=5, recommend='yes', liked='Honest advice')
        self.client.force_login(self.agent)
        self.assertEqual(self.client.get('/crm/feedback/').status_code, 403)
        self.client.force_login(self.admin)
        r = self.client.get('/crm/feedback/')
        self.assertContains(r, 'Honest advice')
        self.assertContains(r, '100%')

    def test_settings_saves_social_links(self):
        from .models import SiteSettings
        self.client.force_login(self.admin)
        self.client.post('/crm/settings/', {'facebook_url': ' https://facebook.com/pie ', 'instagram_url': ''})
        s = SiteSettings.load()
        self.assertEqual((s.facebook_url, s.instagram_url), ('https://facebook.com/pie', ''))


@override_settings(WHATSAPP_API_TOKEN='tok')
@mock.patch('accounts.whatsapp.time.sleep', lambda s: None)
class FeedbackRequestWhatsAppTests(TestCase):
    def setUp(self):
        from .models import Lead
        self.agent = User.objects.create_user(username='a', email='a@x.pk', password='x', phone='03122211828', first_name='Ahmed', last_name='Raza')
        self.lead = Lead.objects.create(full_name='Sana Malik', phone='03331234567', assigned_to=self.agent, status=Lead.STATUS_DEAL_CLOSED)

    def close_deal(self, old_status='possession_complete'):
        from .whatsapp import on_lead_status_changed
        calls = []
        with mock.patch('accounts.whatsapp.requests.post', side_effect=fake_instantconvo(calls)):
            on_lead_status_changed(self.lead, old_status)
        return calls

    def test_deal_closed_sends_feedback_link_to_lead_only(self):
        calls = self.close_deal()
        sent = sorted(WhatsAppMessage.objects.values_list('template_name', 'phone'))
        self.assertEqual(sent, [('customer_feeback', '923331234567')])  # no separate "deal closed" milestone
        fb = next({a['field_name']: a['value'] for a in body['actions']} for url, body, _ in calls
                  if url.endswith('/contacts') and any(a['field_name'] == 'pie_feedback' for a in body['actions']))
        self.assertEqual(fb, {'tpl_first_name': 'Sana', 'pie_feedback': f'?t={self.lead.feedback_token()}'})
        self.assertTrue(any(u.endswith('/send/1794054250802') for u, _, _ in calls))
        # The link in the message opens the form pre-filled for this lead
        self.assertContains(self.client.get('/feedback/' + fb['pie_feedback']), 'value="Sana Malik"')

    def test_deal_lost_sends_feedback_to_lead_and_alert_to_agent(self):
        from .models import Lead
        self.lead.status = Lead.STATUS_DEAL_LOST
        calls = self.close_deal(old_status=Lead.STATUS_NEGOTIATION)
        sent = sorted(WhatsAppMessage.objects.values_list('template_name', 'phone'))
        self.assertEqual(sent, [('customer_feeback', '923331234567'), ('fyi_internal_alert', '923122211828')])
        self.assertTrue(any(body and any(a['field_name'] == 'pie_feedback' and a['value'] == f'?t={self.lead.feedback_token()}'
                                         for a in body.get('actions', [])) for u, body, _ in calls if u.endswith('/contacts')))

    def test_other_statuses_do_not_send_feedback(self):
        from .models import Lead
        self.lead.status = Lead.STATUS_POSSESSION_COMPLETE
        self.close_deal(old_status=Lead.STATUS_DOCUMENTATION)
        self.assertTrue(WhatsAppMessage.objects.filter(template_name='client_milestone_alert').exists())
        self.assertFalse(WhatsAppMessage.objects.filter(template_name='customer_feeback').exists())


@override_settings(LEAD_LINKS_ENABLED=True)
class LeadLinkTests(TestCase):
    def setUp(self):
        from .models import Block
        self.agent = User.objects.create_user(username='a', email='a@x.pk', password='x', role=User.ROLE_AGENT,
                                              first_name='Bilal', last_name='Hameed', phone='+923110028840')
        self.other = User.objects.create_user(username='o', email='o@x.pk', password='x', role=User.ROLE_AGENT)
        Block.objects.create(name='DHA Phase 6')
        self.client.force_login(self.agent)
        self.client.post('/crm/leads/my-link/')
        self.link = self.agent.lead_link
        self.client.logout()

    def submit(self, **extra):
        data = {'full_name': 'Sana Malik', 'phone': '0333 1234567', 'lead_type': 'tenant', 'interested_in': ['apartment', 'bogus'],
                'areas': ['DHA Phase 6'], 'area_other': 'Clifton', 'budget': '50k-1l', 'timeline': 'now', 'via': 'tiktok', **extra}
        return self.client.post(f'/go/{self.link.code}/', data)

    def test_generate_once_and_keep(self):
        self.assertRegex(self.link.code, r'^bilal-[a-z2-9]{4}$')
        self.client.force_login(self.agent)
        self.client.post('/crm/leads/my-link/')
        from .models import LeadLink
        self.assertEqual(LeadLink.objects.filter(agent=self.agent).count(), 1)
        page = self.client.get('/crm/leads/my-link/').content.decode()
        self.assertIn(f'/go/{self.link.code}/', page)
        self.assertIn('?via=tiktok', page)

    def test_form_counts_each_browser_once(self):
        r = self.client.get(f'/go/{self.link.code}/?via=instagram')
        self.assertContains(r, "Hey, I'm Bilal!")
        self.assertContains(r, 'DHA Phase 6')
        self.client.get(f'/go/{self.link.code}/')
        self.link.refresh_from_db()
        self.assertEqual(self.link.visits, 1)

    def test_submission_creates_lead_for_link_owner(self):
        r = self.submit()
        self.assertEqual(r.status_code, 201, r.content)
        self.assertIn('wa.me/923110028840', r.json()['whatsapp_url'])
        lead = self.link.leads.get()
        self.assertEqual((lead.assigned_to, lead.status, lead.source, lead.link_platform, lead.phone),
                         (self.agent, 'assigned', 'agent_link', 'tiktok', '+923331234567'))
        self.assertEqual((lead.lead_type, lead.interested_in, lead.area_preferences), ('tenant', ['apartment'], 'DHA Phase 6, Clifton'))
        self.assertEqual((lead.budget_min, lead.budget_max, lead.other_requirements), (50_000, 100_000, 'Timeline: Right away'))
        from .models import Notification
        self.assertTrue(Notification.objects.filter(recipient=self.agent, title='New Lead from Your Link').exists())

    def test_resubmission_same_day_is_not_duplicated(self):
        self.submit()
        self.assertEqual(self.submit(phone='+92 333 1234567').status_code, 201)
        self.assertEqual(self.link.leads.count(), 1)

    def test_bad_phone_and_honeypot(self):
        r = self.submit(phone='12345')
        self.assertEqual(r.status_code, 400)
        self.assertIn('phone', r.json()['errors'])
        self.assertEqual(self.submit(company_website='spam.biz').status_code, 201)
        self.assertEqual(self.link.leads.count(), 0)
        self.submit(phone='+971 50 123 4567')
        self.assertEqual(self.link.leads.get().phone, '+971501234567')

    def test_agent_not_accepting_leads_falls_back_but_keeps_attribution(self):
        self.agent.can_receive_leads = False
        self.agent.save()
        self.submit()
        lead = self.link.leads.get()
        self.assertEqual(lead.assigned_to, self.other)
        self.assertIn('not accepting leads', lead.activities.first().description)

    def test_inactive_agent_link_still_collects_leads(self):
        self.agent.is_active = False
        self.agent.save()
        self.assertContains(self.client.get(f'/go/{self.link.code}/'), 'Hey there!')
        r = self.submit()
        self.assertNotIn('whatsapp_url', r.json())
        self.assertEqual(self.link.leads.get().assigned_to, self.other)

    def test_admin_sees_leaderboard_agent_does_not(self):
        self.submit()
        admin = User.objects.create_user(username='ad', email='ad@x.pk', password='x', role=User.ROLE_ADMIN)
        self.client.force_login(admin)
        self.assertContains(self.client.get('/crm/leads/my-link/'), 'Team lead links')
        self.client.force_login(self.agent)
        page = self.client.get('/crm/leads/my-link/')
        self.assertNotContains(page, 'Team lead links')
        self.assertContains(page, 'Sana Malik')


@override_settings(LEAD_LINKS_ENABLED=True)
class LeadLinkPermissionTests(TestCase):
    def setUp(self):
        from .models import LeadLink
        self.admin = User.objects.create_user(username='ad', email='ad@x.pk', password='x', role=User.ROLE_ADMIN,
                                              can_receive_leads=False)
        self.agent = User.objects.create_user(username='a', email='a@x.pk', password='x', role=User.ROLE_AGENT,
                                              first_name='Bilal', last_name='Hameed')
        self.other = User.objects.create_user(username='o', email='o@x.pk', password='x', role=User.ROLE_AGENT)
        self.link = LeadLink.for_agent(self.agent)

    def test_on_by_default_and_admin_can_turn_off(self):
        self.assertTrue(self.agent.can_use_lead_link)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get('/crm/team/add/'), 'name="can_use_lead_link" value="true" style="width:auto" checked')
        data = {'first_name': 'Bilal', 'last_name': 'Hameed', 'email': 'a@x.pk', 'phone': '', 'role': 'agent',
                'assigned_role': '', 'is_active': 'True', 'badge': '', 'can_receive_leads': 'true'}
        self.client.post(f'/crm/team/{self.agent.pk}/edit/', data)
        self.agent.refresh_from_db()
        self.assertFalse(self.agent.can_use_lead_link)
        self.assertTrue(self.agent.can_receive_leads)

    def test_disabled_member_cannot_open_or_generate(self):
        self.other.can_use_lead_link = False
        self.other.save()
        self.client.force_login(self.other)
        self.assertEqual(self.client.get('/crm/leads/my-link/').status_code, 403)
        self.assertEqual(self.client.post('/crm/leads/my-link/').status_code, 403)
        self.assertFalse(hasattr(User.objects.get(pk=self.other.pk), 'lead_link'))
        self.assertNotContains(self.client.get('/crm/leads/'), 'My Lead Link')

    def test_disabled_admin_still_sees_leaderboard_but_no_link(self):
        self.admin.can_use_lead_link = False
        self.admin.save()
        self.client.force_login(self.admin)
        self.client.post('/crm/leads/my-link/')
        page = self.client.get('/crm/leads/my-link/')
        self.assertContains(page, 'Lead Link is turned off for your account')
        self.assertContains(page, 'Team lead links')
        self.assertNotContains(page, 'Generate my link')
        self.assertFalse(hasattr(User.objects.get(pk=self.admin.pk), 'lead_link'))

    def test_shared_link_of_disabled_member_still_collects_leads_via_rotation(self):
        self.agent.can_use_lead_link = False
        self.agent.save()
        from .models import Lead
        Lead.objects.create(full_name='x', phone='1', assigned_to=self.agent)  # agent had a lead most recently
        page = self.client.get(f'/go/{self.link.code}/')
        self.assertContains(page, 'Hey there!')
        self.assertNotContains(page, 'Bilal')
        r = self.client.post(f'/go/{self.link.code}/', {'full_name': 'Sana', 'phone': '03331234567'})
        self.assertNotIn('whatsapp_url', r.json())
        lead = self.link.leads.get()
        self.assertEqual(lead.assigned_to, self.other)
        self.assertIn('no longer has lead links enabled', lead.activities.first().description)


class LeadLinksSwitchedOffTests(TestCase):
    """The feature is off unless LEAD_LINKS_ENABLED is set: no menu entry, no checkbox, no pages."""
    def setUp(self):
        from .models import LeadLink
        self.admin = User.objects.create_user(username='ad', email='ad@x.pk', password='x', role=User.ROLE_ADMIN)
        self.agent = User.objects.create_user(username='a', email='a@x.pk', password='x', role=User.ROLE_AGENT)
        self.link = LeadLink.for_agent(self.agent)

    def test_everything_is_hidden_and_closed(self):
        self.client.force_login(self.admin)
        self.assertNotContains(self.client.get('/crm/leads/'), 'My Lead Link')
        self.assertNotContains(self.client.get('/crm/team/add/'), 'can_use_lead_link')
        self.assertEqual(self.client.get('/crm/leads/my-link/').status_code, 404)
        self.assertEqual(self.client.post('/crm/leads/my-link/').status_code, 404)
        r = self.client.get(f'/go/{self.link.code}/')
        self.assertRedirects(r, '/', fetch_redirect_response=False)
        self.client.post(f'/go/{self.link.code}/', {'full_name': 'Sana', 'phone': '03331234567'})
        self.assertFalse(self.link.leads.exists())

    def test_saving_a_member_keeps_their_lead_link_setting(self):
        self.agent.can_use_lead_link = False
        self.agent.save()
        self.client.force_login(self.admin)
        data = {'first_name': 'A', 'last_name': 'B', 'email': 'a@x.pk', 'phone': '', 'role': 'agent',
                'assigned_role': '', 'is_active': 'True', 'badge': '', 'can_receive_leads': 'true'}
        self.client.post(f'/crm/team/{self.agent.pk}/edit/', data)
        self.agent.refresh_from_db()
        self.assertFalse(self.agent.can_use_lead_link)


class BrandingTests(TestCase):
    def test_logo_and_favicon_on_public_and_crm_pages(self):
        admin = User.objects.create_user(username='ad', email='ad@x.pk', password='x', role=User.ROLE_ADMIN)
        for url in ('/', '/about/', '/properties/', '/contact/', '/crm/login/'):
            page = self.client.get(url).content.decode()
            self.assertIn('/static/website/images/pie-logo', page, url)
            self.assertIn('favicon-32.png', page, url)
            self.assertNotIn('<span class="pie">PIE</span>', page, url)
        self.client.force_login(admin)
        self.assertContains(self.client.get('/crm/leads/'), 'pie-logo-light.svg')

    def test_logo_files_exist(self):
        from django.conf import settings
        for name in ('pie-logo.svg', 'pie-logo-light.svg', 'pie-logo.png', 'pie-logo-light.png', 'favicon-32.png', 'apple-touch-icon.png'):
            self.assertTrue((settings.BASE_DIR / 'static' / 'website' / 'images' / name).exists(), name)


class InstallAppTests(TestCase):
    def test_manifest_and_login_install_card(self):
        r = self.client.get('/crm/manifest.webmanifest')
        self.assertEqual(r['Content-Type'], 'application/manifest+json')
        m = r.json()
        self.assertEqual((m['start_url'], m['scope'], m['display']), ('/crm/', '/crm/', 'standalone'))
        self.assertIn('maskable', [i['purpose'] for i in m['icons']])
        page = self.client.get('/crm/login/')
        self.assertContains(page, 'rel="manifest" href="/crm/manifest.webmanifest"')
        self.assertContains(page, 'id="installBtn"')
        sw = self.client.get('/crm/sw.js').content.decode()
        self.assertIn("addEventListener('fetch'", sw)
        self.assertIn('pie-app-192.png', sw)

    def test_pending_affiliate_can_still_load_manifest(self):
        aff = User.objects.create_user(username='f', email='f@x.pk', password='x', role=User.ROLE_AFFILIATE,
                                       affiliate_status=User.AFFILIATE_STATUS_PENDING)
        self.client.force_login(aff)
        self.assertEqual(self.client.get('/crm/manifest.webmanifest').status_code, 200)
        self.assertEqual(self.client.get('/crm/sw.js').status_code, 200)
