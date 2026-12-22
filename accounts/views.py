import json
import logging
import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import quote
from functools import wraps
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import JsonResponse, HttpResponse, HttpResponseForbidden, Http404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.db import transaction
from django.db.models import Q, Sum, Count, Avg, Max, F
from django.core.paginator import Paginator
from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime, parse_date
import cloudinary.uploader
from pywebpush import webpush, WebPushException
from py_vapid import Vapid01
from .forms import (
    SignupForm, LoginForm, PropertyForm, CustomerForm, BlockForm, TeamMemberCreateForm, TeamMemberUpdateForm,
    RoleForm, LeadForm, LeadDocumentForm, AffiliateInviteForm, ChangePasswordForm, CustomerFeedbackForm,
    PK_MOBILE_RE,
)
from .models import Property, PropertyImage, PropertyDocument, PropertyActivity, PushSubscription, Notification, Role, User, Customer, Block, BlockRequiredDocument, Lead, LeadActivity, LeadDocument, LeadPayment, AgentTarget, PropertySubmission, PropertySubmissionImage, SiteSettings, WhatsAppMessage, CustomerFeedback, LeadLink
from . import payments as safepay_payments
from .emailer import send_html_email, EmailNotConfigured, EmailSendError
from .reports import build_dashboard_pdf
from .whatsapp import (
    _normalize_phone_digits, notify_new_listing, notify_price_change, notify_status_change,
    notify_listing_modified, notify_lead_assigned, notify_submission_received, notify_lead_figures,
    notify_visit_scheduled, notify_affiliate_approved, on_lead_status_changed, send_property_recommendation,
)
from django.template.loader import render_to_string

logger = logging.getLogger(__name__)


# ── Access decorators ─────────────────────────────────────────────────────────

