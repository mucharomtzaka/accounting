import io
import os
import tempfile

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from django.views.i18n import set_language as django_set_language

from .forms import RegisterCompanyForm
from .models import Company, Group, UserCompanyAccess

User = get_user_model()


@require_http_methods(['GET', 'POST'])
def register_company(request):
    """Daftar company baru + user owner (role COMPANY_OWNER).

    Owner TIDAK diberi is_superuser: superuser melihat seluruh company
    (allowed_companies), itu pelanggaran Rule 1 company isolation.
    """
    if request.method == 'POST':
        form = RegisterCompanyForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                code = form.cleaned_data['company_code']

                # Group otomatis 1 company = 1 group (bisa digabung nanti).
                group, _ = Group.objects.get_or_create(
                    code=code,
                    defaults={'name': form.cleaned_data['legal_name']},
                )
                company = Company.objects.create(
                    group=group,
                    company_code=code,
                    legal_name=form.cleaned_data['legal_name'],
                    display_name=form.cleaned_data['display_name'],
                    npwp=form.cleaned_data['npwp'],
                    base_currency=form.cleaned_data['base_currency'],
                )

                user = User.objects.create_user(
                    username=form.cleaned_data['username'],
                    password=form.cleaned_data['password1'],
                    email=form.cleaned_data['email'],
                    first_name=form.cleaned_data['first_name'],
                    last_name=form.cleaned_data['last_name'],
                    role=User.Role.COMPANY_OWNER,
                    is_staff=True,
                    is_superuser=False,
                )
                UserCompanyAccess.objects.create(user=user, company=company)

                # Izin owner register = izin owner demo: satu sumber mapping di
                # seed_demo_users (semua model company-scoped + kelola user).
                # Dulu daftar SCOPED_MODELS sendiri di sini dan sudah basi: tidak
                # memuat model baru dan justru memberi model yang admin-nya TIDAK
                # company-scoped (bocor antar company).
                from .management.commands.seed_demo_users import sync_role_group

                user.groups.add(sync_role_group(company, User.Role.COMPANY_OWNER))

            # COA supaya company bisa langsung dipakai.
            from .coa_template import seed_coa
            seed_coa(company)

            login(request, user, backend='django.contrib.auth.backends.ModelBackend')
            messages.success(request, f'Company {code} dibuat. Selamat datang!')
            return redirect(reverse('admin:index'))
    else:
        form = RegisterCompanyForm()

    return render(request, 'core/register_company.html', {'form': form})


def switch_company(request):
    """Simpan company aktif di session, redirect kembali."""
    company_id = request.GET.get('company_id')
    if company_id and request.user.allowed_companies().filter(pk=company_id).exists():
        request.session['active_company_id'] = company_id
    else:
        request.session.pop('active_company_id', None)
    return redirect(request.META.get('HTTP_REFERER') or reverse('admin:index'))


def _strip_language_prefix(path):
    """Buang prefix /<kode>/ di awal path, mis. /en/admin/ -> /admin/.

    Django reverse() menolak path berawalan bahasa yang tak sama dengan bahasa
    aktif, jadi prefix harus dibuang sebelum diterjemahkan.
    """
    for code, _name in settings.LANGUAGES:
        for prefix in (f'/{code}', f'/{code}/'):
            if path.startswith(prefix):
                return path[len(prefix):] or '/'
    return path


def set_language(request):
    """Ganti bahasa, lalu arahkan ke URL yang sama TANPA prefix bahasa lama.

    View bawaan Django butuh prefix `next` cocok dengan bahasa aktif; karena
    LocalePrefixPattern hanya mencocokkan prefix bahasa aktif, `next=/en/admin/`
    gagal di-resolve saat pindah ke `id` sehingga redirect buntu.
    """
    if request.method == 'POST':
        next_url = request.POST.get('next') or ''
        if next_url and next_url.startswith('/'):
            cleaned = _strip_language_prefix(next_url.split('?')[0])
            query = next_url.split('?')[1] if '?' in next_url else ''
            next_url = cleaned + (f'?{query}' if query else '')
            post = request.POST.copy()
            post['next'] = next_url
            request.POST = post
    return django_set_language(request)


def _backup_allowed(request):
    """Owner (COMPANY_OWNER) atau superuser boleh backup/restore company aktif."""
    user = request.user
    if not (user.is_authenticated and user.is_active):
        raise PermissionDenied
    if user.is_superuser or getattr(user, 'role', None) == User.Role.COMPANY_OWNER:
        return True
    raise PermissionDenied


def _backup_company(request):
    """Company yang di-backup: company aktif user (scoped)."""
    company = request.user.allowed_companies(request).first()
    if company is None:
        raise PermissionDenied('Tidak ada company aktif yang bisa diakses.')
    return company


def _company_backup_models():
    """Model company-scoped (punya FK `company`) yang aman di-dump/restore."""
    from django.apps import apps

    models = []
    for model in apps.get_models():
        if model._meta.proxy or model._meta.auto_created:
            continue
        if model is Company:
            continue
        if 'company' not in {f.name for f in model._meta.get_fields()}:
            continue
        try:
            f = model._meta.get_field('company')
        except Exception:
            continue
        if getattr(getattr(f, 'remote_field', None), 'model', None) is Company:
            models.append(model)
    return sorted(models, key=lambda m: (m._meta.app_label, m._meta.model_name))


def _serialize_company_backup(company):
    """Serialize company + semua data company-scoped ke JSON string."""
    from django.core import serializers

    objects = [company]
    for model in _company_backup_models():
        qs = model.objects.filter(company=company).order_by('pk')
        objects.extend(list(qs))
    return serializers.serialize('json', objects, indent=2, use_natural_foreign_keys=False,
                                use_natural_primary_keys=False)


