import re

from django import forms
from django.conf import settings
from django.contrib.auth import authenticate
from django.db.models import Q
from .models import (
    User, Property, Customer, Block, BlockRequiredDocument, AMENITY_LIST, Role, PERMISSION_LIST,
    Lead, LeadDocument, CustomerFeedback,
)


class SignupForm(forms.ModelForm):
    password = forms.CharField(widget=forms.PasswordInput, min_length=8)
    agree = forms.BooleanField(error_messages={'required': 'You must accept the Terms of Service.'})

    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'email', 'phone', 'role', 'password']

    def save(self, commit=True):
        user = super().save(commit=False)
        user.username = self.cleaned_data['email']
        user.set_password(self.cleaned_data['password'])
        if commit:
            user.save()
        return user


class LoginForm(forms.Form):
    email = forms.EmailField()
    password = forms.CharField(widget=forms.PasswordInput)

    def __init__(self, *args, **kwargs):
        self._user = None
        super().__init__(*args, **kwargs)

    def clean(self):
        cleaned = super().clean()
        email = cleaned.get('email')
        password = cleaned.get('password')
        if email and password:
            self._user = authenticate(username=email, password=password)
            if self._user is None:
                raise forms.ValidationError('Invalid email or password.')
            if not self._user.is_active:
                raise forms.ValidationError('This account is inactive.')
        return cleaned

    def get_user(self):
        return self._user


AMENITY_CHOICES = [(a, a) for a in AMENITY_LIST]


class PropertyForm(forms.ModelForm):
    amenities = forms.MultipleChoiceField(
        choices=AMENITY_CHOICES,
        widget=forms.CheckboxSelectMultiple,
        required=False,
    )

    class Meta:
        model = Property
        exclude = ['created_by', 'created_at', 'updated_at']

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and self.instance.amenities:
            self.initial['amenities'] = self.instance.amenities
        if user is not None:
            if user.is_crm_admin:
                self.fields['customer'].queryset = Customer.objects.all()
            else:
                self.fields['customer'].queryset = Customer.objects.filter(created_by=user)
            # Only an admin, or the property's own agent, may change affiliate visibility —
            # a new (not-yet-saved) property is implicitly "owned" by whoever is creating it.
            can_toggle_affiliate_visibility = (
                user.is_crm_admin or not self.instance.pk or self.instance.created_by_id == user.id
            )
            if not can_toggle_affiliate_visibility:
                self.fields['show_to_affiliates'].disabled = True
        self.fields['customer'].required = False
        self.fields['customer'].empty_label = '— No customer linked —'
        self.fields['block'].required = False
        self.fields['block'].empty_label = '— No block —'
        for field in self.fields.values():
            field.error_messages = {'required': 'This field is required.'}

    def clean_amenities(self):
        return self.cleaned_data.get('amenities', [])


class AffiliateInviteForm(forms.ModelForm):
    password = forms.CharField(
        widget=forms.PasswordInput, min_length=8, label='Temporary Password',
        help_text='Share this with the affiliate yourself — they can change it after logging in.',
    )

    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'email', 'phone', 'password']

    def save(self, commit=True):
        user = super().save(commit=False)
        user.username = self.cleaned_data['email']
        user.set_password(self.cleaned_data['password'])
        user.role = User.ROLE_AFFILIATE
        user.affiliate_status = User.AFFILIATE_STATUS_PENDING
        if commit:
            user.save()
        return user


class ChangePasswordForm(forms.Form):
    current_password = forms.CharField(widget=forms.PasswordInput, label='Current Password')
    new_password = forms.CharField(widget=forms.PasswordInput, min_length=8, label='New Password')
    confirm_password = forms.CharField(widget=forms.PasswordInput, label='Confirm New Password')

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_current_password(self):
        password = self.cleaned_data['current_password']
        if not self.user.check_password(password):
            raise forms.ValidationError('Current password is incorrect.')
        return password

    def clean(self):
        cleaned = super().clean()
        new = cleaned.get('new_password')
        confirm = cleaned.get('confirm_password')
        if new and confirm and new != confirm:
            self.add_error('confirm_password', 'Passwords do not match.')
        return cleaned

    def save(self):
        self.user.set_password(self.cleaned_data['new_password'])
        self.user.save(update_fields=['password'])


PK_MOBILE_RE = re.compile(r'^(?:\+92|0092|92|0)?(3\d{9})$')