def admin_required(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        if not request.user.is_crm_admin:
            return render(request, 'accounts/403.html', status=403)
        return view_func(request, *args, **kwargs)
    return wrapper


def permission_required(perm):
    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect('login')
            if not request.user.has_crm_permission(perm):
                return render(request, 'accounts/403.html', status=403)
            return view_func(request, *args, **kwargs)
        return wrapper
    return decorator


# ── Push notification helper ──────────────────────────────────────────────────

def _get_vapid():
    pem = settings.VAPID_PRIVATE_KEY
    # Restore actual newlines if Vercel stored them as literal \n
    if '\\n' in pem:
        pem = pem.replace('\\n', '\n')
    return Vapid01.from_pem(pem.encode('utf-8'))


def _send_push(subscription, title, body, url='/'):
    try:
        vapid = _get_vapid()
        webpush(
            subscription_info={
                'endpoint': subscription.endpoint,
                'keys': {'p256dh': subscription.p256dh, 'auth': subscription.auth},
            },
            data=json.dumps({'title': title, 'body': body, 'url': url}),
            vapid_private_key=vapid,
            vapid_claims={'sub': f'mailto:{settings.VAPID_ADMIN_EMAIL}'},
        )
        return True, None
    except WebPushException as e:
        if e.response and e.response.status_code == 410:
            subscription.delete()
        return False, str(e)
    except Exception as e:
        return False, str(e)


def notify_all(title, body, url='/'):
    staff = User.objects.filter(is_active=True).exclude(role=User.ROLE_AFFILIATE)
    Notification.objects.bulk_create([
        Notification(recipient=u, title=title, body=body, url=url)
        for u in staff
    ])
    for sub in PushSubscription.objects.filter(user__in=staff).select_related('user'):
        _send_push(sub, title, body, url)  # errors are swallowed per-subscription


def notify_user(user, title, body, url='/'):
    Notification.objects.create(recipient=user, title=title, body=body, url=url)
    for sub in PushSubscription.objects.filter(user=user):
        _send_push(sub, title, body, url)  # errors are swallowed per-subscription


def _upload_images(request_files, prop):
    """Upload files to Cloudinary and create PropertyImage records."""
    files = request_files.getlist('images')
    already_has_primary = prop.images.filter(is_primary=True).exists()
    for i, f in enumerate(files):
        result = cloudinary.uploader.upload(
            f,
            folder='pie-crm',
            resource_type='image',
        )
        is_primary = (i == 0) and not already_has_primary
        PropertyImage.objects.create(
            property=prop,
            image=result['secure_url'],
            is_primary=is_primary,
        )


def website_homepage(request):
    featured_properties = list(
        Property.objects.filter(status=Property.STATUS_ACTIVE, show_on_website=True).prefetch_related('images').order_by('-created_at')[:6]
    )
    present_types = {p.property_type for p in featured_properties}
    featured_types = [(val, label) for val, label in Property.PROPERTY_TYPE_CHOICES if val in present_types]

    return render(request, 'website/homepage.html', {
        'blocks': Block.objects.all(),
        'featured_properties': featured_properties,
        'featured_types': featured_types,
        'agents': User.objects.filter(is_active=True, show_on_website=True).exclude(role=User.ROLE_AFFILIATE).order_by('first_name'),
        'property_type_choices': Property.PROPERTY_TYPE_CHOICES,
    })


def website_about(request):
    return render(request, 'website/about.html')


def website_team_member(request, slug):
    member = get_object_or_404(
        User.objects.exclude(role=User.ROLE_AFFILIATE), slug=slug, is_active=True, show_on_website=True,
    )
    listings = member.properties.filter(status=Property.STATUS_ACTIVE, show_on_website=True).prefetch_related('images').order_by('-created_at')[:6]
    return render(request, 'website/team_member.html', {'member': member, 'listings': listings})


def website_services(request):
    return render(request, 'website/services.html')


def website_properties(request):
    base_qs = Property.objects.filter(status=Property.STATUS_ACTIVE, show_on_website=True)
    qs = base_qs.prefetch_related('images')

    q = request.GET.get('q', '').strip()
    listing_type = request.GET.get('listing_type', '').strip()
    types = [t for t in request.GET.getlist('type') if t in dict(Property.PROPERTY_TYPE_CHOICES)]
    cities = request.GET.getlist('city')
    block = request.GET.get('block', '').strip()
    price_min = _decimal_or_none(request.GET.get('price_min'))
    price_max = _decimal_or_none(request.GET.get('price_max'))
    bedrooms_min = _int_or_none(request.GET.get('bedrooms_min'))
    sort = request.GET.get('sort', 'newest')

    if q:
        qs = qs.filter(Q(title__icontains=q) | Q(city__icontains=q) | Q(location__icontains=q))
    if listing_type in dict(Property.LISTING_TYPE_CHOICES):
        qs = qs.filter(listing_type=listing_type)
    if types:
        qs = qs.filter(property_type__in=types)
    if cities:
        qs = qs.filter(city__in=cities)
    if block:
        qs = qs.filter(Q(block__name=block) | Q(location__icontains=block))
    if price_min is not None:
        qs = qs.filter(price__gte=price_min)
    if price_max is not None:
        qs = qs.filter(price__lte=price_max)
    if bedrooms_min:
        qs = qs.filter(bedrooms__gte=bedrooms_min)

    if sort == 'price_asc':
        qs = qs.order_by('price')
    elif sort == 'price_desc':
        qs = qs.order_by('-price')
    else:
        sort = 'newest'
        qs = qs.order_by('-created_at')

    type_counts = dict(base_qs.values_list('property_type').annotate(c=Count('id')).values_list('property_type', 'c'))
    property_type_facets = [(val, label, type_counts.get(val, 0)) for val, label in Property.PROPERTY_TYPE_CHOICES]
    city_counts = list(base_qs.values('city').annotate(c=Count('id')).order_by('-c')[:8])

    paginator = Paginator(qs, 9)
    page_obj = paginator.get_page(request.GET.get('page'))

    querystring = request.GET.copy()
    querystring.pop('page', None)

    return render(request, 'website/properties.html', {
        'page_obj': page_obj,
        'properties': page_obj.object_list,
        'property_type_facets': property_type_facets,
        'city_counts': city_counts,
        'filters': {
            'q': q, 'listing_type': listing_type, 'types': types, 'cities': cities, 'block': block,
            'price_min': request.GET.get('price_min', ''), 'price_max': request.GET.get('price_max', ''),
            'bedrooms_min': request.GET.get('bedrooms_min', ''), 'sort': sort,
        },
        'querystring': querystring.urlencode(),
        'blocks': Block.objects.annotate(property_count=Count('properties', filter=Q(properties__status=Property.STATUS_ACTIVE, properties__show_on_website=True))),
    })


def website_property_detail(request, pk):
    prop = get_object_or_404(
        Property.objects.filter(status=Property.STATUS_ACTIVE, show_on_website=True).prefetch_related('images').select_related('created_by', 'block'),
        pk=pk,
    )
    similar_properties = Property.objects.filter(
        status=Property.STATUS_ACTIVE, show_on_website=True, property_type=prop.property_type,
    ).exclude(pk=prop.pk).prefetch_related('images')[:3]
    return render(request, 'website/property_detail.html', {
        'property': prop,
        'similar_properties': similar_properties,
    })


def website_contact(request):
    return render(request, 'website/contact.html')


FEEDBACK_SERVICE = {Lead.TYPE_BUYER: 'buying', Lead.TYPE_SELLER: 'selling', Lead.TYPE_INVESTOR: 'investing', Lead.TYPE_TENANT: 'renting'}


def website_feedback(request):
    """Public customer-feedback page. After submitting, the customer is thanked and invited to follow PIE's socials."""
    # ?t= is a signed lead id from the deal-closed WhatsApp message (unguessable, so it can't expose other leads).
    lead = Lead.from_feedback_token(request.GET['t']) if request.GET.get('t') else None
    slug = request.GET.get('agent')
    agent = (lead.assigned_to if lead else None) or (
        User.objects.filter(slug=slug, is_active=True, show_on_website=True).first() if slug else None)
    initial = {'agent': agent.pk if agent else None}
    if lead:
        initial.update(name=lead.full_name, phone=lead.phone, email=lead.email, service=FEEDBACK_SERVICE.get(lead.lead_type, ''))
    form = CustomerFeedbackForm(request.POST or None, initial=initial)
    if request.method == 'POST' and form.is_valid():
        feedback = form.save(commit=False)
        if lead:
            feedback.lead = lead
            feedback.agent = feedback.agent or lead.assigned_to
        feedback.save()
        for admin in User.objects.filter(role=User.ROLE_ADMIN, is_active=True):
            notify_user(admin, 'New Customer Feedback', f'{feedback.name} rated PIE {feedback.rating}/5.', reverse('customer_feedback_list'))
        return redirect(f"{reverse('website_feedback')}?thanks=1")
    return render(request, 'website/feedback.html', {
        'form': form,
        'thanks': request.GET.get('thanks') == '1',
        'social_links': SiteSettings.load().social_links,
    })


def website_listing(request):
    return render(request, 'website/listing.html', {
        'property_type_choices': Property.PROPERTY_TYPE_CHOICES,
        'listing_type_choices': Property.LISTING_TYPE_CHOICES,
        'area_unit_choices': Property.AREA_UNIT_CHOICES,
        'blocks': Block.objects.all(),
        'featured_listing_fee': SiteSettings.load().featured_listing_fee,
    })


@require_POST
def submit_property_listing(request):
    """Public endpoint behind the 'List My Property' / 'Property Evaluation' form —
    creates a PropertySubmission for CRM staff to triage. No login required."""
    submission_type = request.POST.get('submission_type', PropertySubmission.TYPE_LISTING)
    if submission_type not in dict(PropertySubmission.TYPE_CHOICES):
        submission_type = PropertySubmission.TYPE_LISTING

    full_name = request.POST.get('full_name', '').strip()
    phone = request.POST.get('phone', '').strip()
    city = request.POST.get('city', '').strip()
    property_type = request.POST.get('property_type', '').strip()

    errors = {}
    if not full_name:
        errors['full_name'] = 'Your name is required.'
    if not phone:
        errors['phone'] = 'A contact phone number is required.'
    if not city:
        errors['city'] = 'City is required.'
    if property_type not in dict(Property.PROPERTY_TYPE_CHOICES):
        errors['property_type'] = 'Select a valid property type.'
    if errors:
        return JsonResponse({'ok': False, 'errors': errors}, status=400)

    purpose = request.POST.get('purpose', '').strip()
    if purpose not in dict(Property.LISTING_TYPE_CHOICES):
        purpose = ''

    area_unit = request.POST.get('area_unit', Property.UNIT_MARLA).strip()
    if area_unit not in dict(Property.AREA_UNIT_CHOICES):
        area_unit = Property.UNIT_MARLA

    wants_featured = submission_type == PropertySubmission.TYPE_LISTING and request.POST.get('wants_featured') == 'true'
    featured_fee = SiteSettings.load().featured_listing_fee if wants_featured else None

    submission = PropertySubmission.objects.create(
        submission_type=submission_type,
        property_type=property_type,
        purpose=purpose,
        bedrooms=_int_or_none(request.POST.get('bedrooms')),
        bathrooms=_int_or_none(request.POST.get('bathrooms')),
        area_size=_decimal_or_none(request.POST.get('area_size')),
        area_unit=area_unit,
        city=city,
        location=request.POST.get('location', '').strip(),
        description=request.POST.get('description', '').strip(),
        asking_price=_decimal_or_none(request.POST.get('asking_price')),
        full_name=full_name,
        phone=phone,
        email=request.POST.get('email', '').strip(),
        wants_featured=wants_featured,
        featured_fee=featured_fee,
        payment_status=PropertySubmission.PAYMENT_PENDING if wants_featured else PropertySubmission.PAYMENT_NOT_APPLICABLE,
    )

    for f in request.FILES.getlist('images')[:10]:
        if not f.content_type.startswith('image/'):
            continue
        result = cloudinary.uploader.upload(f, folder='pie-website/submissions', resource_type='image')
        PropertySubmissionImage.objects.create(submission=submission, image_url=result['secure_url'])

    notify_submission_received(submission)
    payment_url = reverse('initiate_featured_payment', args=[submission.pk]) if wants_featured else None
    return JsonResponse({
        'ok': True, 'reference': submission.reference_code(),
        'payment_required': wants_featured, 'payment_url': payment_url,
    }, status=201)


@require_POST
def submit_property_lead(request, pk):
    """Public endpoint on the property detail page — creates a Lead tied to this
    property, assigned to its listing agent (or auto-assigned if unset). No login required."""
    property_obj = get_object_or_404(Property, pk=pk)

    full_name = request.POST.get('full_name', '').strip()
    phone = request.POST.get('phone', '').strip()

    errors = {}
    if not full_name:
        errors['full_name'] = 'Your name is required.'
    if not phone:
        errors['phone'] = 'A contact phone number is required.'
    if errors:
        return JsonResponse({'ok': False, 'errors': errors}, status=400)

    listing_agent = property_obj.created_by
    if listing_agent and not listing_agent.can_receive_leads:
        listing_agent = None
    agent = listing_agent or _auto_assign_agent()
    lead = Lead.objects.create(
        full_name=full_name,
        phone=phone,
        email=request.POST.get('email', '').strip(),
        lead_type=Lead.TYPE_TENANT if property_obj.listing_type == Property.LISTING_RENT else Lead.TYPE_BUYER,
        source='website',
        property=property_obj,
        notes=request.POST.get('message', '').strip(),
        assigned_to=agent,
        status=Lead.STATUS_ASSIGNED if agent else Lead.STATUS_RECEIVED,
    )

    if agent and listing_agent:
        assignment_note = f' Assigned to listing agent {agent.get_full_name()}.'
    elif agent:
        assignment_note = f' Auto-assigned to {agent.get_full_name()} (property had no listing agent accepting leads).'
    else:
        assignment_note = ' No active agent available to assign.'
    LeadActivity.objects.create(
        lead=lead,
        activity_type=LeadActivity.TYPE_CREATED,
        description=f'Lead submitted from the property page for "{property_obj.title}".{assignment_note}',
    )
    if agent:
        notify_user(
            agent,
            'New Lead Assigned',
            f'{lead.full_name} is interested in {property_obj.title}.',
            f'/crm/leads/{lead.pk}/',
        )
        notify_lead_assigned(lead)

    return JsonResponse({'ok': True}, status=201)


# ── Agent lead links (/go/<code>/) ────────────────────────────────────────────

# Budget bubbles on the lead-link form: (key, label, min, max) in PKR. Rent is monthly.
LEAD_LINK_BUDGETS = {
    'buy': [
        ('u50l', 'Under 50 Lac', None, 5_000_000),
        ('50l-1c', '50 Lac – 1 Crore', 5_000_000, 10_000_000),
        ('1c-3c', '1 – 3 Crore', 10_000_000, 30_000_000),
        ('3c-5c', '3 – 5 Crore', 30_000_000, 50_000_000),
        ('5c+', '5 Crore +', 50_000_000, None),
    ],
    'rent': [
        ('u50k', 'Under 50K / month', None, 50_000),
        ('50k-1l', '50K – 1 Lac / month', 50_000, 100_000),
        ('1l-2l', '1 – 2 Lac / month', 100_000, 200_000),
        ('2l+', '2 Lac + / month', 200_000, None),
    ],
}
LEAD_LINK_TIMELINES = [
    ('now', 'Right away', '🔥'),
    ('1-3m', 'In 1–3 months', '📆'),
    ('3-6m', 'In 3–6 months', '🗓️'),
    ('exploring', 'Just exploring', '👀'),
]
LEAD_LINK_GOALS = [
    (Lead.TYPE_BUYER, 'Buy a property', '🏡'),
    (Lead.TYPE_TENANT, 'Rent a place', '🔑'),
    (Lead.TYPE_SELLER, 'Sell my property', '💰'),
    (Lead.TYPE_INVESTOR, 'Invest', '📈'),
]
LEAD_LINK_PROPERTY_TYPES = [('apartment', '🏢'), ('house', '🏠'), ('plot', '🌳'), ('commercial', '🏬')]


def _normalize_lead_phone(raw):
    """A Pakistani mobile (+923XXXXXXXXX), or an international number given with its country code; else None."""
    compact = re.sub(r'[\s\-().]', '', raw or '')
    match = PK_MOBILE_RE.match(compact)
    if match:
        return f'+92{match.group(1)}'
    intl = re.fullmatch(r'(?:\+|00)([1-9]\d{7,14})', compact)
    return f'+{intl.group(1)}' if intl else None


def _whatsapp_number(phone):
    match = PK_MOBILE_RE.match(re.sub(r'[\s\-().]', '', phone or ''))
    return f'92{match.group(1)}' if match else ''


def _public_url(request, path):
    """Absolute URL for links that leave the site (emails, shared links): https except on a local dev server."""
    url = request.build_absolute_uri(path)
    if not request.get_host().startswith(('localhost', '127.0.0.1')):
        url = url.replace('http://', 'https://', 1)
    return url


def _lead_link_url(request, link, via=''):
    url = _public_url(request, reverse('agent_lead_form', args=[link.code]))
    return f'{url}?via={via}' if via else url


def _lead_link_enabled(member):
    return member.is_active and member.can_use_lead_link


def agent_lead_form(request, code):
    """Public lead form behind a team member's personal link. Leads it creates are assigned to that member,
    so the leads each social media video brings in are attributed to the agent who posted it."""
    if not settings.LEAD_LINKS_ENABLED:
        return redirect('website_homepage')  # links already posted with videos still land somewhere useful
    link = get_object_or_404(LeadLink.objects.select_related('agent'), code=code)
    platforms = dict(Lead.PLATFORM_CHOICES)
    via = (request.POST.get('via') or request.GET.get('via') or '').lower()
    platform = via if via in platforms else ''
    if request.method == 'POST':
        return _submit_agent_lead(request, link, platform)

    agent = link.agent if _lead_link_enabled(link.agent) else None
    response = render(request, 'website/agent_lead_form.html', {
        'link': link,
        'agent': agent,
        'via': platform,
        'goals': LEAD_LINK_GOALS,
        'property_types': [(key, label, icon) for (key, label), (_, icon)
                           in zip(Lead.INTEREST_CHOICES, LEAD_LINK_PROPERTY_TYPES)],
        'budgets': {kind: [(key, label) for key, label, _, _ in options] for kind, options in LEAD_LINK_BUDGETS.items()},
        'timelines': LEAD_LINK_TIMELINES,
        'areas': list(Block.objects.values_list('name', flat=True)[:16]),
    })
    # Count each browser once per month, so refreshes and back-navigation don't inflate the visit count.
    cookie = f'pie_ll_{link.pk}'
    if cookie not in request.COOKIES:
        LeadLink.objects.filter(pk=link.pk).update(visits=F('visits') + 1)
        response.set_cookie(cookie, '1', max_age=60 * 60 * 24 * 30, samesite='Lax')
    return response


def _submit_agent_lead(request, link, platform):
    data = request.POST
    if data.get('company_website'):  # honeypot: hidden from people, filled in by bots
        return JsonResponse({'ok': True}, status=201)

    full_name = data.get('full_name', '').strip()[:150]
    phone = _normalize_lead_phone(data.get('phone', ''))
    errors = {}
    if not full_name:
        errors['full_name'] = 'Please tell us your name.'
    if not phone:
        errors['phone'] = 'Enter a valid mobile number, e.g. 0300 1234567 (overseas: start with your country code).'
    if errors:
        return JsonResponse({'ok': False, 'errors': errors}, status=400)

    lead_type = data.get('lead_type')
    if lead_type not in dict(Lead.TYPE_CHOICES):
        lead_type = Lead.TYPE_BUYER
    interests = [i for i in data.getlist('interested_in') if i in dict(Lead.INTEREST_CHOICES)]
    areas = [a.strip() for a in data.getlist('areas') if a.strip()]
    if data.get('area_other', '').strip():
        areas.append(data['area_other'].strip())
    budget = next((b for b in LEAD_LINK_BUDGETS['rent' if lead_type == Lead.TYPE_TENANT else 'buy']
                   if b[0] == data.get('budget')), None)
    timeline = next((label for key, label, _ in LEAD_LINK_TIMELINES if key == data.get('timeline')), '')

    agent = link.agent
    enabled = _lead_link_enabled(agent)
    first_name = full_name.split()[0]
    success = {'ok': True, 'first_name': first_name}
    if enabled:
        success.update(agent_name=agent.first_name, whatsapp_url=(
            f"https://wa.me/{_whatsapp_number(agent.phone)}?text="
            + quote(f"Hi {agent.first_name}! I'm {full_name}, I just filled in your PIE Real Estate form.")
        ) if _whatsapp_number(agent.phone) else '')

    # A double tap or a second visit the same day updates nothing and creates no duplicate.
    if Lead.objects.filter(lead_link=link, phone=phone, created_at__gte=timezone.now() - timedelta(days=1)).exists():
        return JsonResponse(success, status=201)

    owner = agent if enabled and agent.can_receive_leads else _auto_assign_agent()
    lead = Lead.objects.create(
        full_name=full_name,
        phone=phone,
        email=data.get('email', '').strip()[:254],
        lead_type=lead_type,
        source='agent_link',
        lead_link=link,
        link_platform=platform,
        interested_in=interests,
        area_preferences=', '.join(areas)[:500],
        budget_min=budget[2] if budget else None,
        budget_max=budget[3] if budget else None,
        other_requirements=f'Timeline: {timeline}' if timeline else '',
        notes=data.get('message', '').strip()[:2000],
        assigned_to=owner,
    )

    via = f' via {lead.get_link_platform_display()}' if platform else ''
    if owner == agent:
        assignment = f' Assigned to {agent.get_full_name()}.'
    elif owner:
        reason = 'is not accepting leads' if enabled else "no longer has lead links enabled"
        assignment = f' {agent.get_full_name()} {reason}, so it was auto-assigned to {owner.get_full_name()}.'
    else:
        assignment = ' No active agent available to assign.'
    LeadActivity.objects.create(
        lead=lead, activity_type=LeadActivity.TYPE_CREATED,
        description=f"Lead submitted through {agent.get_full_name()}'s lead link{via}.{assignment}",
    )
    if owner:
        try:
            notify_user(owner, 'New Lead from Your Link' if owner == agent else 'New Lead Assigned',
                        f'{lead.full_name} wants to {dict((k, l) for k, l, _ in LEAD_LINK_GOALS)[lead_type].lower()}{via}.',
                        f'/crm/leads/{lead.pk}/')
            notify_lead_assigned(lead)
        except Exception:
            logger.exception('Lead link: lead %s saved, but notification failed', lead.pk)
    return JsonResponse(success, status=201)


@login_required
def my_lead_link(request):
    """Where a team member generates their personal lead link and sees what it brings in.
    Admins also get a leaderboard of every member's link."""
    if not settings.LEAD_LINKS_ENABLED:
        raise Http404('Lead links are switched off.')
    allowed = request.user.can_use_lead_link
    if not allowed and not request.user.is_crm_admin:
        return render(request, 'accounts/403.html', status=403)
    if request.method == 'POST' and allowed:
        LeadLink.for_agent(request.user)
        return redirect(f"{reverse('my_lead_link')}?new=1")

    link = LeadLink.objects.filter(agent=request.user).first() if allowed else None
    ctx = {'allowed': allowed, 'link': link, 'just_created': request.GET.get('new') == '1' and link is not None}
    if link:
        leads = link.leads.all()
        total = leads.count()
        platform_counts = dict(leads.exclude(link_platform='').order_by().values_list('link_platform').annotate(n=Count('pk')))
        ctx.update(
            url=_lead_link_url(request, link),
            platforms=[(key, label, _lead_link_url(request, link, key), platform_counts.get(key, 0))
                       for key, label in Lead.PLATFORM_CHOICES if key != 'other'],
            total_leads=total,
            closed_leads=leads.filter(status=Lead.STATUS_DEAL_CLOSED).count(),
            conversion=round(total * 100 / link.visits) if link.visits else None,
            recent_leads=leads.select_related('assigned_to')[:8],
        )
    if request.user.is_crm_admin:
        ctx['leaderboard'] = (
            LeadLink.objects.select_related('agent')
            .annotate(lead_count=Count('leads'),
                      closed=Count('leads', filter=Q(leads__status=Lead.STATUS_DEAL_CLOSED)),
                      last_lead=Max('leads__created_at'))
            .order_by('-lead_count', '-visits')
        )
    return render(request, 'accounts/my_lead_link.html', ctx)


def initiate_featured_payment(request, pk):
    """Redirects the submitter to Safepay's hosted checkout to pay the featured-listing fee."""
    submission = get_object_or_404(PropertySubmission, pk=pk, wants_featured=True)

    if submission.payment_status == PropertySubmission.PAYMENT_PAID:
        return render(request, 'website/payment_result.html', {
            'outcome': 'already_paid', 'submission': submission,
        })

    gateway = safepay_payments.get_gateway()
    if not gateway.is_configured:
        return render(request, 'website/payment_result.html', {
            'outcome': 'not_configured', 'submission': submission,
        })

    try:
        token, checkout_url = gateway.create_checkout_session(
            amount=submission.featured_fee,
            order_id=submission.reference_code(),
            redirect_url=request.build_absolute_uri(reverse('payment_success')),
            cancel_url=request.build_absolute_uri(reverse('payment_cancelled')),
        )
    except safepay_payments.SafepayError:
        return render(request, 'website/payment_result.html', {
            'outcome': 'error', 'submission': submission,
        })

    submission.safepay_tracker_token = token
    submission.save(update_fields=['safepay_tracker_token', 'updated_at'])
    return redirect(checkout_url)


def payment_success(request):
    tracker = request.GET.get('tracker', '')
    submission = PropertySubmission.objects.filter(safepay_tracker_token=tracker).first() if tracker else None
    return render(request, 'website/payment_result.html', {'outcome': 'success', 'submission': submission})


def payment_cancelled(request):
    tracker = request.GET.get('tracker', '')
    submission = PropertySubmission.objects.filter(safepay_tracker_token=tracker).first() if tracker else None
    return render(request, 'website/payment_result.html', {'outcome': 'cancelled', 'submission': submission})


@csrf_exempt
@require_POST
def safepay_webhook(request):
    """Server-to-server payment notification from Safepay.
    Only acts on the payment if the signature verifies — otherwise it's logged and ignored,
    and staff can always reconcile manually from the submission's CRM detail page."""
    try:
        payload = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'invalid payload'}, status=400)

    signature = request.META.get('HTTP_X_SIGNATURE', '') or payload.get('sig', '')
    tracker = payload.get('tracker') or payload.get('token') or (payload.get('data') or {}).get('token', '')
    raw_status = str(payload.get('state') or payload.get('status') or (payload.get('data') or {}).get('state', '')).lower()

    if not tracker:
        return JsonResponse({'ok': False, 'error': 'missing tracker'}, status=400)

    gateway = safepay_payments.get_gateway()
    if not gateway.verify_webhook_signature(request.body, signature):
        return JsonResponse({'ok': True, 'note': 'signature unverified, ignored'}, status=200)

    submission = PropertySubmission.objects.filter(safepay_tracker_token=tracker).first()
    if not submission:
        return JsonResponse({'ok': True, 'note': 'unknown tracker'}, status=200)

    if any(kw in raw_status for kw in ('complet', 'success', 'paid', 'end')):
        submission.payment_status = PropertySubmission.PAYMENT_PAID
        submission.save(update_fields=['payment_status', 'updated_at'])
    elif any(kw in raw_status for kw in ('fail', 'cancel', 'decline')):
        submission.payment_status = PropertySubmission.PAYMENT_FAILED
        submission.save(update_fields=['payment_status', 'updated_at'])

    return JsonResponse({'ok': True}, status=200)


def lead_api_docs(request):
    return render(request, 'website/lead_api_docs.html')


def safepay_setup_guide(request):
    return render(request, 'website/safepay_setup_guide.html')


def whatsapp_templates_docs(request):
    return render(request, 'website/whatsapp_templates_docs.html')


def _post_login_redirect(user):
    if user.role == User.ROLE_AFFILIATE:
        return 'affiliate_pending' if not user.affiliate_approved else 'affiliate_home'
    if user.has_crm_permission('dashboard'):
        return 'dashboard'
    return 'property_list'


def login_view(request):
    if request.user.is_authenticated:
        return redirect(_post_login_redirect(request.user))
    form = LoginForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        login(request, form.get_user())
        return redirect(request.GET.get('next') or _post_login_redirect(form.get_user()))
    return render(request, 'accounts/login.html', {'form': form})


def signup_view(request):
    # Signup is closed — users are added by admin via Teams
    return redirect('login')


