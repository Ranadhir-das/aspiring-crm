import os
import shutil
import tempfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.web.models import FeeCountry, FeeInstitute, FeeStructure


VALID_JPEG_BYTES = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9'
VALID_PDF_BYTES = b'%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n'
VALID_PNG_BYTES = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde'


class FeeStructureFeatureTests(TestCase):
    def setUp(self):
        self.media_dir = tempfile.mkdtemp(prefix='vaani_fee_test_')
        self.override = override_settings(MEDIA_ROOT=self.media_dir)
        self.override.enable()

        self.admin = User.objects.create_user(
            username='fee_admin',
            password='Password123!',
            role=User.Role.ADMIN,
            is_active=True,
        )
        self.manager = User.objects.create_user(
            username='fee_manager',
            password='Password123!',
            role=User.Role.MANAGER,
            is_active=True,
        )
        self.caller = User.objects.create_user(
            username='fee_caller',
            password='Password123!',
            role=User.Role.CALLER,
            is_active=True,
        )
        self.counselor = User.objects.create_user(
            username='fee_counselor',
            password='Password123!',
            role=User.Role.COUNSELOR,
            is_active=True,
        )

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.media_dir, ignore_errors=True)

    def _upload_jpeg(self, name='mbbs-2026.jpg'):
        return SimpleUploadedFile(name, VALID_JPEG_BYTES, content_type='image/jpeg')

    def _upload_pdf(self, name='bds-2026.pdf'):
        return SimpleUploadedFile(name, VALID_PDF_BYTES, content_type='application/pdf')

    def test_admin_inline_upload_creates_country_institute_and_fee_sheet(self):
        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse('web:fee-structure-upload'),
            data={
                'new_country_name': 'Russia',
                'new_country_code': 'ru',
                'new_institute_name': 'Kazan Federal University',
                'new_institute_city': 'Kazan',
                'course_preset': '__CUSTOM__',
                'course_name': 'MBBS',
                'academic_year': '2026-27',
                'title': 'Full 6-Year MBBS Fee Chart',
                'notes': 'Includes hostel & medical insurance.',
                'fee_file': self._upload_jpeg('kazan-mbbs.jpg'),
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(FeeCountry.objects.count(), 1)
        self.assertEqual(FeeInstitute.objects.count(), 1)
        self.assertEqual(FeeStructure.objects.count(), 1)

        country = FeeCountry.objects.first()
        inst = FeeInstitute.objects.first()
        fee = FeeStructure.objects.first()
        self.assertEqual(country.name, 'Russia')
        self.assertEqual(country.code, 'RU')
        self.assertEqual(inst.name, 'Kazan Federal University')
        self.assertEqual(inst.city, 'Kazan')
        self.assertEqual(fee.course_name, 'MBBS')
        self.assertEqual(fee.file_type, 'image')
        self.assertEqual(fee.mime_type, 'image/jpeg')
        self.assertTrue(os.path.exists(fee.file.path))
        self.assertContains(resp, 'Kazan Federal University')

    def test_admin_can_upload_pdf_and_edit_replace_file_and_delete(self):
        self.client.force_login(self.admin)
        country = FeeCountry.objects.create(name='Georgia', code='GE', created_by=self.admin)
        inst = FeeInstitute.objects.create(country=country, name='Tbilisi State Medical University', city='Tbilisi')

        upload_resp = self.client.post(
            reverse('web:fee-structure-upload'),
            data={
                'country_id': str(country.pk),
                'institute_id': str(inst.pk),
                'course_name': 'MBBS',
                'academic_year': '2026',
                'fee_file': self._upload_pdf('tsmu-mbbs.pdf'),
            },
        )
        self.assertEqual(upload_resp.status_code, 302)
        fee = FeeStructure.objects.get()
        self.assertEqual(fee.file_type, 'pdf')
        self.assertEqual(fee.mime_type, 'application/pdf')
        old_path = fee.file.path
        self.assertTrue(os.path.exists(old_path))

        # Edit metadata + replace PDF with PNG
        edit_resp = self.client.post(
            reverse('web:fee-structure-edit', args=[fee.pk]),
            data={
                'course_name': 'MD / MBBS',
                'academic_year': '2026-27',
                'title': 'Updated Chart',
                'notes': 'Scholarship available.',
                'fee_file': SimpleUploadedFile('tsmu-updated.png', VALID_PNG_BYTES, content_type='image/png'),
            },
        )
        self.assertEqual(edit_resp.status_code, 302)
        fee.refresh_from_db()
        self.assertEqual(fee.course_name, 'MD / MBBS')
        self.assertEqual(fee.file_type, 'image')
        self.assertEqual(fee.mime_type, 'image/png')
        self.assertTrue(os.path.exists(fee.file.path))
        self.assertFalse(os.path.exists(old_path))

        # Delete fee structure removes DB record and file
        new_path = fee.file.path
        del_resp = self.client.post(reverse('web:fee-structure-delete', args=[fee.pk]))
        self.assertEqual(del_resp.status_code, 302)
        self.assertEqual(FeeStructure.objects.count(), 0)
        self.assertFalse(os.path.exists(new_path))

    def test_spoofed_magic_bytes_and_disallowed_extensions_are_rejected(self):
        self.client.force_login(self.admin)
        country = FeeCountry.objects.create(name='India', code='IN')
        inst = FeeInstitute.objects.create(country=country, name='Test Medical College')

        # 1. Fake .pdf containing HTML/JS payload
        resp_fake_pdf = self.client.post(
            reverse('web:fee-structure-upload'),
            data={
                'country_id': str(country.pk),
                'institute_id': str(inst.pk),
                'course_name': 'MBBS',
                'fee_file': SimpleUploadedFile('evil.pdf', b'<script>alert(1)</script>', content_type='application/pdf'),
            },
        )
        self.assertEqual(resp_fake_pdf.status_code, 302)
        self.assertEqual(FeeStructure.objects.count(), 0)

        # 2. Disallowed .exe / .html extension
        resp_html = self.client.post(
            reverse('web:fee-structure-upload'),
            data={
                'country_id': str(country.pk),
                'institute_id': str(inst.pk),
                'course_name': 'MBBS',
                'fee_file': SimpleUploadedFile('sheet.html', b'<html>hello</html>', content_type='text/html'),
            },
        )
        self.assertEqual(resp_html.status_code, 302)
        self.assertEqual(FeeStructure.objects.count(), 0)

    def test_caller_can_browse_and_download_but_cannot_mutate(self):
        country = FeeCountry.objects.create(name='Uzbekistan', code='UZ')
        inst = FeeInstitute.objects.create(country=country, name='Tashkent Medical Academy')
        fee = FeeStructure.objects.create(
            institute=inst,
            course_name='MBBS',
            file=self._upload_pdf('tma-mbbs.pdf'),
            original_filename='tma-mbbs.pdf',
            mime_type='application/pdf',
            file_size=len(VALID_PDF_BYTES),
            uploaded_by=self.admin,
        )

        self.client.force_login(self.caller)
        page_resp = self.client.get(reverse('web:fee-structures'))
        self.assertEqual(page_resp.status_code, 200)
        self.assertContains(page_resp, 'Tashkent Medical Academy')
        self.assertNotContains(page_resp, 'Upload New Fee Structure')

        # Authenticated inline & download streaming works with nosniff header
        file_resp = self.client.get(reverse('web:fee-structure-file', args=[fee.pk]))
        self.assertEqual(file_resp.status_code, 200)
        self.assertEqual(file_resp['X-Content-Type-Options'], 'nosniff')
        self.assertIn('inline;', file_resp['Content-Disposition'])
        self.assertEqual(b''.join(file_resp.streaming_content), VALID_PDF_BYTES)
        if getattr(file_resp, 'file_to_stream', None):
            file_resp.file_to_stream.close()

        dl_resp = self.client.get(reverse('web:fee-structure-file', args=[fee.pk]) + '?download=1')
        self.assertEqual(dl_resp.status_code, 200)
        self.assertIn('attachment;', dl_resp['Content-Disposition'])
        self.assertEqual(b''.join(dl_resp.streaming_content), VALID_PDF_BYTES)
        if getattr(dl_resp, 'file_to_stream', None):
            dl_resp.file_to_stream.close()

        # Caller is blocked (403) from upload, edit, delete, country/institute create
        for url in [
            reverse('web:fee-structure-upload'),
            reverse('web:fee-structure-edit', args=[fee.pk]),
            reverse('web:fee-structure-delete', args=[fee.pk]),
            reverse('web:fee-country-create'),
            reverse('web:fee-institute-create'),
        ]:
            res = self.client.post(url, data={'name': 'Hack'})
            self.assertEqual(res.status_code, 403, f'Expected 403 for caller on {url}')

    def test_web_cascading_filters_and_search(self):
        ru = FeeCountry.objects.create(name='Russia', code='RU')
        ge = FeeCountry.objects.create(name='Georgia', code='GE')
        kazan = FeeInstitute.objects.create(country=ru, name='Kazan Medical', city='Kazan')
        tbilisi = FeeInstitute.objects.create(country=ge, name='Tbilisi State', city='Tbilisi')

        FeeStructure.objects.create(
            institute=kazan,
            course_name='MBBS',
            file=self._upload_jpeg('kazan.jpg'),
            original_filename='kazan.jpg',
            mime_type='image/jpeg',
            file_size=len(VALID_JPEG_BYTES),
        )
        FeeStructure.objects.create(
            institute=tbilisi,
            course_name='BDS',
            file=self._upload_pdf('tbilisi.pdf'),
            original_filename='tbilisi.pdf',
            mime_type='application/pdf',
            file_size=len(VALID_PDF_BYTES),
        )

        self.client.force_login(self.caller)
        r_country = self.client.get(reverse('web:fee-structures'), {'country': str(ru.pk)})
        self.assertEqual(len(r_country.context['fee_items']), 1)
        self.assertEqual(r_country.context['fee_items'][0].institute.name, 'Kazan Medical')

        r_course = self.client.get(reverse('web:fee-structures'), {'course': 'BDS'})
        self.assertEqual(len(r_course.context['fee_items']), 1)
        self.assertEqual(r_course.context['fee_items'][0].institute.name, 'Tbilisi State')

        r_search = self.client.get(reverse('web:fee-structures'), {'q': 'Kazan'})
        self.assertEqual(len(r_search.context['fee_items']), 1)

    def test_mobile_api_catalog_and_authenticated_file_stream(self):
        ru = FeeCountry.objects.create(name='Russia', code='RU')
        kazan = FeeInstitute.objects.create(country=ru, name='Kazan Federal University', city='Kazan')
        fee_img = FeeStructure.objects.create(
            institute=kazan,
            course_name='MBBS',
            academic_year='2026-27',
            notes='Hostel optional',
            file=self._upload_jpeg('kazan-mbbs.jpg'),
            original_filename='kazan-mbbs.jpg',
            mime_type='image/jpeg',
            file_size=len(VALID_JPEG_BYTES),
        )
        fee_pdf = FeeStructure.objects.create(
            institute=kazan,
            course_name='BDS',
            file=self._upload_pdf('kazan-bds.pdf'),
            original_filename='kazan-bds.pdf',
            mime_type='application/pdf',
            file_size=len(VALID_PDF_BYTES),
        )

        api = APIClient()

        # Unauthenticated requests must be rejected (401)
        unauth_cat = api.get('/api/v1/mobile/fee-structures/')
        self.assertEqual(unauth_cat.status_code, 401)
        unauth_file = api.get(f'/api/v1/mobile/fee-structures/{fee_img.pk}/file/')
        self.assertEqual(unauth_file.status_code, 401)

        # Authenticated caller receives full hierarchical Country -> Institute -> Course tree
        api.force_authenticate(user=self.caller)
        res = api.get('/api/v1/mobile/fee-structures/')
        self.assertEqual(res.status_code, 200)
        payload = res.json()
        self.assertEqual(payload['total_countries'], 1)
        self.assertEqual(payload['total_institutes'], 1)
        self.assertEqual(payload['total_fee_structures'], 2)

        country_node = payload['countries'][0]
        self.assertEqual(country_node['name'], 'Russia')
        self.assertEqual(country_node['code'], 'RU')
        inst_node = country_node['institutes'][0]
        self.assertEqual(inst_node['name'], 'Kazan Federal University')
        self.assertEqual([c['course_name'] for c in inst_node['courses']], ['BDS', 'MBBS'])
        self.assertEqual(inst_node['courses'][0]['file_type'], 'pdf')
        self.assertEqual(inst_node['courses'][1]['file_type'], 'image')

        # Query filtering works
        filtered = api.get('/api/v1/mobile/fee-structures/', {'course': 'MBBS'})
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.json()['total_fee_structures'], 1)

        # Authenticated binary file streaming returns exact bytes + nosniff
        img_stream = api.get(f'/api/v1/mobile/fee-structures/{fee_img.pk}/file/')
        self.assertEqual(img_stream.status_code, 200)
        self.assertEqual(img_stream['Content-Type'], 'image/jpeg')
        self.assertEqual(img_stream['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(b''.join(img_stream.streaming_content), VALID_JPEG_BYTES)
        if getattr(img_stream, 'file_to_stream', None):
            img_stream.file_to_stream.close()

        pdf_stream = api.get(f'/api/v1/mobile/fee-structures/{fee_pdf.pk}/file/')
        self.assertEqual(pdf_stream.status_code, 200)
        self.assertEqual(pdf_stream['Content-Type'], 'application/pdf')
        self.assertEqual(b''.join(pdf_stream.streaming_content), VALID_PDF_BYTES)
        if getattr(pdf_stream, 'file_to_stream', None):
            pdf_stream.file_to_stream.close()