class TeamPhoneMixin:
    """Team phones must be a full Pakistani mobile number: leads are routed by matching it (agent_phone)."""

    def clean_phone(self):
        raw = (self.cleaned_data.get('phone') or '').strip()
        if not raw:
            return ''
        match = PK_MOBILE_RE.match(re.sub(r'[\s\-().]', '', raw))
        if not match:
            raise forms.ValidationError(
                'Enter a valid Pakistani mobile number, e.g. 0300 1234567 or +92 300 1234567 (11 digits starting 03).'
            )
        number = match.group(1)
        clash = next(
            (u for u in User.objects.exclude(pk=self.instance.pk).exclude(phone='')
             if re.sub(r'\D', '', u.phone)[-10:] == number),
            None,
        )
        if clash:
            raise forms.ValidationError(f'This number is already used by {clash.get_full_name() or clash.email}.')
        return f'+92{number}'


class TeamMemberCreateForm(TeamPhoneMixin, forms.ModelForm):
    password = forms.CharField(widget=forms.PasswordInput, min_length=8, label='Password')
    assigned_role = forms.ModelChoiceField(
        queryset=Role.objects.filter(system_role__isnull=True), required=False,
        empty_label='— Use default role permissions —',
        label='Custom Role (optional)',
    )

    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'email', 'phone', 'role', 'assigned_role', 'password', 'badge', 'financial_person', 'legal_person', 'can_receive_leads', 'can_use_lead_link']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Affiliates are onboarded only through the dedicated invite flow, never here.
        self.fields['role'].choices = [c for c in self.fields['role'].choices if c[0] != User.ROLE_AFFILIATE]
        if not settings.LEAD_LINKS_ENABLED:
            del self.fields['can_use_lead_link']

    def save(self, commit=True):
        user = super().save(commit=False)
        user.username = self.cleaned_data['email']
        user.set_password(self.cleaned_data['password'])
        if commit:
            user.save()
        return user


class TeamMemberUpdateForm(TeamPhoneMixin, forms.ModelForm):
    new_password = forms.CharField(
        widget=forms.PasswordInput, min_length=8, required=False,
        label='New Password', help_text='Leave blank to keep current password.',
    )
    assigned_role = forms.ModelChoiceField(
        queryset=Role.objects.filter(system_role__isnull=True), required=False,
        empty_label='— Use default role permissions —',
        label='Custom Role (optional)',
    )

    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'email', 'phone', 'role', 'assigned_role', 'is_active', 'badge', 'financial_person', 'legal_person', 'can_receive_leads', 'can_use_lead_link']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['role'].choices = [c for c in self.fields['role'].choices if c[0] != User.ROLE_AFFILIATE]
        if not settings.LEAD_LINKS_ENABLED:
            del self.fields['can_use_lead_link']

    def save(self, commit=True):
        user = super().save(commit=False)
        new_pass = self.cleaned_data.get('new_password')
        if new_pass:
            user.set_password(new_pass)
        if commit:
            user.save()
        return user


class RoleForm(forms.ModelForm):
    permissions = forms.MultipleChoiceField(
        choices=PERMISSION_LIST,
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label='Permissions',
    )

    class Meta:
        model = Role
        fields = ['name', 'description', 'permissions']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and self.instance.permissions:
            self.initial['permissions'] = self.instance.permissions
        if self.instance.is_system:
            # Name is tied to the hardcoded base role (User.ROLE_CHOICES) elsewhere in
            # the app — renaming it here would desync from those labels.
            self.fields['name'].disabled = True

    def clean_permissions(self):
        return self.cleaned_data.get('permissions', [])


class BlockForm(forms.ModelForm):
    required_documents = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'rows': 3}),
        label='Mandatory Documents',
        help_text='One document name per line, e.g. NOC, Allotment Letter, Possession Letter.',
    )

    class Meta:
        model = Block
        fields = ['name']

    def clean_required_documents(self):
        raw = self.cleaned_data.get('required_documents', '')
        names = [line.strip() for line in raw.splitlines() if line.strip()]
        seen, deduped = set(), []
        for name in names:
            key = name.lower()
            if key not in seen:
                seen.add(key)
                deduped.append(name)
        return deduped

    def save(self, commit=True):
        block = super().save(commit=commit)
        if commit:
            for name in self.cleaned_data.get('required_documents', []):
                BlockRequiredDocument.objects.get_or_create(block=block, name=name)
        return block


class CustomerForm(forms.ModelForm):
    interested_in = forms.ModelMultipleChoiceField(
        queryset=Property.objects.none(),
        required=False,
        label='Interested Properties',
        widget=forms.CheckboxSelectMultiple,
    )

    class Meta:
        model = Customer
        fields = [
            'name', 'phone', 'email', 'cnic', 'address', 'customer_type', 'budget',
            'occupation', 'company_name', 'marital_status', 'residency_status',
            'monthly_income_range', 'club_membership', 'referral_source',
            'social_media_handle', 'notes', 'interested_in',
        ]

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is not None:
            if user.is_crm_admin:
                self.fields['interested_in'].queryset = Property.objects.all()
            else:
                self.fields['interested_in'].queryset = Property.objects.filter(created_by=user)
        if self.instance.pk:
            self.initial['interested_in'] = self.instance.interested_in.values_list('pk', flat=True)
        for name in ('marital_status', 'residency_status', 'monthly_income_range'):
            choices = list(self.fields[name].choices)
            if choices and choices[0][0] == '':
                choices[0] = ('', '— Not specified —')
            self.fields[name].choices = choices
        for name, field in self.fields.items():
            field.error_messages = {'required': 'This field is required.'}