def logout_view(request):
    logout(request)
    return redirect('login')


def _pkr_millions(value):
    return f'PKR {float(value or 0) / 1_000_000:.1f}M'


def _agent_performance(year, month):
    """Build a revenue-ranked performance list for every active agent for a given month."""
    agents = User.objects.filter(role=User.ROLE_AGENT, is_active=True).order_by('first_name', 'last_name')
    targets = {t.agent_id: t for t in AgentTarget.objects.filter(year=year, month=month)}
    sold_qs = (
        Property.objects.filter(status=Property.STATUS_SOLD, sold_at__year=year, sold_at__month=month)
        .values('created_by')
        .annotate(deals=Count('id'), revenue=Sum('price'))
    )
    sold_map = {row['created_by']: row for row in sold_qs if row['created_by'] is not None}

    rows = []
    for agent in agents:
        target = targets.get(agent.pk)
        sold = sold_map.get(agent.pk, {})
        deals_actual = sold.get('deals', 0)
        revenue_actual = sold.get('revenue') or 0
        deals_target = target.deals_target if target else 0
        revenue_target = target.revenue_target if target else Decimal('0')
        pct = int(min(float(revenue_actual) / float(revenue_target) * 100, 100)) if revenue_target else (100 if revenue_actual else 0)
        rows.append({
            'agent': agent,
            'deals_actual': deals_actual,
            'revenue_actual': revenue_actual,
            'revenue_actual_display': _pkr_millions(revenue_actual),
            'deals_target': deals_target,
            'revenue_target': revenue_target,
            'revenue_target_display': _pkr_millions(revenue_target),
            'pct': pct,
        })
    rows.sort(key=lambda r: r['revenue_actual'], reverse=True)
    return rows


DASHBOARD_RANGE_CHOICES = [
    ('this_month', 'This Month'),
    ('last_month', 'Last Month'),
    ('last_7', 'Last 7 Days'),
    ('last_30', 'Last 30 Days'),
    ('this_year', 'This Year'),
]


def _resolve_dashboard_range(range_key, today):
    if range_key == 'last_month':
        first_this = today.replace(day=1)
        end = first_this - timedelta(days=1)
        start = end.replace(day=1)
    elif range_key == 'this_year':
        start = today.replace(month=1, day=1)
        end = today
    elif range_key == 'last_7':
        start = today - timedelta(days=6)
        end = today
    elif range_key == 'last_30':
        start = today - timedelta(days=29)
        end = today
    else:
        range_key = 'this_month'
        start = today.replace(day=1)
        end = today
    return range_key, start, end


def _previous_period(start, end):
    length = (end - start).days + 1
    prev_end = start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=length - 1)
    return prev_start, prev_end


def _pct_delta(current, previous):
    current = float(current or 0)
    previous = float(previous or 0)
    if previous == 0:
        if current == 0:
            return {'dir': 'flat', 'text': 'No change'}
        return {'dir': 'up', 'text': 'New this period'}
    change = (current - previous) / previous * 100
    if abs(change) < 0.05:
        return {'dir': 'flat', 'text': 'No change'}
    return {'dir': 'up' if change > 0 else 'down', 'text': f'{abs(change):.1f}%'}


def _dashboard_data(request):
    """Single source of truth for the dashboard page and its CSV export — computes every
    KPI/chart/table from real Lead/Property/PropertySubmission data, scoped by the
    logged-in user's normal lead visibility (admins see everything, agents see their own),
    the selected date range, and — for admins only — an optional single-agent filter."""
    today = timezone.localdate()
    range_key, start, end = _resolve_dashboard_range(request.GET.get('range', 'this_month'), today)
    prev_start, prev_end = _previous_period(start, end)
    range_label = f"{start.strftime('%b %d, %Y')} – {end.strftime('%b %d, %Y')}"

    lead_base = _lead_qs(request)
    filter_agent = None
    agent_param = request.GET.get('agent', '')
    if request.user.is_crm_admin and agent_param:
        filter_agent = User.objects.filter(pk=agent_param, role=User.ROLE_AGENT).first()
        if filter_agent:
            lead_base = lead_base.filter(assigned_to=filter_agent)

    if request.user.is_crm_admin:
        prop_base = Property.objects.filter(created_by=filter_agent) if filter_agent else Property.objects.all()
        submission_base = PropertySubmission.objects.filter(assigned_to=filter_agent) if filter_agent else PropertySubmission.objects.all()
    else:
        prop_base = Property.objects.filter(created_by=request.user)
        submission_base = PropertySubmission.objects.filter(assigned_to=request.user)

    def in_period(qs, field, s, e):
        return qs.filter(**{f'{field}__date__gte': s, f'{field}__date__lte': e})

    # ── KPIs ───────────────────────────────────────────────────────────────
    new_leads = in_period(lead_base, 'created_at', start, end).count()
    new_leads_prev = in_period(lead_base, 'created_at', prev_start, prev_end).count()

    closed_qs = lead_base.filter(status=Lead.STATUS_DEAL_CLOSED)
    revenue_current = in_period(closed_qs, 'updated_at', start, end).aggregate(s=Sum('deal_amount'))['s'] or 0
    revenue_prev = in_period(closed_qs, 'updated_at', prev_start, prev_end).aggregate(s=Sum('deal_amount'))['s'] or 0

    negotiation_idx = Lead.STATUS_ORDER.index(Lead.STATUS_NEGOTIATION)
    active_stage_statuses = Lead.STATUS_ORDER[negotiation_idx:-1]
    active_deals = lead_base.filter(status__in=active_stage_statuses).count()

    now = timezone.now()
    upcoming_follow_ups = lead_base.filter(
        follow_up_date__gte=now, follow_up_date__lte=now + timedelta(days=7)
    ).count()

    deals_closed_current = in_period(closed_qs, 'updated_at', start, end).count()
    deals_closed_prev = in_period(closed_qs, 'updated_at', prev_start, prev_end).count()

    kpis = {
        'new_leads': new_leads,
        'new_leads_delta': _pct_delta(new_leads, new_leads_prev),
        'revenue': revenue_current,
        'revenue_display': _pkr_millions(revenue_current),
        'revenue_delta': _pct_delta(revenue_current, revenue_prev),
        'active_deals': active_deals,
        'upcoming_follow_ups': upcoming_follow_ups,
        'deals_closed': deals_closed_current,
        'deals_closed_delta': _pct_delta(deals_closed_current, deals_closed_prev),
    }

    # ── Leads conversion funnel — cumulative "reached this stage or later" counts ──
    funnel_checkpoints = [
        ('Leads Received', 0),
        ('Contacted', 2),
        ('Visit Scheduled', 5),
        ('Negotiation', 6),
        ('Documentation', 8),
        ('Deal Closed', 11),
    ]
    funnel = []
    max_count = None
    for label, idx in funnel_checkpoints:
        count = lead_base.filter(status__in=Lead.STATUS_ORDER[idx:]).count()
        if max_count is None:
            max_count = count or 1
        funnel.append({'label': label, 'count': count, 'pct': int(count * 100 / max_count) if max_count else 0})

    # ── Pipeline snapshot — how many leads sit in each key stage right now ──
    pipeline = {
        'negotiation': lead_base.filter(status=Lead.STATUS_NEGOTIATION).count(),
        'documentation': lead_base.filter(status=Lead.STATUS_DOCUMENTATION).count(),
        'payment_tracking': lead_base.filter(status=Lead.STATUS_PAYMENT_TRACKING).count(),
        'deal_closed': deals_closed_current,
    }

    # ── Lead quality (hot/warm/cold) — active pipeline snapshot ──
    active_leads_qs = lead_base.exclude(status__in=[Lead.STATUS_DEAL_CLOSED, Lead.STATUS_DEAL_LOST])
    score_counts = dict(active_leads_qs.values_list('lead_score').annotate(c=Count('id')).values_list('lead_score', 'c'))
    lead_quality = [
        {'label': 'Hot', 'count': score_counts.get(Lead.SCORE_HOT, 0), 'color': Lead.SCORE_COLORS[Lead.SCORE_HOT]},
        {'label': 'Warm', 'count': score_counts.get(Lead.SCORE_WARM, 0), 'color': Lead.SCORE_COLORS[Lead.SCORE_WARM]},
        {'label': 'Cold', 'count': score_counts.get(Lead.SCORE_COLD, 0), 'color': Lead.SCORE_COLORS[Lead.SCORE_COLD]},
    ]
    lead_quality_total = sum(r['count'] for r in lead_quality) or 1
    for row in lead_quality:
        row['pct'] = int(row['count'] * 100 / lead_quality_total)

    # ── Property submissions snapshot ──
    submissions_snapshot = {
        'pending': submission_base.filter(status=PropertySubmission.STATUS_PENDING).count(),
        'awaiting_approval': submission_base.filter(evaluation_status=PropertySubmission.EVAL_STATUS_PENDING).count(),
        'listed_in_period': in_period(
            submission_base.filter(status=PropertySubmission.STATUS_LISTED), 'updated_at', start, end
        ).count(),
    }

    # ── Property sales by area (donut) — sold properties in the selected period ──
    sold_qs = prop_base.filter(status=Property.STATUS_SOLD, sold_at__date__gte=start, sold_at__date__lte=end)
    city_rows = list(sold_qs.values('city').annotate(total=Sum('price')).order_by('-total'))
    total_sold_revenue = sum(float(r['total'] or 0) for r in city_rows)
    donut_colors = ['#3b82f6', '#14b8a6', '#22c55e', '#f59e0b', '#c4b5fd']
    donut_rows = []
    top_rows, other_rows = city_rows[:4], city_rows[4:]
    for i, row in enumerate(top_rows):
        amt = float(row['total'] or 0)
        donut_rows.append({
            'label': row['city'] or 'Unspecified', 'amount': amt, 'amount_display': _pkr_millions(amt),
            'pct': int(amt * 100 / total_sold_revenue) if total_sold_revenue else 0,
            'color': donut_colors[i % len(donut_colors)],
        })
    if other_rows:
        amt = sum(float(r['total'] or 0) for r in other_rows)
        donut_rows.append({
            'label': 'Others', 'amount': amt, 'amount_display': _pkr_millions(amt),
            'pct': int(amt * 100 / total_sold_revenue) if total_sold_revenue else 0,
            'color': donut_colors[len(top_rows) % len(donut_colors)],
        })

    # ── Revenue overview — monthly deal_amount for closed deals, this year vs last ──
    this_year = today.year
    month_labels, this_year_data, last_year_data = [], [], []
    for m in range(1, 13):
        month_labels.append(AgentTarget.MONTH_NAMES[m][:3])
        cur = closed_qs.filter(updated_at__year=this_year, updated_at__month=m).aggregate(s=Sum('deal_amount'))['s'] or 0
        prev = closed_qs.filter(updated_at__year=this_year - 1, updated_at__month=m).aggregate(s=Sum('deal_amount'))['s'] or 0
        this_year_data.append(round(float(cur) / 1_000_000, 2))
        last_year_data.append(round(float(prev) / 1_000_000, 2))

    # ── Recent activities — merged Lead + Property activity feed ──
    lead_activities = LeadActivity.objects.filter(lead__in=lead_base).select_related('created_by', 'lead').order_by('-created_at')[:10]
    property_activities = PropertyActivity.objects.filter(property__in=prop_base).select_related('created_by', 'property').order_by('-created_at')[:10]
    merged = [
        {
            'icon': LeadActivity.TYPE_ICONS.get(a.activity_type, '💬'),
            'text': f'{a.lead.full_name}: {a.description}',
            'when': a.created_at,
            'url': f'/crm/leads/{a.lead_id}/',
        }
        for a in lead_activities
    ] + [
        {
            'icon': PropertyActivity.TYPE_ICONS.get(a.activity_type, '🏠'),
            'text': f'{a.property.title}: {a.description}',
            'when': a.created_at,
            'url': f'/crm/properties/{a.property_id}/',
        }
        for a in property_activities
    ]
    merged.sort(key=lambda x: x['when'], reverse=True)

    return {
        'range_key': range_key,
        'range_label': range_label,
        'range_choices': DASHBOARD_RANGE_CHOICES,
        'filter_agent': filter_agent,
        'agents_for_filter': (
            User.objects.filter(role=User.ROLE_AGENT, is_active=True).order_by('first_name', 'last_name')
            if request.user.is_crm_admin else None
        ),
        'kpis': kpis,
        'funnel': funnel,
        'pipeline': pipeline,
        'lead_quality': lead_quality,
        'submissions_snapshot': submissions_snapshot,
        'donut_rows': donut_rows,
        'total_sold_revenue_display': _pkr_millions(total_sold_revenue),
        'this_year': this_year,
        'recent_activities': merged[:8],
        'chart_data': {
            'donut': {
                'labels': [r['label'] for r in donut_rows],
                'values': [round(r['amount'] / 1_000_000, 2) for r in donut_rows],
                'colors': [r['color'] for r in donut_rows],
            },
            'revenue': {
                'labels': month_labels,
                'thisYear': this_year_data,
                'lastYear': last_year_data,
            },
        },
    }


@permission_required('dashboard')
def dashboard_view(request):
    today = timezone.localdate()
    performance = _agent_performance(today.year, today.month)
    context = {
        'user': request.user,
        'agent_performance': performance[:5],
    }
    context.update(_dashboard_data(request))
    return render(request, 'accounts/dashboard.html', context)


@permission_required('dashboard')
def dashboard_export_pdf(request):
    data = _dashboard_data(request)
    pdf_bytes = build_dashboard_pdf(data)
    filename = f"pie-dashboard-{data['range_key']}-{timezone.localdate().isoformat()}.pdf"
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@login_required
def activity_log(request):
    lead_base = _lead_qs(request)
    prop_base = Property.objects.all() if request.user.is_crm_admin else Property.objects.filter(created_by=request.user)

    lead_activities = LeadActivity.objects.filter(lead__in=lead_base).select_related('created_by', 'lead')
    property_activities = PropertyActivity.objects.filter(property__in=prop_base).select_related('created_by', 'property')
    merged = [
        {
            'icon': LeadActivity.TYPE_ICONS.get(a.activity_type, '💬'),
            'text': f'{a.lead.full_name}: {a.description}',
            'when': a.created_at,
            'url': f'/crm/leads/{a.lead_id}/',
            'who': a.created_by,
        }
        for a in lead_activities
    ] + [
        {
            'icon': PropertyActivity.TYPE_ICONS.get(a.activity_type, '🏠'),
            'text': f'{a.property.title}: {a.description}',
            'when': a.created_at,
            'url': f'/crm/properties/{a.property_id}/',
            'who': a.created_by,
        }
        for a in property_activities
    ]
    merged.sort(key=lambda x: x['when'], reverse=True)
    paginator = Paginator(merged, 30)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'accounts/activity_log.html', {'page_obj': page_obj})


@login_required
def agent_performance_list(request):
    today = timezone.localdate()
    try:
        year = int(request.GET.get('year', today.year))
        month = int(request.GET.get('month', today.month))
    except ValueError:
        year, month = today.year, today.month
    if month < 1 or month > 12:
        month = today.month
    performance = _agent_performance(year, month)
    return render(request, 'accounts/agent_performance.html', {
        'performance': performance,
        'year': year,
        'month': month,
        'month_label': AgentTarget.MONTH_NAMES[month],
        'month_choices': list(enumerate(AgentTarget.MONTH_NAMES))[1:],
        'year_choices': range(today.year - 2, today.year + 2),
    })