def _load_company_backup(company, upload):
    """Restore backup JSON, tapi hanya untuk company aktif.

    Keamanan/scope:
    - hanya object dengan field company == company aktif yang diterima
    - object Company yang diizinkan hanya PK company aktif
    - object tanpa field company ditolak (kecuali Company aktif itu sendiri)
    - jika PK sudah ada di DB, PK itu harus milik company aktif
    Ini mencegah file backup dipakai untuk menimpa data company lain.
    """
    import json
    from django.apps import apps
    from django.core import serializers
    from django.db import connection

    raw = upload.read()
    try:
        payload = json.loads(raw.decode('utf-8-sig'))
    except Exception as exc:
        raise ValueError(f'File JSON tidak valid: {exc}')

    if not isinstance(payload, list):
        raise ValueError('Format backup tidak valid (harus list objek JSON).')

    allowed_models = {f'{m._meta.app_label}.{m._meta.model_name}': m for m in _company_backup_models()}
    allowed_models['core.company'] = Company

    filtered = []
    seen = set()
    for obj in payload:
        if not isinstance(obj, dict):
            raise ValueError('Format backup tidak valid.')
        model_label = str(obj.get('model', '')).lower()
        if model_label not in allowed_models:
            # skip model di luar scope company (mis. user/global) agar aman
            continue
        model = allowed_models[model_label]
        fields = obj.get('fields') or {}
        pk = obj.get('pk')
        key = (model_label, str(pk))
        if key in seen:
            continue
        seen.add(key)

        if model_label == 'core.company':
            if str(pk) != str(company.pk):
                raise ValueError('Backup ini milik company lain. Restore ditolak.')
            obj['pk'] = company.pk
            filtered.append(obj)
            continue

        obj_company = fields.get('company')
        if obj_company is None:
            raise ValueError(f'Objek {model_label} tanpa company tidak diizinkan.')
        if str(obj_company) != str(company.pk):
            raise ValueError('Backup berisi data company lain. Restore ditolak.')
        # cegah overwrite PK milik company lain
        if pk is not None:
            existing = model.objects.filter(pk=pk).only('pk', 'company_id').first()
            if existing is not None and getattr(existing, 'company_id', None) != company.pk:
                raise ValueError(
                    f'Restore ditolak: objek {model_label}#{pk} milik company lain.')
        fields['company'] = company.pk
        obj['fields'] = fields
        filtered.append(obj)

    if not filtered:
        raise ValueError('Tidak ada data company yang bisa direstore dari file ini.')

    # replace data company: hapus data company-scoped lama lalu load backup
    with transaction.atomic():
        models = _company_backup_models()
        for model in reversed(models):
            model.objects.filter(company=company).delete()

        company_obj = None
        other = []
        for obj in filtered:
            if str(obj.get('model', '')).lower() == 'core.company':
                company_obj = obj
            else:
                other.append(obj)

        if company_obj:
            for k, v in (company_obj.get('fields') or {}).items():
                if k in {'group'}:
                    # jangan pindahkan group lewat restore file biasa
                    continue
                if hasattr(company, k):
                    setattr(company, k, v)
            company.save()

        # Deserialize/save. Disable constraint checks when supported (sqlite/postgres)
        # so FK order inside the fixture doesn't break restore.
        def _save_all():
            for deserialized in serializers.deserialize('json', json.dumps(other)):
                obj = deserialized.object
                if hasattr(obj, 'company_id') and obj.company_id != company.pk:
                    raise ValueError('Restore dibatalkan: terdeteksi data di luar company aktif.')
                deserialized.save()

        if getattr(connection.features, 'can_defer_constraint_checks', False):
            connection.constraint_checks_disabled()
            try:
                _save_all()
                # run checks at end
                connection.check_constraints()
            finally:
                connection.constraint_checks_enabled()
        else:
            # fallback (e.g. sqlite default behavior varies); try plain save
            _save_all()

    return len(filtered)


def database_backup(request):
    """Halaman backup & restore data per company aktif.

    Berlaku untuk superuser dan role COMPANY_OWNER. Data yang diproses
    dibatasi ke company aktif (company isolation).
    """
    _backup_allowed(request)
    company = _backup_company(request)
    if request.method == 'POST':
        upload = request.FILES.get('backup_file')
        if not upload or not upload.name.endswith('.json'):
            messages.error(request, 'Pilih file backup .json hasil download.')
            return redirect(reverse('core_database_backup'))
        if upload.size > settings.DATA_UPLOAD_MAX_MEMORY_SIZE:
            messages.error(request, 'File terlalu besar (maks 20 MB).')
            return redirect(reverse('core_database_backup'))
        try:
            count = _load_company_backup(company, upload)
        except Exception as exc:
            messages.error(request, f'Restore gagal: {exc}')
        else:
            messages.success(request, f'Restore berhasil untuk {company.company_code}. ({count} objek diproses)')
        return redirect(reverse('core_database_backup'))
    return render(request, 'core/database_backup.html', {'backup_company': company})


def database_download(request):
    """Download backup JSON untuk company aktif (owner/superuser)."""
    _backup_allowed(request)
    company = _backup_company(request)
    payload = _serialize_company_backup(company)
    stamp = timezone.localtime().strftime('%Y%m%d-%H%M%S')
    response = HttpResponse(payload, content_type='application/json; charset=utf-8')
    response['Content-Disposition'] = (
        f'attachment; filename="backup-{company.company_code}-{stamp}.json"')
    return response