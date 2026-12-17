"""
URL configuration for crm project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from accounts.views import website_homepage, website_about, website_team_member, website_services, website_properties, website_property_detail, website_contact, website_feedback, website_listing, submit_property_listing, submit_property_lead, initiate_featured_payment, payment_success, payment_cancelled, safepay_webhook, lead_api_create, lead_api_docs, safepay_setup_guide, whatsapp_templates_docs, agent_lead_form
from accounts.whatsapp import whatsapp_failed_webhook, whatsapp_api_docs

urlpatterns = [
    path('admin/', admin.site.urls),
    path('', website_homepage, name='website_homepage'),
    path('about/', website_about, name='website_about'),
    path('team/<slug:slug>/', website_team_member, name='website_team_member'),
    path('services/', website_services, name='website_services'),
    path('properties/', website_properties, name='website_properties'),
    path('properties/<int:pk>/', website_property_detail, name='website_property_detail'),
    path('properties/<int:pk>/lead/', submit_property_lead, name='submit_property_lead'),
    path('contact/', website_contact, name='website_contact'),
    path('feedback/', website_feedback, name='website_feedback'),
    path('go/<slug:code>/', agent_lead_form, name='agent_lead_form'),
    path('list-property/', website_listing, name='website_listing'),
    path('list-property/submit/', submit_property_listing, name='submit_property_listing'),
    path('list-property/<int:pk>/pay/', initiate_featured_payment, name='initiate_featured_payment'),
    path('payment/success/', payment_success, name='payment_success'),
    path('payment/cancelled/', payment_cancelled, name='payment_cancelled'),
    path('payment/webhook/safepay/', safepay_webhook, name='safepay_webhook'),
    path('api/leads/create/', lead_api_create, name='lead_api_create'),
    path('api/leads/docs/', lead_api_docs, name='lead_api_docs'),
    path('api/whatsapp/failed/', whatsapp_failed_webhook, name='whatsapp_failed_webhook'),
    path('api/whatsapp/docs/', whatsapp_api_docs, name='whatsapp_api_docs'),
    path('safepay-setup/', safepay_setup_guide, name='safepay_setup_guide'),
    path('whatsapp-templates/docs/', whatsapp_templates_docs, name='whatsapp_templates_docs'),
    path('crm/', include('accounts.urls')),
] + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
 