@admin_required
@require_POST
def set_agent_target(request):
    agent = get_object_or_404(User, pk=request.POST.get('agent_id'), role=User.ROLE_AGENT)
    try:
        year = int(request.POST.get('year'))
        month = int(request.POST.get('month'))
    except (TypeError, ValueError):
        return redirect('agent_performance')
    try:
        deals_target = int(request.POST.get('deals_target') or 0)
    except ValueError:
        deals_target = 0
    try:
        revenue_target = Decimal(request.POST.get('revenue_target') or 0)
    except InvalidOperation:
        revenue_target = Decimal('0')
    AgentTarget.objects.update_or_create(
        agent=agent, year=year, month=month,
        defaults={'deals_target': deals_target, 'revenue_target': revenue_target, 'set_by': request.user},
    )
    return redirect(f"{reverse('agent_performance')}?year={year}&month={month}")


# ── Properties ────────────────────────────────────────────────────────────────

@login_required
def property_list(request):
    base = Property.objects.filter(show_to_affiliates=True) if request.user.is_affiliate else Property.objects.all()
    qs = base.prefetch_related('images')

    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '')
    ptype = request.GET.get('type', '')
    city = request.GET.get('city', '')
    location = request.GET.get('location', '')

    if q:
        qs = qs.filter(Q(title__icontains=q) | Q(city__icontains=q) | Q(location__icontains=q))
    if status:
        qs = qs.filter(status=status)
    if ptype:
        qs = qs.filter(property_type=ptype)
    if city:
        qs = qs.filter(city__icontains=city)
    if location:
        qs = qs.filter(location__icontains=location)

    total = base.count()
    active = base.filter(status=Property.STATUS_ACTIVE).count()
    sold = base.filter(status=Property.STATUS_SOLD).count()
    inactive = base.filter(status=Property.STATUS_INACTIVE).count()

    return render(request, 'accounts/property_listing.html', {
        'properties': qs,
        'total': total,
        'active': active,
        'sold': sold,
        'inactive': inactive,
        'filters': {'q': q, 'status': status, 'type': ptype, 'city': city, 'location': location},
    })


@login_required
def property_create(request):
    form = PropertyForm(request.POST or None, user=request.user)
    if request.method == 'POST' and form.is_valid():
        prop = form.save(commit=False)
        prop.created_by = request.user
        prop.save()
        _upload_images(request.FILES, prop)
        PropertyActivity.objects.create(
            property=prop,
            activity_type=PropertyActivity.TYPE_CREATED,
            description=f'Property listed by {request.user.get_full_name() or request.user.email}.',
            created_by=request.user,
        )
        notify_new_listing(prop)
        return redirect('property_view', pk=prop.pk)
    return render(request, 'accounts/property_create.html', {
        'form': form,
        'blocks': Block.objects.all(),
    })


@login_required
def property_view(request, pk):
    prop = get_object_or_404(
        Property.objects.prefetch_related('images', 'documents', 'activities__created_by').select_related('customer', 'created_by', 'block'),
        pk=pk,
    )
    if request.user.is_affiliate and not prop.show_to_affiliates:
        return render(request, 'accounts/403.html', status=403)
    can_see_customer = request.user.is_crm_admin or request.user == prop.created_by
    return render(request, 'accounts/property_view.html', {
        'property': prop,
        'can_see_customer': can_see_customer,
    })


# Fields whose edits aren't announced on WhatsApp: price and status have their own templates,
# and the customer is private client information.
_PROP_FIELDS_NOT_ANNOUNCED = {'price', 'status', 'customer', 'sold_at'}


def _prop_field_display(prop, name):
    """Human-readable value of a Property field for change alerts, or None for non-model form fields."""
    try:
        field = prop._meta.get_field(name)
    except Exception:
        return None
    if field.choices:
        return getattr(prop, f'get_{name}_display')() or '-'
    value = getattr(prop, name, None)
    if isinstance(value, bool):
        return 'Yes' if value else 'No'
    if isinstance(value, (list, tuple)):
        return ', '.join(map(str, value)) or '-'
    return '-' if value in (None, '') else str(value)


def _prop_field_label(name):
    return str(Property._meta.get_field(name).verbose_name).capitalize()


@login_required
def property_update(request, pk):
    prop = get_object_or_404(
        Property.objects.prefetch_related('images', 'documents'), pk=pk,
    )
    old_status = prop.status
    old_status_label = prop.get_status_display()
    old_price, old_price_label = prop.price, prop.price_display()
    form = PropertyForm(request.POST or None, instance=prop, user=request.user)
    # Snapshot before is_valid(), which writes the submitted values onto `prop`.
    before = {name: _prop_field_display(prop, name) for name in form.fields if name not in _PROP_FIELDS_NOT_ANNOUNCED}
    if request.method == 'POST' and form.is_valid():
        form.save()
        if prop.status == Property.STATUS_SOLD and old_status != Property.STATUS_SOLD:
            prop.sold_at = timezone.now()
            prop.save(update_fields=['sold_at'])
        if prop.price != old_price:
            notify_price_change(prop, old_price_label)
        if prop.status != old_status:
            notify_status_change(prop, old_status_label)
        changed = [(name, old, _prop_field_display(prop, name)) for name, old in before.items()
                   if old is not None and _prop_field_display(prop, name) != old]
        if len(changed) == 1:
            name, old, new = changed[0]
            notify_listing_modified(prop, _prop_field_label(name), old[:60], new[:60])
        elif changed:
            labels = [_prop_field_label(n) for n, _, _ in changed]
            notify_listing_modified(prop, ', '.join(labels[:4]) + (f' +{len(labels) - 4} more' if len(labels) > 4 else ''),
                                    'See CRM', f'{len(labels)} fields updated')
        _upload_images(request.FILES, prop)
        PropertyActivity.objects.create(
            property=prop,
            activity_type=PropertyActivity.TYPE_UPDATED,
            description=f'Property details updated by {request.user.get_full_name() or request.user.email}.',
            created_by=request.user,
        )
        return redirect('property_view', pk=prop.pk)
    return render(request, 'accounts/property_update.html', {
        'form': form,
        'property': prop,
        'blocks': Block.objects.all(),
    })


@login_required
def property_delete(request, pk):
    prop = get_object_or_404(Property, pk=pk)
    if request.method == 'POST':
        prop.delete()
        return redirect('property_list')
    return render(request, 'accounts/property_confirm_delete.html', {'property': prop})


@login_required
def property_set_status(request, pk):
    if request.method == 'POST':
        prop = get_object_or_404(Property, pk=pk)
        new_status = request.POST.get('status')
        if new_status in (Property.STATUS_ACTIVE, Property.STATUS_INACTIVE, Property.STATUS_SOLD) and new_status != prop.status:
            old_display = prop.get_status_display()
            prop.status = new_status
            if new_status == Property.STATUS_SOLD:
                prop.sold_at = timezone.now()
            prop.save()
            PropertyActivity.objects.create(
                property=prop,
                activity_type=PropertyActivity.TYPE_STATUS,
                description=f'Status changed from {old_display} to {prop.get_status_display()} by {request.user.get_full_name() or request.user.email}.',
                created_by=request.user,
            )
            notify_status_change(prop, old_display)
    return redirect(request.POST.get('next', 'property_list'))


@login_required
def property_image_delete(request, pk):
    img = get_object_or_404(PropertyImage, pk=pk)
    prop_pk = img.property.pk
    if request.method == 'POST':
        img.delete()
    next_url = request.GET.get('next') or request.POST.get('next')
    return redirect(next_url) if next_url else redirect('property_update', pk=prop_pk)


@login_required
@require_POST
def property_add_document(request, pk):
    prop = get_object_or_404(Property, pk=pk)
    title = request.POST.get('title', '').strip()
    doc_type = request.POST.get('document_type') or PropertyDocument.TYPE_OTHER
    f = request.FILES.get('file')
    if title and f:
        result = cloudinary.uploader.upload(f, folder='pie-crm/documents', resource_type='auto')
        doc = PropertyDocument.objects.create(
            property=prop,
            document_type=doc_type,
            title=title,
            file_url=result['secure_url'],
            uploaded_by=request.user,
        )
        PropertyActivity.objects.create(
            property=prop,
            activity_type=PropertyActivity.TYPE_DOCUMENT,
            description=f'{doc.get_document_type_display()} "{doc.title}" uploaded by {request.user.get_full_name() or request.user.email}.',
            created_by=request.user,
        )
        notify_listing_modified(prop, 'Documents', '-', f'{doc.get_document_type_display()} "{doc.title}" uploaded')
    next_url = request.GET.get('next') or request.POST.get('next')
    return redirect(next_url) if next_url else redirect('property_update', pk=prop.pk)


@login_required
@require_POST
def property_document_delete(request, pk):
    doc = get_object_or_404(PropertyDocument, pk=pk)
    prop = doc.property
    title = doc.title
    doc.delete()
    PropertyActivity.objects.create(
        property=prop,
        activity_type=PropertyActivity.TYPE_DOCUMENT,
        description=f'Document "{title}" removed by {request.user.get_full_name() or request.user.email}.',
        created_by=request.user,
    )
    next_url = request.GET.get('next') or request.POST.get('next')
    return redirect(next_url) if next_url else redirect('property_update', pk=prop.pk)


# ── Property Submissions (website "List My Property" / "Property Evaluation") ──

@permission_required('submissions_view')
def property_submission_list(request):
    qs = PropertySubmission.objects.select_related('assigned_to', 'converted_property').all()

    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '')
    submission_type = request.GET.get('type', '')

    if q:
        qs = qs.filter(Q(full_name__icontains=q) | Q(phone__icontains=q) | Q(city__icontains=q))
    if status:
        qs = qs.filter(status=status)
    if submission_type:
        qs = qs.filter(submission_type=submission_type)

    total = PropertySubmission.objects.count()
    pending = PropertySubmission.objects.filter(status=PropertySubmission.STATUS_PENDING).count()
    listed = PropertySubmission.objects.filter(status=PropertySubmission.STATUS_LISTED).count()
    evaluations = PropertySubmission.objects.filter(submission_type=PropertySubmission.TYPE_EVALUATION).count()

    return render(request, 'accounts/property_submissions.html', {
        'submissions': qs,
        'total': total,
        'pending': pending,
        'listed': listed,
        'evaluations': evaluations,
        'filters': {'q': q, 'status': status, 'type': submission_type},
    })


@permission_required('submissions_view')
def property_submission_detail(request, pk):
    submission = get_object_or_404(
        PropertySubmission.objects.select_related('assigned_to', 'converted_property').prefetch_related('images'),
        pk=pk,
    )
    return render(request, 'accounts/property_submission_detail.html', {
        'submission': submission,
        'agents': User.objects.filter(is_active=True).exclude(role=User.ROLE_AFFILIATE),
    })


@permission_required('submissions_manage')
@require_POST
def property_submission_update(request, pk):
    submission = get_object_or_404(PropertySubmission, pk=pk)
    status = request.POST.get('status', '').strip()
    if status in dict(PropertySubmission.STATUS_CHOICES):
        submission.status = status
    submission.internal_notes = request.POST.get('internal_notes', '').strip()
    agent_id = request.POST.get('assigned_to', '').strip()
    submission.assigned_to = User.objects.filter(pk=agent_id).first() if agent_id else None

    mark_payment = request.POST.get('mark_payment', '').strip()
    if mark_payment == 'paid':
        submission.payment_status = PropertySubmission.PAYMENT_PAID
    elif mark_payment == 'failed':
        submission.payment_status = PropertySubmission.PAYMENT_FAILED

    submission.save()
    messages.success(request, 'Submission updated.')
    return redirect('property_submission_detail', pk=pk)


@login_required
@require_POST
def property_submission_set_evaluation(request, pk):
    """Propose or edit an evaluation range. Any logged-in user can do this; an admin's
    save is auto-approved, anyone else's save goes to pending admin approval."""
    submission = get_object_or_404(PropertySubmission, pk=pk)
    eval_min = _decimal_or_none(request.POST.get('evaluation_min'))
    eval_max = _decimal_or_none(request.POST.get('evaluation_max'))
    if eval_min is None or eval_max is None:
        messages.error(request, 'Enter both a minimum and maximum evaluation value.')
        return redirect('property_submission_detail', pk=pk)
    if eval_min > eval_max:
        eval_min, eval_max = eval_max, eval_min

    submission.evaluation_min = eval_min
    submission.evaluation_max = eval_max
    submission.evaluation_notes = request.POST.get('evaluation_notes', '').strip()
    submission.evaluated_by = request.user

    if request.user.is_crm_admin:
        submission.evaluation_status = PropertySubmission.EVAL_STATUS_APPROVED
        submission.evaluation_approved_by = request.user
        submission.evaluation_approved_at = timezone.now()
        messages.success(request, 'Evaluation saved and approved.')
    else:
        submission.evaluation_status = PropertySubmission.EVAL_STATUS_PENDING
        submission.evaluation_approved_by = None
        submission.evaluation_approved_at = None
        messages.success(request, 'Evaluation saved — an admin needs to approve it before it can be sent.')

    if submission.status == PropertySubmission.STATUS_PENDING:
        submission.status = PropertySubmission.STATUS_EVALUATED

    submission.save()
    return redirect('property_submission_detail', pk=pk)


@admin_required
@require_POST
def property_submission_approve_evaluation(request, pk):
    submission = get_object_or_404(PropertySubmission, pk=pk)
    if submission.evaluation_status == PropertySubmission.EVAL_STATUS_PENDING:
        submission.evaluation_status = PropertySubmission.EVAL_STATUS_APPROVED
        submission.evaluation_approved_by = request.user
        submission.evaluation_approved_at = timezone.now()
        submission.save()
        messages.success(request, 'Evaluation approved.')
    return redirect('property_submission_detail', pk=pk)


@permission_required('submissions_manage')
@require_POST
def property_submission_send_evaluation(request, pk):
    submission = get_object_or_404(PropertySubmission, pk=pk)
    if submission.evaluation_status != PropertySubmission.EVAL_STATUS_APPROVED:
        messages.error(request, 'This evaluation needs admin approval before it can be sent.')
        return redirect('property_submission_detail', pk=pk)
    if not submission.email:
        messages.error(request, "This submission doesn't have an email address on file — can't send.")
        return redirect('property_submission_detail', pk=pk)

    html_body = render_to_string('emails/property_evaluation.html', {
        'full_name': submission.full_name,
        'property_type': submission.get_property_type_display(),
        'city': submission.city,
        'location': submission.location,
        'bedrooms': submission.bedrooms,
        'bathrooms': submission.bathrooms,
        'area_size': submission.area_size,
        'area_unit': submission.get_area_unit_display(),
        'evaluation_min': submission.evaluation_min,
        'evaluation_max': submission.evaluation_max,
        'evaluation_notes': submission.evaluation_notes,
        'reference_code': submission.reference_code(),
        'listing_url': request.build_absolute_uri(reverse('website_listing')),
        'logo_url': _public_url(request, '/static/website/images/pie-logo-light.png'),
    })

    try:
        send_html_email(
            submission.email,
            f'Your Property Evaluation from PIE Real Estate — {submission.reference_code()}',
            html_body,
        )
    except EmailNotConfigured:
        messages.error(request, 'Email is not set up yet — add SMTP details in Settings first.')
        return redirect('property_submission_detail', pk=pk)
    except EmailSendError as exc:
        messages.error(request, f"Couldn't send the email — {exc}")
        return redirect('property_submission_detail', pk=pk)

    submission.evaluation_sent_at = timezone.now()
    submission.save(update_fields=['evaluation_sent_at', 'updated_at'])
    messages.success(request, f'Evaluation emailed to {submission.email}.')
    return redirect('property_submission_detail', pk=pk)