class LeadForm(forms.ModelForm):
    class Meta:
        model = Lead
        fields = [
            'full_name', 'email', 'phone', 'alternate_phone',
            'lead_type', 'source', 'status', 'assigned_to',
            'interested_in', 'area_preferences',
            'budget_min', 'budget_max',
            'bedrooms_min', 'bedrooms_max',
            'bathrooms_min', 'bathrooms_max',
            'area_sqft_min', 'area_sqft_max',
            'other_requirements', 'notes', 'follow_up_date', 'property',
            'lost_reason',
        ]

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        # Only users with "Assign Leads" on can be picked, but keep the current assignee so editing still validates.
        self.fields['assigned_to'].queryset = User.objects.filter(
            Q(can_receive_leads=True) | Q(pk=self.instance.assigned_to_id), is_active=True,
        ).exclude(role=User.ROLE_AFFILIATE)
        self.fields['assigned_to'].empty_label = '— Unassigned —'
        self.fields['assigned_to'].required = False
        self.fields['follow_up_date'].required = False
        self.fields['property'].queryset = Property.objects.all().select_related('block')
        self.fields['property'].empty_label = '— No property linked yet —'
        self.fields['property'].required = False
        self.fields['property'].label = 'Property'
        self.fields['lost_reason'].required = False
        self.fields['lost_reason'].label = 'Deal Lost Reason'
        if user and not user.is_crm_admin:
            del self.fields['assigned_to']

    def clean(self):
        cleaned = super().clean()
        status = cleaned.get('status')
        prop = cleaned.get('property')
        if status == Lead.STATUS_VISIT_SCHEDULED and not prop:
            self.add_error(
                'property',
                'Select the property being visited before scheduling a site visit.',
            )
        if status == Lead.STATUS_DEAL_LOST and not cleaned.get('lost_reason'):
            self.add_error(
                'lost_reason',
                'Add a reason before marking this lead as Deal Lost.',
            )
        documentation_index = Lead.STATUS_ORDER.index(Lead.STATUS_DOCUMENTATION)
        target_index = Lead.STATUS_ORDER.index(status) if status in Lead.STATUS_ORDER else None
        if target_index is not None and target_index > documentation_index:
            missing = self.instance.missing_required_documents(prop=prop)
            if missing:
                names = ', '.join(d.name for d in missing)
                self.add_error(
                    'status',
                    f"Add the required documents for this lead's property block first: {names}.",
                )
        possession_index = Lead.STATUS_ORDER.index(Lead.STATUS_POSSESSION_COMPLETE)
        if target_index is not None and target_index >= possession_index and not self.instance.payments_complete():
            self.add_error(
                'status',
                'Complete all deal and commission payments before moving to Possession Complete or beyond.',
            )
        return cleaned


class LeadDocumentForm(forms.ModelForm):
    class Meta:
        model = LeadDocument
        fields = ['document_type', 'title', 'amount', 'notes', 'requirement']

    def __init__(self, *args, lead=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['requirement'].required = False
        self.fields['requirement'].empty_label = '— Not a mandatory requirement —'
        self.fields['requirement'].queryset = (
            lead.required_documents_qs() if lead is not None else BlockRequiredDocument.objects.none()
        )
        self.fields['requirement'].label = 'Satisfies Requirement'


class CustomerFeedbackForm(forms.ModelForm):
    # Honeypot: hidden from people, so anything typed here came from a bot.
    website = forms.CharField(required=False)

    class Meta:
        model = CustomerFeedback
        fields = ['name', 'phone', 'email', 'service', 'agent', 'rating', 'recommend', 'liked', 'improve', 'allow_testimonial']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Only team members already public on the website, so the form doesn't reveal anyone else.
        self.fields['agent'].queryset = (
            User.objects.filter(is_active=True, show_on_website=True)
            .exclude(role=User.ROLE_AFFILIATE).order_by('first_name', 'last_name')
        )
        self.fields['agent'].required = False
        self.fields['rating'].error_messages = {'required': 'Please choose a star rating.'}
        self.fields['recommend'].error_messages = {'required': 'Please let us know if you would recommend us.'}

    def clean_website(self):
        if self.cleaned_data.get('website'):
            raise forms.ValidationError('Spam detected.')
        return ''