@permission_required('submissions_manage')
def property_submission_convert(request, pk):
    submission = get_object_or_404(PropertySubmission.objects.prefetch_related('images'), pk=pk)
    if submission.converted_property_id:
        return redirect('property_view', pk=submission.converted_property_id)

    initial = {
        'title': f'{submission.get_property_type_display()} in {submission.location or submission.city}',
        'property_type': submission.property_type,
        'listing_type': submission.purpose or Property.LISTING_SALE,
        'price': submission.asking_price,
        'area_size': submission.area_size,
        'area_unit': submission.area_unit,
        'bedrooms': submission.bedrooms,
        'bathrooms': submission.bathrooms,
        'city': submission.city,
        'location': submission.location,
        'address': submission.location or submission.city,
        'description': submission.description,
    }
    if submission.wants_featured and submission.payment_status == PropertySubmission.PAYMENT_PAID:
        initial['badge'] = Property.BADGE_FEATURED
    form = PropertyForm(request.POST or None, initial=initial, user=request.user)

    if request.method == 'POST' and form.is_valid():
        prop = form.save(commit=False)
        prop.created_by = request.user
        prop.save()
        for img in submission.images.all():
            PropertyImage.objects.create(property=prop, image=img.image_url, is_primary=not prop.images.exists())
        _upload_images(request.FILES, prop)
        submission.converted_property = prop
        submission.status = PropertySubmission.STATUS_LISTED
        submission.save(update_fields=['converted_property', 'status', 'updated_at'])
        PropertyActivity.objects.create(
            property=prop,
            activity_type=PropertyActivity.TYPE_CREATED,
            description=f'Property created from submission {submission.reference_code()} by {request.user.get_full_name() or request.user.email}.',
            created_by=request.user,
        )
        notify_new_listing(prop)
        messages.success(request, f'Property created and listed from submission {submission.reference_code()}.')
        return redirect('property_view', pk=prop.pk)

    return render(request, 'accounts/property_submission_convert.html', {
        'form': form,
        'submission': submission,
        'blocks': Block.objects.all(),
    })


# ── Web Push ──────────────────────────────────────────────────────────────────

def web_manifest(request):
    """Web app manifest that makes the CRM installable ("Install app" on the login page)."""
    icons = '/static/website/images/'
    return JsonResponse({
        'id': '/crm/',
        'name': 'PIE CRM — Real Estate & Marketing',
        'short_name': 'PIE CRM',
        'description': 'Leads, listings and deals for the PIE Real Estate team.',
        'start_url': '/crm/',
        'scope': '/crm/',
        'display': 'standalone',
        'orientation': 'any',
        'background_color': '#0d1b3e',
        'theme_color': '#0d1b3e',
        'icons': [
            {'src': f'{icons}pie-app-192.png', 'sizes': '192x192', 'type': 'image/png', 'purpose': 'any'},
            {'src': f'{icons}pie-app-512.png', 'sizes': '512x512', 'type': 'image/png', 'purpose': 'any'},
            {'src': f'{icons}pie-app-maskable-512.png', 'sizes': '512x512', 'type': 'image/png', 'purpose': 'maskable'},
        ],
    }, content_type='application/manifest+json')


def service_worker(request):
    """Serve the service worker JS from a template so it can use Django variables."""
    from django.template.loader import render_to_string
    from django.http import HttpResponse
    content = render_to_string('sw.js', {}, request=request)
    return HttpResponse(content, content_type='application/javascript')


@login_required
@require_POST
def push_subscribe(request):
    try:
        data = json.loads(request.body)
        endpoint = data['endpoint']
        p256dh = data['keys']['p256dh']
        auth = data['keys']['auth']
        PushSubscription.objects.update_or_create(
            endpoint=endpoint,
            defaults={'user': request.user, 'p256dh': p256dh, 'auth': auth},
        )
        return JsonResponse({'status': 'subscribed'})
    except (KeyError, json.JSONDecodeError):
        return JsonResponse({'error': 'invalid payload'}, status=400)


@login_required
@require_POST
def push_unsubscribe(request):
    try:
        data = json.loads(request.body)
        PushSubscription.objects.filter(endpoint=data.get('endpoint', '')).delete()
        return JsonResponse({'status': 'unsubscribed'})
    except json.JSONDecodeError:
        return JsonResponse({'error': 'invalid payload'}, status=400)


# ── Team management ───────────────────────────────────────────────────────────

@admin_required
def team_list(request):
    members = User.objects.exclude(role=User.ROLE_AFFILIATE).select_related('assigned_role').order_by('first_name', 'last_name')
    return render(request, 'accounts/teams.html', {'members': members})


@admin_required
def team_member_create(request):
    form = TeamMemberCreateForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        user = form.save()
        photo = request.FILES.get('photo')
        if photo:
            result = cloudinary.uploader.upload(photo, folder='pie-crm/team', resource_type='image')
            user.photo = result['secure_url']
            user.save(update_fields=['photo'])
        return redirect('team_list')
    return render(request, 'accounts/team_member_form.html', {'form': form, 'action': 'Add Member'})


@admin_required
def team_member_update(request, pk):
    member = get_object_or_404(User, pk=pk)
    form = TeamMemberUpdateForm(request.POST or None, instance=member)
    if request.method == 'POST' and form.is_valid():
        user = form.save()
        photo = request.FILES.get('photo')
        if photo:
            result = cloudinary.uploader.upload(photo, folder='pie-crm/team', resource_type='image')
            user.photo = result['secure_url']
            user.save(update_fields=['photo'])
        return redirect('team_list')
    return render(request, 'accounts/team_member_form.html', {
        'form': form, 'member': member, 'action': 'Edit Member',
    })


@admin_required
@require_POST
def team_member_toggle_website(request, pk):
    member = get_object_or_404(User.objects.exclude(role=User.ROLE_AFFILIATE), pk=pk)
    member.show_on_website = not member.show_on_website
    member.save(update_fields=['show_on_website'])
    return redirect('team_list')


@admin_required
def team_member_delete(request, pk):
    member = get_object_or_404(User, pk=pk)
    if request.method == 'POST':
        member.delete()
        return redirect('team_list')
    return render(request, 'accounts/team_confirm_delete.html', {'member': member})


# ── Affiliates ─────────────────────────────────────────────────────────────────
# Affiliates work for an individual agent, not the company — they're a distinct User
# role gated by AffiliateAccessMiddleware rather than the normal permission system.

@permission_required('affiliates_view')
def affiliate_list(request):
    if request.user.is_crm_admin:
        affiliates = User.objects.filter(role=User.ROLE_AFFILIATE).select_related('invited_by').order_by('-date_joined')
    elif request.user.role == User.ROLE_AGENT or request.user.role == User.ROLE_MANAGER:
        affiliates = User.objects.filter(role=User.ROLE_AFFILIATE, invited_by=request.user).order_by('-date_joined')
    else:
        return render(request, 'accounts/403.html', status=403)
    return render(request, 'accounts/affiliates.html', {
        'affiliates': affiliates,
        'pending_count': affiliates.filter(affiliate_status=User.AFFILIATE_STATUS_PENDING).count(),
        'approved_count': affiliates.filter(affiliate_status=User.AFFILIATE_STATUS_APPROVED).count(),
    })


@permission_required('affiliates_manage')
def affiliate_invite(request):
    if request.user.role not in (User.ROLE_AGENT, User.ROLE_MANAGER) and not request.user.is_crm_admin:
        return render(request, 'accounts/403.html', status=403)
    form = AffiliateInviteForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        affiliate = form.save(commit=False)
        affiliate.invited_by = request.user
        affiliate.save()
        messages.success(
            request,
            f'{affiliate.get_full_name()} has been invited and is awaiting admin approval. '
            f'Share their email and the password you set with them directly.',
        )
        return redirect('affiliate_list')
    return render(request, 'accounts/affiliate_invite_form.html', {'form': form})


@admin_required
@require_POST
def affiliate_set_status(request, pk):
    affiliate = get_object_or_404(User, pk=pk, role=User.ROLE_AFFILIATE)
    new_status = request.POST.get('status')
    if new_status == User.AFFILIATE_STATUS_APPROVED:
        affiliate.affiliate_status = User.AFFILIATE_STATUS_APPROVED
        affiliate.is_active = True
        affiliate.save(update_fields=['affiliate_status', 'is_active'])
        notify_user(
            affiliate, 'Account Approved',
            'Your affiliate account has been approved — you can now log in.', '/crm/login/',
        )
        notify_affiliate_approved(affiliate)
        messages.success(request, f'{affiliate.get_full_name()} approved.')
    elif new_status == User.AFFILIATE_STATUS_REJECTED:
        affiliate.affiliate_status = User.AFFILIATE_STATUS_REJECTED
        affiliate.is_active = False
        affiliate.save(update_fields=['affiliate_status', 'is_active'])
        messages.success(request, f'{affiliate.get_full_name()} rejected.')
    return redirect('affiliate_list')


@login_required
@require_POST
def affiliate_remove(request, pk):
    affiliate = get_object_or_404(User, pk=pk, role=User.ROLE_AFFILIATE)
    if not (request.user.is_crm_admin or affiliate.invited_by_id == request.user.id):
        return render(request, 'accounts/403.html', status=403)
    affiliate.affiliate_status = User.AFFILIATE_STATUS_REJECTED
    affiliate.is_active = False
    affiliate.save(update_fields=['affiliate_status', 'is_active'])
    messages.success(request, f'{affiliate.get_full_name()} has been removed.')
    return redirect('affiliate_list')


@login_required
def affiliate_pending(request):
    if not request.user.is_affiliate:
        return redirect(_post_login_redirect(request.user))
    return render(request, 'accounts/affiliate_pending.html')


@login_required
def affiliate_home(request):
    if not request.user.is_affiliate:
        return redirect('dashboard')
    if not request.user.affiliate_approved:
        return redirect('affiliate_pending')
    properties = Property.objects.filter(show_to_affiliates=True)
    leads = Lead.objects.filter(collaborators=request.user).distinct()
    return render(request, 'accounts/affiliate_home.html', {
        'property_count': properties.count(),
        'lead_count': leads.count(),
        'recent_leads': leads.order_by('-updated_at')[:5],
        'sponsor': request.user.invited_by,
    })


@login_required
def change_password_view(request):
    form = ChangePasswordForm(request.POST or None, user=request.user)
    if request.method == 'POST' and form.is_valid():
        form.save()
        update_session_auth_hash(request, request.user)
        messages.success(request, 'Password updated.')
        return redirect(_post_login_redirect(request.user))
    return render(request, 'accounts/change_password.html', {'form': form})


# ── Role management ───────────────────────────────────────────────────────────

@admin_required
def role_list(request):
    roles = Role.objects.prefetch_related('members').all()
    return render(request, 'accounts/roles.html', {'roles': roles})


@admin_required
def role_create(request):
    form = RoleForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        form.save()
        return redirect('role_list')
    return render(request, 'accounts/role_form.html', {'form': form, 'action': 'Create Role'})


@admin_required
def role_update(request, pk):
    role = get_object_or_404(Role, pk=pk)
    form = RoleForm(request.POST or None, instance=role)
    if request.method == 'POST' and form.is_valid():
        form.save()
        return redirect('role_list')
    return render(request, 'accounts/role_form.html', {
        'form': form, 'role': role, 'action': 'Edit Role',
    })


@admin_required
def role_delete(request, pk):
    role = get_object_or_404(Role, pk=pk)
    if role.is_system:
        return redirect('role_list')
    if request.method == 'POST':
        role.delete()
        return redirect('role_list')
    return render(request, 'accounts/role_confirm_delete.html', {'role': role})


# ── Site Settings (admin only) ────────────────────────────────────────────────

@admin_required
def site_settings_view(request):
    settings_obj = SiteSettings.load()
    if request.method == 'POST':
        fee = _decimal_or_none(request.POST.get('featured_listing_fee'))
        if fee is not None:
            settings_obj.featured_listing_fee = fee
        settings_obj.safepay_environment = request.POST.get('safepay_environment', SiteSettings.ENV_SANDBOX)
        settings_obj.safepay_api_key = request.POST.get('safepay_api_key', '').strip()
        settings_obj.safepay_secret_key = request.POST.get('safepay_secret_key', '').strip()

        settings_obj.smtp_host = request.POST.get('smtp_host', '').strip()
        port = _int_or_none(request.POST.get('smtp_port'))
        if port:
            settings_obj.smtp_port = port
        settings_obj.smtp_username = request.POST.get('smtp_username', '').strip()
        settings_obj.smtp_password = request.POST.get('smtp_password', '').strip()
        settings_obj.smtp_use_tls = request.POST.get('smtp_use_tls') == 'true'
        settings_obj.from_email = request.POST.get('from_email', '').strip()
        for key, _ in SiteSettings.SOCIAL_NETWORKS:
            setattr(settings_obj, f'{key}_url', request.POST.get(f'{key}_url', '').strip())

        settings_obj.save()
        messages.success(request, 'Settings updated.')
        return redirect('site_settings')
    return render(request, 'accounts/site_settings.html', {'settings': settings_obj})


@admin_required
def customer_feedback_list(request):
    qs = CustomerFeedback.objects.select_related('agent')
    stats = qs.aggregate(total=Count('pk'), avg=Avg('rating'), recommend=Count('pk', filter=Q(recommend=CustomerFeedback.RECOMMEND_YES)))
    return render(request, 'accounts/customer_feedback.html', {
        'page_obj': Paginator(qs, 20).get_page(request.GET.get('page')),
        'total': stats['total'],
        'avg_rating': stats['avg'],
        'recommend_pct': round(stats['recommend'] * 100 / stats['total']) if stats['total'] else None,
    })


# ── Web Push ──────────────────────────────────────────────────────────────────

@login_required
@require_POST
def push_test(request):
    subs = list(PushSubscription.objects.filter(user=request.user))
    if not subs:
        return JsonResponse({'error': 'no subscription found — enable notifications first'}, status=404)
    sent = 0
    errors = []
    for sub in subs:
        ok, err = _send_push(sub, 'PIE Real Estate', 'Test notification works! ✓', '/crm/dashboard/')
        if ok:
            sent += 1
        elif err:
            errors.append(err)
    if sent == 0:
        return JsonResponse({'error': errors[0] if errors else 'send failed'}, status=500)
    return JsonResponse({'status': 'sent', 'count': sent})


# ── Notifications ────────────────────────────────────────────────────────────

@login_required
def notifications_list(request):
    notifications = request.user.notifications.all()
    return render(request, 'accounts/notifications.html', {'notifications': notifications})


@login_required
def notification_open(request, pk):
    notif = get_object_or_404(Notification, pk=pk, recipient=request.user)
    if not notif.is_read:
        notif.is_read = True
        notif.save(update_fields=['is_read'])
    return redirect(notif.url or 'dashboard')


@login_required
@require_POST
def notifications_mark_all_read(request):
    request.user.notifications.filter(is_read=False).update(is_read=True)
    next_url = request.POST.get('next') or request.META.get('HTTP_REFERER') or reverse('dashboard')
    return redirect(next_url)


@login_required
def notifications_feed(request):
    """Polled by the notification bell widget on every authenticated page."""
    notifications = request.user.notifications.all()[:10]
    return JsonResponse({
        'unread_count': request.user.notifications.filter(is_read=False).count(),
        'notifications': [
            {
                'id': n.pk,
                'title': n.title,
                'body': n.body,
                'url': n.url or reverse('dashboard'),
                'is_read': n.is_read,
                'created_at': n.created_at.isoformat(),
            }
            for n in notifications
        ],
    })


# ── Customers ─────────────────────────────────────────────────────────────────

@permission_required('customers_view')
def customer_list(request):
    if request.user.is_crm_admin:
        customers = Customer.objects.select_related('created_by').all()
    else:
        customers = Customer.objects.filter(created_by=request.user)
    return render(request, 'accounts/customers.html', {'customers': customers})


@permission_required('customers_view')
def customer_detail(request, pk):
    if request.user.is_crm_admin:
        customer = get_object_or_404(
            Customer.objects.select_related('created_by').prefetch_related(
                'properties__images', 'interested_in__images'
            ),
            pk=pk,
        )
    else:
        customer = get_object_or_404(
            Customer.objects.select_related('created_by').prefetch_related(
                'properties__images', 'interested_in__images'
            ),
            pk=pk, created_by=request.user,
        )
    return render(request, 'accounts/customer_detail.html', {'customer': customer})


def _parse_children_json(request):
    """The dynamic children editor in customer_form.html serializes its rows into a
    hidden 'children_json' input — parse and sanitize it into a plain list of dicts."""
    try:
        raw = json.loads(request.POST.get('children_json') or '[]')
    except (ValueError, TypeError):
        return []
    if not isinstance(raw, list):
        return []
    children = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or '').strip()[:100]
        if not name:
            continue
        children.append({
            'name': name,
            'age': str(item.get('age') or '').strip()[:10],
            'school': str(item.get('school') or '').strip()[:150],
            'class_grade': str(item.get('class_grade') or '').strip()[:50],
        })
    return children


def _parse_vehicles_json(request):
    """The dynamic vehicles editor in customer_form.html serializes its rows into a
    hidden 'vehicles_json' input — parse and sanitize it into a plain list of dicts."""
    try:
        raw = json.loads(request.POST.get('vehicles_json') or '[]')
    except (ValueError, TypeError):
        return []
    if not isinstance(raw, list):
        return []
    vehicles = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        vtype = str(item.get('type') or '').strip()[:30]
        if not vtype:
            continue
        vehicles.append({
            'type': vtype,
            'make': str(item.get('make') or '').strip()[:50],
            'model': str(item.get('model') or '').strip()[:50],
            'year': str(item.get('year') or '').strip()[:10],
        })
    return vehicles


@permission_required('customers_manage')
def customer_create(request):
    form = CustomerForm(request.POST or None, user=request.user)
    if request.method == 'POST' and form.is_valid():
        customer = form.save(commit=False)
        customer.created_by = request.user
        customer.children = _parse_children_json(request)
        customer.vehicles = _parse_vehicles_json(request)
        customer.save()
        form.save_m2m()
        next_url = request.GET.get('next')
        if next_url:
            return redirect(next_url)
        return redirect('customer_detail', pk=customer.pk)
    return render(request, 'accounts/customer_form.html', {'form': form, 'action': 'Add Customer'})


@permission_required('customers_manage')
def customer_update(request, pk):
    if request.user.is_crm_admin:
        customer = get_object_or_404(Customer, pk=pk)
    else:
        customer = get_object_or_404(Customer, pk=pk, created_by=request.user)
    form = CustomerForm(request.POST or None, instance=customer, user=request.user)
    if request.method == 'POST' and form.is_valid():
        customer = form.save(commit=False)
        customer.children = _parse_children_json(request)
        customer.vehicles = _parse_vehicles_json(request)
        customer.save()
        form.save_m2m()
        return redirect('customer_detail', pk=customer.pk)
    return render(request, 'accounts/customer_form.html', {'form': form, 'customer': customer, 'action': 'Edit Customer'})


@permission_required('customers_manage')
def customer_delete(request, pk):
    if request.user.is_crm_admin:
        customer = get_object_or_404(Customer, pk=pk)
    else:
        customer = get_object_or_404(Customer, pk=pk, created_by=request.user)
    if request.method == 'POST':
        customer.delete()
        return redirect('customer_list')
    return render(request, 'accounts/customer_confirm_delete.html', {'customer': customer})


# ── Block management ──────────────────────────────────────────────────────────

@admin_required
def block_list(request):
    form = BlockForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        form.save()
        return redirect('block_list')
    blocks = Block.objects.prefetch_related('required_documents')
    return render(request, 'accounts/blocks.html', {'blocks': blocks, 'form': form})


@admin_required
def block_delete(request, pk):
    block = get_object_or_404(Block, pk=pk)
    if request.method == 'POST':
        block.delete()
    return redirect('block_list')


@admin_required
def block_create_ajax(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed.'}, status=405)
    name = request.POST.get('name', '').strip()
    if not name:
        return JsonResponse({'error': 'Block name is required.'}, status=400)
    if Block.objects.filter(name__iexact=name).exists():
        return JsonResponse({'error': f'"{name}" already exists.'}, status=400)
    block = Block.objects.create(name=name)
    return JsonResponse({'id': block.pk, 'name': block.name})


@admin_required
@require_POST
def block_required_document_add(request, pk):
    block = get_object_or_404(Block, pk=pk)
    name = request.POST.get('name', '').strip()
    if name:
        BlockRequiredDocument.objects.get_or_create(block=block, name=name)
    return redirect('block_list')


@admin_required
@require_POST
def block_required_document_delete(request, pk):
    doc = get_object_or_404(BlockRequiredDocument, pk=pk)
    doc.delete()
    return redirect('block_list')


# ── Lead Management ────────────────────────────────────────────────────────────

def _auto_assign_agent():
    """Round-robin among active members (any role) with "can receive leads" ticked: the one handed a lead
    longest ago goes next. A newcomer gets one lead and then joins the rotation, rather than receiving a
    run of leads to catch up on lifetime totals. Unapproved affiliates are skipped: they can't open leads."""
    return (
        User.objects.filter(is_active=True, can_receive_leads=True)
        .exclude(Q(role=User.ROLE_AFFILIATE) & ~Q(affiliate_status=User.AFFILIATE_STATUS_APPROVED))
        .annotate(last_lead_at=Max('assigned_leads__created_at'))
        .order_by(F('last_lead_at').asc(nulls_first=True), 'id')
        .first()
    )


def _lead_qs(request):
    if request.user.is_crm_admin:
        return Lead.objects.select_related('assigned_to', 'created_by').prefetch_related('collaborators')
    return Lead.objects.filter(
        Q(created_by=request.user) | Q(assigned_to=request.user) | Q(collaborators=request.user)
    ).distinct().select_related('assigned_to', 'created_by').prefetch_related('collaborators')


def _build_whatsapp_share_url(request, lead, recommendations, note=None):
    """WhatsApp deep link sharing the lead's top matching properties, or '' if there's nothing to share."""
    if not (lead.phone and recommendations):
        return ''
    lines = [f"Hi {lead.full_name}! \U0001f44b Here are top properties from PIE Real Estate matching your requirements:\n"]
    if note:
        lines.append(note)
    for i, prop in enumerate(recommendations, 1):
        prop_url = request.build_absolute_uri(f'/properties/{prop.pk}/')
        price = f"PKR {prop.price:,.0f}" if prop.price else 'Price on request'
        details = f"  \U0001f4cd {prop.location}, {prop.city}\n  \U0001f4b0 {price}"
        if prop.bedrooms:
            details += f"\n  \U0001f6cf {prop.bedrooms} Bed"
        if prop.bathrooms:
            details += f" · \U0001f6bf {prop.bathrooms} Bath"
        if hasattr(prop, 'match_pct'):
            details += f"\n  ✓ {prop.match_pct}% match"
        details += f"\n  \U0001f517 {prop_url}"
        lines.append(f"*{i}. {prop.title}*\n{details}")
    lines.append("\nReady to schedule a viewing? Contact us anytime. — PIE Real Estate")
    message = "\n\n".join(lines)
    digits = _normalize_phone_digits(lead.phone)
    return f"https://wa.me/{digits}?text={quote(message)}"


def _advance_status(lead, target_status, user, note=None):
    """Move a lead forward to target_status only if it isn't already there or past it —
    used by auto-transitions so they never downgrade a lead that's already further along."""
    target_index = Lead.STATUS_ORDER.index(target_status)
    if lead.status_step_index() != -1 and lead.status_step_index() >= target_index:
        return
    old = lead.get_status_display()
    lead.status = target_status
    lead.save(update_fields=['status', 'lead_score', 'updated_at'])
    LeadActivity.objects.create(
        lead=lead,
        activity_type=LeadActivity.TYPE_STATUS,
        description=note or f'Status changed from {old} to {lead.get_status_display()}.',
        created_by=user,
    )


@login_required
def lead_list(request):
    qs = _lead_qs(request)

    status_filter = request.GET.get('status', '')
    source_filter = request.GET.get('source', '')
    type_filter = request.GET.get('lead_type', '')
    agent_filter = request.GET.get('agent', '')
    score_filter = request.GET.get('lead_score', '')
    search = request.GET.get('q', '').strip()

    if status_filter:
        qs = qs.filter(status=status_filter)
    if source_filter:
        qs = qs.filter(source=source_filter)
    if type_filter:
        qs = qs.filter(lead_type=type_filter)
    if agent_filter and request.user.is_crm_admin:
        qs = qs.filter(assigned_to_id=agent_filter)
    if score_filter:
        qs = qs.filter(lead_score=score_filter)
    if search:
        qs = qs.filter(
            Q(full_name__icontains=search) |
            Q(email__icontains=search) |
            Q(phone__icontains=search)
        )

    base_qs = _lead_qs(request)
    kpis = {
        'total': base_qs.count(),
        'received': base_qs.filter(status=Lead.STATUS_RECEIVED).count(),
        'contacted': base_qs.filter(status=Lead.STATUS_CONTACTED).count(),
        'negotiation': base_qs.filter(status=Lead.STATUS_NEGOTIATION).count(),
        'deal_closed': base_qs.filter(status=Lead.STATUS_DEAL_CLOSED).count(),
    }

    agents = User.objects.filter(is_active=True).exclude(role=User.ROLE_AFFILIATE) if request.user.is_crm_admin else None

    return render(request, 'accounts/leads.html', {
        'leads': qs,
        'kpis': kpis,
        'agents': agents,
        'status_choices': Lead.STATUS_CHOICES,
        'source_choices': Lead.SOURCE_CHOICES,
        'type_choices': Lead.TYPE_CHOICES,
        'score_choices': Lead.SCORE_CHOICES,
        'filters': {
            'status': status_filter,
            'source': source_filter,
            'lead_type': type_filter,
            'agent': agent_filter,
            'lead_score': score_filter,
            'q': search,
        },
    })


@login_required
def lead_create(request):
    form = LeadForm(request.POST or None, user=request.user)
    if request.method == 'POST' and form.is_valid():
        lead = form.save(commit=False)
        lead.created_by = request.user
        if not request.user.is_crm_admin:
            lead.assigned_to = request.user if request.user.can_receive_leads else _auto_assign_agent()
        elif not lead.assigned_to_id:
            lead.assigned_to = _auto_assign_agent()
        if lead.assigned_to_id and lead.status == Lead.STATUS_RECEIVED:
            lead.status = Lead.STATUS_ASSIGNED
        raw = request.POST.getlist('interested_in')
        lead.interested_in = raw
        lead.save()
        LeadActivity.objects.create(
            lead=lead,
            activity_type=LeadActivity.TYPE_CREATED,
            description=f'Lead created by {request.user.get_full_name() or request.user.email}.',
            created_by=request.user,
        )
        if lead.assigned_to_id and lead.assigned_to_id != request.user.id:
            notify_user(
                lead.assigned_to,
                'New Lead Assigned',
                f'{lead.full_name} has been assigned to you.',
                f'/crm/leads/{lead.pk}/',
            )
            notify_lead_assigned(lead)
        return redirect('lead_detail', pk=lead.pk)
    return render(request, 'accounts/lead_form.html', {
        'form': form, 'lead': None,
        'interest_choices': Lead.INTEREST_CHOICES,
    })


@login_required
def lead_detail(request, pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    recommendations = lead.get_recommended_properties(limit=5)
    activities = lead.activities.select_related('created_by').order_by('-created_at')
    documents = lead.documents.select_related('uploaded_by', 'requirement').order_by('-created_at')
    doc_form = LeadDocumentForm(lead=lead)
    document_progress = lead.document_progress()
    missing_documents = lead.missing_required_documents()
    negotiation_properties = Property.objects.filter(status=Property.STATUS_ACTIVE).select_related('block').order_by('title')

    collaborators = lead.collaborators.all()
    is_collaborator = any(c.pk == request.user.pk for c in collaborators)
    can_manage_collaborators = request.user.is_crm_admin or request.user == lead.created_by or request.user == lead.assigned_to
    existing_agent_ids = {c.pk for c in collaborators}
    if lead.assigned_to_id:
        existing_agent_ids.add(lead.assigned_to_id)
    if lead.created_by_id:
        existing_agent_ids.add(lead.created_by_id)
    if can_manage_collaborators:
        # Any active staff member, plus approved affiliates — admins can pull in any
        # affiliate, but a regular agent can only add an affiliate who was invited by
        # whoever this lead is assigned to (i.e. their own affiliate, or a teammate's).
        non_affiliate_q = ~Q(role=User.ROLE_AFFILIATE)
        if request.user.is_crm_admin:
            affiliate_q = Q(role=User.ROLE_AFFILIATE, affiliate_status=User.AFFILIATE_STATUS_APPROVED)
        else:
            affiliate_q = Q(
                role=User.ROLE_AFFILIATE, affiliate_status=User.AFFILIATE_STATUS_APPROVED,
                invited_by_id=lead.assigned_to_id,
            )
        eligible_agents = (
            User.objects.filter(is_active=True).exclude(pk__in=existing_agent_ids)
            .filter(non_affiliate_q | affiliate_q).order_by('first_name', 'last_name')
        )
    else:
        eligible_agents = User.objects.none()

    whatsapp_url = _build_whatsapp_share_url(request, lead, recommendations)
    latest_sends = {m.property_id: m for m in WhatsAppMessage.objects.filter(
        lead=lead, template_name='property_recommendation').order_by('created_at')}
    for prop in recommendations:
        prop.wa_msg = latest_sends.get(prop.pk)
    payments = lead.payments.select_related('recorded_by').all()
    total_paid = lead.total_paid()

    status_labels = dict(Lead.STATUS_CHOICES)
    steps = [
        {'key': key, 'label': status_labels[key], 'icon': Lead.STATUS_ICONS.get(key, '')}
        for key in Lead.STATUS_ORDER
    ]
    status_index = {key: i for i, key in enumerate(Lead.STATUS_ORDER)}

    return render(request, 'accounts/lead_detail.html', {
        'lead': lead,
        'recommendations': recommendations,
        'activities': activities,
        'documents': documents,
        'doc_form': doc_form,
        'document_progress': document_progress,
        'missing_documents': missing_documents,
        'negotiation_properties': negotiation_properties,
        'status_choices': Lead.STATUS_CHOICES,
        'can_edit': request.user.is_crm_admin or request.user == lead.created_by or request.user == lead.assigned_to or is_collaborator,
        'whatsapp_url': whatsapp_url,
        'collaborators': collaborators,
        'can_manage_collaborators': can_manage_collaborators,
        'eligible_agents': eligible_agents,
        'payments': payments,
        'total_paid': total_paid,
        'status_order': Lead.STATUS_ORDER,
        'status_step_index': lead.status_step_index(),
        'steps': steps,
        'status_index': status_index,
    })


@login_required
def lead_update(request, pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    old_status = lead.status
    old_status_label = lead.get_status_display()
    old_property_id = lead.property_id
    old_assigned_to_id = lead.assigned_to_id
    form = LeadForm(request.POST or None, instance=lead, user=request.user)
    if request.method == 'POST' and form.is_valid():
        updated = form.save(commit=False)
        if updated.assigned_to_id and not old_assigned_to_id and updated.status == Lead.STATUS_RECEIVED:
            updated.status = Lead.STATUS_ASSIGNED
        raw = request.POST.getlist('interested_in')
        updated.interested_in = raw
        updated.save()
        if updated.status != old_status:
            LeadActivity.objects.create(
                lead=updated,
                activity_type=LeadActivity.TYPE_STATUS,
                description=f'Status changed from {old_status_label} to {updated.get_status_display()}.',
                created_by=request.user,
            )
        if updated.assigned_to_id and updated.assigned_to_id != old_assigned_to_id:
            notify_user(
                updated.assigned_to,
                'New Lead Assigned',
                f'{updated.full_name} has been assigned to you.',
                f'/crm/leads/{updated.pk}/',
            )
            notify_lead_assigned(updated)
        on_lead_status_changed(updated, old_status)
        if updated.property_id and updated.property_id != old_property_id:
            LeadActivity.objects.create(
                lead=updated,
                activity_type=LeadActivity.TYPE_PROPERTY,
                description=f'Property "{updated.property.title}" linked to this lead by {request.user.get_full_name() or request.user.email}.',
                created_by=request.user,
            )
        return redirect('lead_detail', pk=lead.pk)
    return render(request, 'accounts/lead_form.html', {
        'form': form, 'lead': lead,
        'interest_choices': Lead.INTEREST_CHOICES,
    })
#new

@login_required
def lead_delete(request, pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    if request.method == 'POST':
        lead.delete()
        return redirect('lead_list')
    return render(request, 'accounts/lead_confirm_delete.html', {'lead': lead})


# ── Public lead intake API ────────────────────────────────────────────────────
# Called from outside the CRM (website forms, WhatsApp bot, property portals).
# Auth is a shared secret in the X-Api-Key header (settings.LEAD_API_KEY) — there
# is no per-caller identity, just a single key. Every field except full_name and
# phone is optional. On success the lead is auto-assigned round-robin to
# whichever active agent currently has the fewest leads, and that agent is
# notified in-CRM (and via web push, if subscribed).

def _decimal_or_none(value):
    if value in (None, ''):
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    # Must fit DecimalField(max_digits=14, decimal_places=2); NaN/Infinity/huge values become "not given".
    return d if d.is_finite() and abs(d) < Decimal('1e12') else None


def _int_or_none(value):
    if value in (None, ''):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@csrf_exempt
@require_POST
def lead_api_create(request):
    if request.headers.get('X-Api-Key') != settings.LEAD_API_KEY:
        return JsonResponse({'error': 'Invalid or missing API key.'}, status=401)

    # Never lose a lead: anything malformed is fixed up or kept verbatim in notes, never rejected.
    warnings = []
    raw_body = request.body.decode('utf-8', errors='replace')[:5000]
    if request.content_type in ('application/x-www-form-urlencoded', 'multipart/form-data'):
        data = request.POST
    else:  # JSON, whatever Content-Type the caller sent (some bots omit or mislabel it)
        try:
            data = json.loads(raw_body or '{}')
        except json.JSONDecodeError:
            data = None
        if not isinstance(data, dict):
            data = {'notes': f'Original API body (not valid JSON): {raw_body}'}
            warnings.append('Body was not a valid JSON object; it was saved in the lead notes.')

    phone = str(data.get('phone') or '').strip()
    if not phone:
        warnings.append('phone was missing; check the lead notes for contact details.')
    full_name = str(data.get('full_name') or '').strip()
    if not full_name:
        full_name = 'Unknown'
        warnings.append('full_name was missing; saved as "Unknown".')

    valid_sources = {s for s, _ in Lead.SOURCE_CHOICES}
    raw_source = str(data.get('source') or '').strip()
    source = raw_source.lower().replace(' ', '_') or 'website'
    if source not in valid_sources:
        source = 'chatbot'
        warnings.append(f'Unknown source "{raw_source}"; saved as "chatbot".')

    valid_types = {t for t, _ in Lead.TYPE_CHOICES}
    raw_type = str(data.get('lead_type') or '').strip()
    lead_type = raw_type.lower() or Lead.TYPE_BUYER
    if lead_type not in valid_types:
        lead_type = Lead.TYPE_BUYER
        warnings.append(f'Unknown lead_type "{raw_type}"; saved as "buyer".')

    raw_interests = data.get('interested_in') or []
    if isinstance(raw_interests, str):
        raw_interests = [raw_interests]
    valid_interests = {i for i, _ in Lead.INTEREST_CHOICES}
    interested_in = [i for i in raw_interests if i in valid_interests]

    # agent_phone is a hint, never a reason to drop the lead: if it doesn't match an active CRM user
    # (any format: 0300…, +92 300…, 0092 300…), the lead is still created and auto-assigned.
    agent_phone = str(data.get('agent_phone') or '').strip()
    preassigned_agent = None
    agent_phone_warning = None
    if agent_phone:
        key = re.sub(r'\D', '', agent_phone)[-10:]  # last 10 digits = PK mobile number without 0/92 prefix
        if len(key) == 10:
            preassigned_agent = next(
                (u for u in User.objects.filter(is_active=True, can_receive_leads=True).exclude(role=User.ROLE_AFFILIATE).exclude(phone='')
                 if re.sub(r'\D', '', u.phone)[-10:] == key),
                None,
            )
        if not preassigned_agent:
            agent_phone_warning = f'No active CRM user accepting leads found with phone {agent_phone}; lead was auto-assigned instead.'
            warnings.append(agent_phone_warning)

    lead = Lead(
        full_name=full_name[:150],
        phone=phone[:20],
        alternate_phone=str(data.get('alternate_phone') or '').strip()[:20],
        email=str(data.get('email') or '').strip()[:254],
        lead_type=lead_type,
        source=source,
        interested_in=interested_in,
        area_preferences=str(data.get('area_preferences') or '').strip()[:500],
        budget_min=_decimal_or_none(data.get('budget_min')),
        budget_max=_decimal_or_none(data.get('budget_max')),
        bedrooms_min=_int_or_none(data.get('bedrooms_min')),
        bedrooms_max=_int_or_none(data.get('bedrooms_max')),
        bathrooms_min=_int_or_none(data.get('bathrooms_min')),
        bathrooms_max=_int_or_none(data.get('bathrooms_max')),
        area_sqft_min=_int_or_none(data.get('area_sqft_min')),
        area_sqft_max=_int_or_none(data.get('area_sqft_max')),
        other_requirements=str(data.get('other_requirements') or '').strip(),
        notes=str(data.get('notes') or '').strip(),
    )
    lead.assigned_to = preassigned_agent or _auto_assign_agent()
    try:
        with transaction.atomic():
            lead.save()
    except Exception:
        # Last resort (e.g. an out-of-range budget): save the essentials and keep the full payload in notes.
        logger.exception('Lead API: full save failed, saving minimal lead for %s', phone)
        raw = raw_body or json.dumps(data.dict() if hasattr(data, 'dict') else data, default=str)[:5000]
        lead = Lead(full_name=full_name[:150], phone=phone[:20], source=source, lead_type=lead_type,
                    assigned_to=lead.assigned_to, notes=f'Saved with essentials only. Original API payload: {raw}')
        lead.save()
        warnings.append('Some fields could not be saved; the full original payload is in the lead notes.')

    agent = lead.assigned_to
    try:
        if preassigned_agent:
            assignment_note = f' Already assigned to {agent.get_full_name()} (per agent_phone).'
        elif agent_phone_warning and agent:
            assignment_note = f' agent_phone {agent_phone} matched no active CRM user accepting leads; auto-assigned to {agent.get_full_name()}.'
        elif agent:
            assignment_note = f' Auto-assigned to {agent.get_full_name()}.'
        else:
            assignment_note = ' No active agent available to assign.'
        LeadActivity.objects.create(
            lead=lead,
            activity_type=LeadActivity.TYPE_CREATED,
            description=f'Lead received via API (source: {lead.get_source_display()}).{assignment_note}'
                        + ''.join(f' {w}' for w in warnings if w != agent_phone_warning),
        )
        if agent:
            notify_user(
                agent,
                'New Lead Assigned',
                f'{lead.full_name} ({lead.get_source_display()}) has been assigned to you.',
                f'/crm/leads/{lead.pk}/',
            )
            notify_lead_assigned(lead)
    except Exception:
        logger.exception('Lead API: lead %s saved, but activity/notification failed', lead.pk)

    return JsonResponse({
        'id': lead.pk,
        'full_name': lead.full_name,
        'phone': lead.phone,
        'status': lead.status,
        'lead_score': lead.lead_score,
        'assigned_agent': {
            'name': agent.get_full_name(),
            'phone': agent.phone,
            'assignment': 'explicit' if preassigned_agent else 'auto',
        } if agent else None,
        **({'warning': ' '.join(warnings)} if warnings else {}),
    }, status=201)


@login_required
def lead_check_phone(request):
    """Reveal only whether a lead already exists for this phone number and who owns it —
    used so an agent can avoid creating a duplicate lead for a customer another agent already has."""
    raw = request.GET.get('phone', '').strip()
    digits = re.sub(r'\D', '', raw)
    if len(digits) < 6:
        return JsonResponse({'exists': False})

    found = None
    for lead in Lead.objects.select_related('assigned_to', 'created_by').all():
        for candidate in (lead.phone, lead.alternate_phone):
            if candidate and re.sub(r'\D', '', candidate) == digits:
                found = lead
                break
        if found:
            break

    if not found:
        return JsonResponse({'exists': False})

    owner = found.assigned_to or found.created_by
    can_access = (
        request.user.is_crm_admin or
        found.created_by_id == request.user.id or
        found.assigned_to_id == request.user.id or
        found.collaborators.filter(pk=request.user.id).exists()
    )
    return JsonResponse({
        'exists': True,
        'assigned_to': owner.get_full_name() if owner else 'Unassigned',
        'status': found.get_status_display(),
        'lead_id': found.pk if can_access else None,
    })


@login_required
@require_POST
def lead_add_collaborator(request, pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    can_manage = request.user.is_crm_admin or request.user == lead.created_by or request.user == lead.assigned_to
    if can_manage:
        agent = User.objects.filter(pk=request.POST.get('agent_id'), is_active=True).first()
        is_eligible = agent and (
            agent.role != User.ROLE_AFFILIATE
            or (agent.affiliate_approved and (request.user.is_crm_admin or agent.invited_by_id == lead.assigned_to_id))
        )
        if agent and agent != lead.assigned_to and is_eligible:
            lead.collaborators.add(agent)
            LeadActivity.objects.create(
                lead=lead,
                activity_type=LeadActivity.TYPE_COLLABORATOR,
                description=f'{agent.get_full_name()} added as a collaborator by {request.user.get_full_name() or request.user.email}.',
                created_by=request.user,
            )
    return redirect('lead_detail', pk=pk)


@login_required
@require_POST
def lead_remove_collaborator(request, pk, user_pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    can_manage = request.user.is_crm_admin or request.user == lead.created_by or request.user == lead.assigned_to
    if can_manage:
        agent = get_object_or_404(User, pk=user_pk)
        lead.collaborators.remove(agent)
        LeadActivity.objects.create(
            lead=lead,
            activity_type=LeadActivity.TYPE_COLLABORATOR,
            description=f'{agent.get_full_name()} removed as a collaborator by {request.user.get_full_name() or request.user.email}.',
            created_by=request.user,
        )
    return redirect('lead_detail', pk=pk)


@login_required
@require_POST
def lead_add_note(request, pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    note = request.POST.get('note', '').strip()
    if note:
        LeadActivity.objects.create(
            lead=lead,
            activity_type=LeadActivity.TYPE_NOTE,
            description=note,
            created_by=request.user,
        )
    return redirect('lead_detail', pk=pk)


def _is_pdf_or_image(f):
    return f.content_type == 'application/pdf' or f.content_type.startswith('image/')


@login_required
@require_POST
def lead_add_document(request, pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    form = LeadDocumentForm(request.POST, lead=lead)
    f = request.FILES.get('file')
    if form.is_valid():
        if not (f and _is_pdf_or_image(f)):
            messages.error(request, 'Upload a PDF or image file for this document.')
            return redirect('lead_detail', pk=pk)
        doc = form.save(commit=False)
        result = cloudinary.uploader.upload(f, folder='pie-crm/documents', resource_type='auto')
        doc.file_url = result['secure_url']
        doc.lead = lead
        doc.uploaded_by = request.user
        doc.save()
        LeadActivity.objects.create(
            lead=lead,
            activity_type=LeadActivity.TYPE_DOCUMENT,
            description=f'{doc.get_document_type_display()} "{doc.title}" added.',
            created_by=request.user,
        )
        if doc.document_type == LeadDocument.TYPE_TOKEN_RECEIPT and doc.amount:
            lead.booking_amount = doc.amount
            lead.save(update_fields=['booking_amount', 'lead_score'])
    return redirect('lead_detail', pk=pk)


@login_required
@require_POST
def lead_status_update(request, pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    new_status = request.POST.get('status', '')
    valid = [s for s, _ in Lead.STATUS_CHOICES]
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    def fail(error):
        if is_ajax:
            return JsonResponse({'ok': False, 'error': error}, status=400)
        messages.error(request, error)
        return redirect('lead_detail', pk=pk)

    if new_status not in valid or new_status == lead.status:
        return redirect('lead_detail', pk=pk)

    update_fields = {'status', 'lead_score', 'updated_at'}

    # Visit Scheduled needs to know which property the visit is for.
    if new_status == Lead.STATUS_VISIT_SCHEDULED and not lead.property_id:
        prop = Property.objects.filter(pk=request.POST.get('property_id')).first()
        if not prop:
            return fail('Select the property being visited before scheduling a site visit.')
        lead.property = prop
        update_fields.add('property')
        LeadActivity.objects.create(
            lead=lead,
            activity_type=LeadActivity.TYPE_PROPERTY,
            description=f'Property "{prop.title}" linked to this lead by {request.user.get_full_name() or request.user.email}.',
            created_by=request.user,
        )

    # Deal Lost needs a reason.
    if new_status == Lead.STATUS_DEAL_LOST:
        reason = request.POST.get('lost_reason', '').strip()
        if not reason:
            return fail('Add a reason before marking this lead as Deal Lost.')
        lead.lost_reason = reason
        update_fields.add('lost_reason')

    # Anything past Documentation requires the block's mandatory documents to be complete.
    documentation_index = Lead.STATUS_ORDER.index(Lead.STATUS_DOCUMENTATION)
    target_index = Lead.STATUS_ORDER.index(new_status) if new_status in Lead.STATUS_ORDER else None
    if target_index is not None and target_index > documentation_index and not lead.documents_complete():
        missing = lead.missing_required_documents()
        names = ', '.join(d.name for d in missing)
        return fail(f"Add the required documents for this lead's property block first: {names}.")

    # Possession Complete (and beyond) requires the deal amount and commission to be fully paid.
    possession_index = Lead.STATUS_ORDER.index(Lead.STATUS_POSSESSION_COMPLETE)
    if target_index is not None and target_index >= possession_index and not lead.payments_complete():
        if not lead.deal_financials_set():
            return fail('Set the total deal amount and commission, and complete all payments, before marking possession complete.')
        return fail(
            f'Complete all payments before marking possession complete — remaining: '
            f'PKR {lead.deal_remaining():,.0f} (deal), PKR {lead.commission_remaining():,.0f} (commission).'
        )

    old = lead.get_status_display()
    old_status = lead.status
    is_contact_transition = new_status == Lead.STATUS_CONTACTED
    lead.status = new_status
    lead.save(update_fields=list(update_fields))
    LeadActivity.objects.create(
        lead=lead,
        activity_type=LeadActivity.TYPE_CONTACTED if is_contact_transition else LeadActivity.TYPE_STATUS,
        description=f'Status changed from {old} to {lead.get_status_display()}.',
        created_by=request.user,
    )
    on_lead_status_changed(lead, old_status)
    if is_ajax:
        return JsonResponse({'ok': True, 'status': lead.status, 'label': lead.get_status_display(), 'color': lead.status_color()})
    return redirect('lead_detail', pk=pk)


@login_required
@require_POST
def lead_share_properties(request, pk):
    """The WhatsApp 'Send Top N' button — opens the share modal first so the agent can
    pick which properties to include and add a personal note, then opens WhatsApp with
    the resulting message, logs the share, and advances status to Property Shared."""
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    recommendations = lead.get_recommended_properties(limit=5)

    selected_ids = {int(x) for x in request.POST.getlist('property_ids') if x.isdigit()}
    selected = [p for p in recommendations if p.pk in selected_ids]

    if not selected:
        messages.error(request, 'Select at least one property to share.')
        return redirect('lead_detail', pk=pk)

    note = request.POST.get('note', '').strip()
    whatsapp_url = _build_whatsapp_share_url(request, lead, selected, note=note)
    if not whatsapp_url:
        messages.error(request, 'No matching properties to share yet — add requirements to this lead first.')
        return redirect('lead_detail', pk=pk)
    count = len(selected)
    LeadActivity.objects.create(
        lead=lead,
        activity_type=LeadActivity.TYPE_PROPERTY,
        description=f'Shared {count} matching propert{"y" if count == 1 else "ies"} with the lead via WhatsApp.',
        created_by=request.user,
    )
    _advance_status(lead, Lead.STATUS_PROPERTY_SHARED, request.user)
    return redirect(whatsapp_url)


@login_required
@require_POST
def lead_send_recommendation(request, pk, prop_pk):
    """'Send on WhatsApp' button on a recommended property: sends property_recommendation to the lead.
    The page then polls whatsapp_message_status to show a red line if delivery fails later."""
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    prop = get_object_or_404(Property, pk=prop_pk)
    if not lead.phone:
        return JsonResponse({'ok': False, 'error': 'This lead has no phone number.'}, status=400)
    msg = send_property_recommendation(lead, prop, request.user)
    if not msg:
        return JsonResponse({'ok': False, 'error': "Couldn't send: WhatsApp isn't configured or the phone number is invalid."}, status=400)
    sent = msg.status == WhatsAppMessage.STATUS_SENT
    LeadActivity.objects.create(
        lead=lead,
        activity_type=LeadActivity.TYPE_PROPERTY,
        description=(f'Property "{prop.title}" sent to the lead on WhatsApp by {request.user.get_full_name() or request.user.email}.'
                     if sent else f'Sending property "{prop.title}" on WhatsApp failed: {msg.error[:200]}'),
        created_by=request.user,
    )
    if sent:
        _advance_status(lead, Lead.STATUS_PROPERTY_SHARED, request.user)
    return JsonResponse({'ok': True, 'message_id': str(msg.message_id), 'status': msg.status, 'error': msg.error})


@login_required
def lead_property_search(request, pk):
    """JSON for the 'All Properties' modal on the lead page: active properties matching ?q=
    (title, area, city or PROP-0031 code), with the last WhatsApp send to this lead for each."""
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    q = request.GET.get('q', '').strip()
    qs = Property.objects.filter(status=Property.STATUS_ACTIVE).prefetch_related('images')
    if q:
        match = Q(title__icontains=q) | Q(location__icontains=q) | Q(city__icontains=q)
        code = re.fullmatch(r'(?:prop-?)?0*(\d+)', q, re.IGNORECASE)
        if code:
            match |= Q(pk=int(code.group(1)))
        qs = qs.filter(match)
    props = list(qs.order_by('-created_at')[:25])
    last = {m.property_id: m for m in WhatsAppMessage.objects.filter(
        lead=lead, template_name='property_recommendation', property__in=props).order_by('created_at')}
    results = []
    for prop in props:
        img = prop.get_primary_image()
        msg = last.get(prop.pk)
        results.append({
            'id': prop.pk,
            'code': prop.property_id,
            'title': prop.title,
            'location': ', '.join(x for x in [prop.location, prop.city] if x),
            'price': prop.price_display(),
            'meta': ' · '.join(x for x in [
                prop.get_property_type_display(),
                f'{prop.bedrooms} Bed' if prop.bedrooms else '',
                f'{prop.bathrooms} Bath' if prop.bathrooms else '',
            ] if x),
            'image': img.image if img else '',
            'send_url': reverse('lead_send_recommendation', args=[lead.pk, prop.pk]),
            'last_status': msg.status if msg else '',
            'last_error': msg.error[:120] if msg else '',
            'poll_url': reverse('whatsapp_message_status', args=[msg.message_id]) if msg and msg.status == WhatsAppMessage.STATUS_SENT else '',
        })
    return JsonResponse({'results': results})


@login_required
@require_POST
def lead_auto_follow_up(request, pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    note = request.POST.get('note', '').strip()
    lead.follow_up_date = timezone.now()
    lead.save(update_fields=['follow_up_date', 'lead_score', 'updated_at'])
    LeadActivity.objects.create(
        lead=lead,
        activity_type=LeadActivity.TYPE_FOLLOW_UP,
        description=f'Follow-up logged by {request.user.get_full_name() or request.user.email}.' + (f' — {note}' if note else ''),
        created_by=request.user,
    )
    _advance_status(lead, Lead.STATUS_FOLLOW_UP, request.user)
    return redirect('lead_detail', pk=pk)


@login_required
@require_POST
def lead_schedule_visit(request, pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    raw_datetime = request.POST.get('visit_datetime', '')
    visit_dt = parse_datetime(raw_datetime)
    if not visit_dt:
        messages.error(request, 'Pick a valid date and time for the site visit.')
        return redirect('lead_detail', pk=pk)
    if timezone.is_naive(visit_dt):
        visit_dt = timezone.make_aware(visit_dt)

    prop = lead.property
    if not prop:
        prop = Property.objects.filter(pk=request.POST.get('property_id')).first()
        if not prop:
            messages.error(request, 'Select the property being visited before scheduling a site visit.')
            return redirect('lead_detail', pk=pk)
        lead.property = prop

    lead.visit_scheduled_at = visit_dt
    lead.save(update_fields=['property', 'visit_scheduled_at', 'lead_score', 'updated_at'])
    when = timezone.localtime(visit_dt).strftime('%b %d, %Y at %I:%M %p')
    LeadActivity.objects.create(
        lead=lead,
        activity_type=LeadActivity.TYPE_VISIT,
        description=f'Site visit scheduled for {when} at {prop.title}.',
        created_by=request.user,
    )
    _advance_status(lead, Lead.STATUS_VISIT_SCHEDULED, request.user)

    notify_recipients = [lead.assigned_to] if lead.assigned_to_id else []
    notify_recipients += list(lead.collaborators.all())
    for agent in notify_recipients:
        notify_user(
            agent,
            'Site Visit Scheduled',
            f'{lead.full_name} — visit for {prop.title} on {when}.',
            f'/crm/leads/{lead.pk}/',
        )
    notify_visit_scheduled(lead, prop, visit_dt)
    return redirect('lead_detail', pk=pk)


@login_required
@require_POST
def lead_set_deal_financials(request, pk):
    """Sets the total deal amount and commission for a lead — one-time and permanent.
    Must be done before any payment can be recorded, per the client's requirement that
    these figures be locked in before partial payments start."""
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    if lead.deal_financials_set():
        messages.error(request, 'Deal amount and commission are already locked for this lead.')
        return redirect('lead_detail', pk=pk)

    deal_amount = _decimal_or_none(request.POST.get('deal_amount'))
    commission_amount = _decimal_or_none(request.POST.get('commission_amount'))
    if not deal_amount or deal_amount <= 0:
        messages.error(request, 'Enter a valid total deal amount.')
        return redirect('lead_detail', pk=pk)
    if commission_amount is None or commission_amount < 0:
        messages.error(request, 'Enter a valid commission amount.')
        return redirect('lead_detail', pk=pk)

    lead.deal_amount = deal_amount
    lead.commission_amount = commission_amount
    lead.save(update_fields=['deal_amount', 'commission_amount', 'lead_score', 'updated_at'])
    LeadActivity.objects.create(
        lead=lead,
        activity_type=LeadActivity.TYPE_STATUS,
        description=(
            f'Deal amount set to PKR {deal_amount:,.0f} and commission to PKR {commission_amount:,.0f} '
            f'by {request.user.get_full_name() or request.user.email}.'
        ),
        created_by=request.user,
    )
    notify_lead_figures(lead, 'Deal Terms Locked', f'Deal amount PKR {deal_amount:,.0f} | Commission PKR {commission_amount:,.0f}')
    return redirect('lead_detail', pk=pk)


@login_required
@require_POST
def lead_add_payment(request, pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    if not lead.deal_financials_set():
        messages.error(request, 'Set the total deal amount and commission before recording payments.')
        return redirect('lead_detail', pk=pk)

    amount = _decimal_or_none(request.POST.get('amount'))
    paid_on = parse_date(request.POST.get('paid_on', '')) or timezone.localdate()
    note = request.POST.get('note', '').strip()
    method = request.POST.get('payment_method', LeadPayment.METHOD_CASH)
    against = request.POST.get('payment_against', LeadPayment.AGAINST_DEAL)
    reference_number = request.POST.get('reference_number', '').strip()

    if not amount or amount <= 0:
        messages.error(request, 'Enter a valid payment amount.')
        return redirect('lead_detail', pk=pk)
    if method not in dict(LeadPayment.METHOD_CHOICES):
        method = LeadPayment.METHOD_CASH
    if against not in dict(LeadPayment.AGAINST_CHOICES):
        against = LeadPayment.AGAINST_DEAL
    if method in LeadPayment.METHODS_REQUIRING_REFERENCE and not reference_number:
        messages.error(request, 'Enter a transaction ID or cheque/pay order number for this payment method.')
        return redirect('lead_detail', pk=pk)

    payment = LeadPayment.objects.create(
        lead=lead, amount=amount, paid_on=paid_on, note=note,
        payment_method=method, payment_against=against, reference_number=reference_number,
        recorded_by=request.user,
    )
    LeadActivity.objects.create(
        lead=lead,
        activity_type=LeadActivity.TYPE_PAYMENT,
        description=(
            f'Payment of PKR {amount:,.0f} ({payment.get_payment_against_display()}, '
            f'{payment.get_payment_method_display()}) recorded on {paid_on:%b %d, %Y}.'
        ) + (f' — {note}' if note else ''),
        created_by=request.user,
    )
    if lead.status == Lead.STATUS_DOCUMENTATION:
        _advance_status(lead, Lead.STATUS_PAYMENT_TRACKING, request.user)
    notify_lead_figures(
        lead, 'Payment Received',
        f'PKR {amount:,.0f} received ({payment.get_payment_against_display()}) | '
        f'Deal remaining PKR {lead.deal_remaining():,.0f} | Commission remaining PKR {lead.commission_remaining():,.0f}',
    )
    return redirect('lead_detail', pk=pk)


@login_required
@require_POST
def lead_mark_possession_complete(request, pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    if not lead.documents_complete():
        missing = lead.missing_required_documents()
        messages.error(request, f"Add the required documents first: {', '.join(d.name for d in missing)}.")
        return redirect('lead_detail', pk=pk)
    if not lead.payments_complete():
        if not lead.deal_financials_set():
            messages.error(request, 'Set the total deal amount and commission, and complete all payments, before marking possession complete.')
        else:
            messages.error(
                request,
                f'Complete all payments first — remaining: PKR {lead.deal_remaining():,.0f} (deal), '
                f'PKR {lead.commission_remaining():,.0f} (commission).',
            )
        return redirect('lead_detail', pk=pk)
    old = lead.get_status_display()
    old_status = lead.status
    lead.status = Lead.STATUS_POSSESSION_COMPLETE
    lead.save(update_fields=['status', 'lead_score', 'updated_at'])
    on_lead_status_changed(lead, old_status)
    LeadActivity.objects.create(
        lead=lead,
        activity_type=LeadActivity.TYPE_STATUS,
        description=f'Status changed from {old} to {lead.get_status_display()}. Transfer & possession validated.',
        created_by=request.user,
    )
    return redirect('lead_detail', pk=pk)


@login_required
def lead_print_slip(request, pk, doc_pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    doc = get_object_or_404(LeadDocument, pk=doc_pk, lead=lead)
    return render(request, 'accounts/lead_payment_slip.html', {'lead': lead, 'doc': doc})


@login_required
def lead_print_invoice(request, pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    docs_with_amount = lead.documents.filter(amount__isnull=False).order_by('created_at')
    total = sum(float(d.amount) for d in docs_with_amount if d.amount)
    return render(request, 'accounts/lead_invoice.html', {
        'lead': lead,
        'docs_with_amount': docs_with_amount,
        'total': total,
    })


@login_required
def lead_print_payment_slip(request, pk, payment_pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    payment = get_object_or_404(LeadPayment, pk=payment_pk, lead=lead)
    return render(request, 'accounts/lead_payment_receipt.html', {'lead': lead, 'payment': payment})


@login_required
def lead_print_commission_invoice(request, pk):
    lead = get_object_or_404(_lead_qs(request), pk=pk)
    commission_payments = lead.payments.filter(
        payment_against=LeadPayment.AGAINST_COMMISSION
    ).order_by('paid_on', 'created_at')
    return render(request, 'accounts/lead_commission_invoice.html', {
        'lead': lead,
        'commission_payments': commission_payments,
    })
