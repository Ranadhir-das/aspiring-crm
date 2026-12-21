from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from apps.accounts.models import User
from apps.leads.models import Lead, LeadImportBatch
from apps.leads.phone_normalization import (
    get_phone_lookup_variants,
    normalize_indian_mobile,
    normalize_pasted_phone_number,
    normalize_phone_number,
    parse_pasted_phone_numbers,
)
from apps.leads.services import (
    check_duplicate_from_map,
    commit_import,
    commit_paste_import,
    get_existing_phone_map,
    validate_row,
)
from apps.leads.utils import find_duplicate_lead
from apps.web.forms import LeadForm, QuickLeadForm


class PhoneValidationAndNormalizationTests(TestCase):
    """
    Comprehensive regression tests for India and Bangladesh phone number
    validation, normalization, duplicate detection, and import workflows.
    """

    def setUp(self):
        self.admin = User.objects.create_user(
            username="phone_admin",
            password="testpassword123",
            role="ADMIN",
        )

    def test_1_valid_indian_mobile_numbers(self):
        cases = [
            ("9876543210", "9876543210"),
            ("8806856384", "8806856384"),  # Crucial: 10 digits starting with 880...
            ("7550853729", "7550853729"),
            ("6304569634", "6304569634"),
            ("+91 9876543210", "9876543210"),
            ("+91 8806856384", "8806856384"),
            ("+91-8806-856384", "8806856384"),
            ("919876543210", "9876543210"),
            ("918806856384", "8806856384"),
            ("09876543210", "9876543210"),
            ("08806856384", "8806856384"),
            ("+91 (98765) 43210", "9876543210"),
        ]
        for raw, expected in cases:
            norm, err = normalize_phone_number(raw)
            self.assertEqual(norm, expected, f"Failed for Indian number {raw}")
            self.assertIsNone(err)

    def test_2_valid_bangladesh_mobile_formats(self):
        cases = [
            ("+8801712345678", "+8801712345678"),
            ("+880 1712345678", "+8801712345678"),
            ("8801712345678", "+8801712345678"),
            ("880 1712345678", "+8801712345678"),
            ("01712345678", "+8801712345678"),
            ("1712345678", "+8801712345678"),
            ("+881712345678", "+8801712345678"),
            ("+88 1712345678", "+8801712345678"),
            ("881712345678", "+8801712345678"),
            ("+88001712345678", "+8801712345678"),  # Redundant 0 after +880
            ("88001712345678", "+8801712345678"),
        ]
        for raw, expected in cases:
            norm, err = normalize_phone_number(raw)
            self.assertEqual(norm, expected, f"Failed for Bangladesh number {raw}")
            self.assertIsNone(err)

    def test_3_bangladesh_numbers_with_spaces_hyphens_braces(self):
        cases = [
            ("+880 1812-345678", "+8801812345678"),
            ("{ +880 1712-345678 },", "+8801712345678"),
            ("(017) 12-345678", "+8801712345678"),
            ("880-1712-345678", "+8801712345678"),
            ("  01812 345678  ", "+8801812345678"),
        ]
        for raw, expected in cases:
            norm, err = normalize_phone_number(raw)
            self.assertEqual(norm, expected, f"Failed for formatted BD number {raw}")
            self.assertIsNone(err)

    def test_4_invalid_or_incomplete_bangladesh_numbers(self):
        # 1. 8806856384 MUST NOT be rejected as Bangladesh short number; it is a valid 10-digit Indian number
        norm, err = normalize_phone_number("8806856384")
        self.assertEqual(norm, "8806856384")
        self.assertIsNone(err)

        # 2. 0987654321 (10 digits starting with 0) MUST be rejected with clear error
        norm, err = normalize_phone_number("0987654321")
        self.assertIsNone(norm)
        self.assertIsNotNone(err)
        self.assertIn("leading 0", err.lower())

        # 3. Incomplete Bangladesh numbers
        incomplete_cases = [
            ("880123", "too short"),
            ("+880 1234", "too short"),
            ("+88017", "too short"),
            ("88012345678", "too short"),  # 11 digits (only 8 after 880)
            ("+880 2712345678", "must start with 1"),  # Invalid operator code
        ]
        for raw, err_snippet in incomplete_cases:
            norm, err = normalize_phone_number(raw)
            self.assertIsNone(norm, f"Expected {raw} to be rejected")
            self.assertIsNotNone(err)
            self.assertIn(err_snippet.lower(), err.lower(), f"Expected '{err_snippet}' in '{err}' for {raw}")

    def test_4b_indian_landlines_and_toll_free_accepted(self):
        cases = [
            # Kolkata / West Bengal (10-digit Excel-stripped & 11-digit with 0 & +91)
            ("3324809914", "03324809914"),
            ("03324809914", "03324809914"),
            ("033-2480-9914", "03324809914"),
            ("+91 33 2480 9914", "03324809914"),
            ("+91 033 2480 9914", "03324809914"),
            ("913324809914", "03324809914"),
            ("9103324809914", "03324809914"),
            ("00913324809914", "03324809914"),
            ("3324809914.0", "03324809914"),
            ("3473272296", "03473272296"),
            ("3533529830", "03533529830"),
            ("3542257070", "03542257070"),
            ("3214267038", "03214267038"),
            # Mumbai / Gujarat / West
            ("2262946200", "02262946200"),
            ("022-62946200", "02262946200"),
            ("2816545160", "02816545160"),
            ("2742254040", "02742254040"),
            # Chennai / Kerala / South
            ("4424612898", "04424612898"),
            ("4842633358", "04842633358"),
            ("4933224333", "04933224333"),
            # UP / Central
            ("5222234567", "05222234567"),
            # New Delhi / NCR (11 & 12 STD codes must NOT be misclassified as Bangladesh!)
            ("1147141414", "01147141414"),
            ("011-47141414", "01147141414"),
            ("1204567890", "01204567890"),
            ("0124-4567890", "01244567890"),
            # North India STD with explicit +91 / 91 (e.g. Jaipur 0141, Chandigarh 0172)
            ("+91 141 234 5678", "01412345678"),
            ("911722345678", "01722345678"),
            # Indian Toll-Free
            ("18001234567", "18001234567"),
            ("1800-123-4567", "18001234567"),
            ("1800123456", "1800123456"),
            ("18601234567", "18601234567"),
        ]
        for raw, expected in cases:
            norm, err = normalize_phone_number(raw)
            self.assertEqual(norm, expected, f"Failed for landline/toll-free {raw} (err={err})")
            self.assertIsNone(err)

    def test_5_invalid_indian_numbers(self):
        invalid_cases = [
            ("0987654321", "leading 0"),
            ("1012345678", "invalid 10-digit"),
            ("638352222", "too short"),
            ("98765", "too short"),
            ("9876543210123", "too long"),
            ("+91 0012345678", "invalid indian phone"),
            ("+91 98765", "too short"),
            ("910012345678", "invalid 12-digit indian"),
            ("939213abcd", "invalid characters"),
            ("+1 2025550143", "unsupported country code"),
        ]
        for raw, err_snippet in invalid_cases:
            norm, err = normalize_phone_number(raw)
            self.assertIsNone(norm, f"Expected {raw} to be rejected")
            self.assertIsNotNone(err)
            self.assertIn(err_snippet.lower(), err.lower(), f"Expected '{err_snippet}' in '{err}' for {raw}")

    def test_6b_duplicate_detection_across_equivalent_indian_landline_formats(self):
        Lead.objects.create(name="Existing Kolkata B2B", phone="03324809914")
        Lead.objects.create(name="Existing Delhi B2B", phone="01147141414")

        phone_map = get_existing_phone_map()
        for variant in [
            "03324809914",
            "3324809914",
            "033-2480-9914",
            "+91 33 2480 9914",
            "913324809914",
            "00913324809914",
        ]:
            match = check_duplicate_from_map(variant, phone_map)
            self.assertIsNotNone(match, f"check_duplicate_from_map failed for landline variant {variant}")
            self.assertEqual(match.name, "Existing Kolkata B2B")

            dup = find_duplicate_lead(variant)
            self.assertIsNotNone(dup, f"find_duplicate_lead failed for landline variant {variant}")
            self.assertEqual(dup.name, "Existing Kolkata B2B")

        for variant in ["1147141414", "011-47141414", "+91 11 4714 1414", "911147141414"]:
            match = check_duplicate_from_map(variant, phone_map)
            self.assertIsNotNone(match, f"check_duplicate_from_map failed for Delhi landline variant {variant}")
            self.assertEqual(match.name, "Existing Delhi B2B")

    def test_6_duplicate_detection_across_equivalent_bangladesh_formats(self):
        # Create lead with standard international format +8801712345678
        Lead.objects.create(name="Existing BD Lead", phone="+8801712345678")

        phone_map = get_existing_phone_map()

        # All variations of the same Bangladesh number must match the duplicate
        test_variations = [
            "+8801712345678",
            "+880 1712345678",
            "8801712345678",
            "01712345678",
            "1712345678",
            "881712345678",
            "+88 1712345678",
            "+880 1712-345678",
        ]
        for variant in test_variations:
            match = check_duplicate_from_map(variant, phone_map)
            self.assertIsNotNone(match, f"check_duplicate_from_map failed for variant {variant}")
            self.assertEqual(match.name, "Existing BD Lead")

            dup = find_duplicate_lead(variant)
            self.assertIsNotNone(dup, f"find_duplicate_lead failed for variant {variant}")
            self.assertEqual(dup.name, "Existing BD Lead")

    def test_7_import_success_and_skipped_entry_error_reporting(self):
        pasted_text = (
            "8806856384\n"           # Valid Indian mobile
            "+8801712345678\n"       # Valid Bangladesh mobile
            "3324809914\n"           # Valid Kolkata landline (normalized to 03324809914)
            "1147141414\n"           # Valid Delhi landline (normalized to 01147141414)
            "0987654321\n"           # Invalid 10-digit number starting with 0
            "880123\n"               # Too short Bangladesh number
        )

        result = commit_paste_import(
            pasted_text=pasted_text,
            imported_by=self.admin,
            preferred_course="MBBS",
        )

        self.assertTrue(result["success"])
        self.assertEqual(result["submitted_count"], 6)
        self.assertEqual(result["created_count"], 4)
        self.assertEqual(result["skipped_count"], 2)

        # Check created leads
        self.assertTrue(Lead.objects.filter(phone="8806856384").exists())
        self.assertTrue(Lead.objects.filter(phone="+8801712345678").exists())
        self.assertTrue(Lead.objects.filter(phone="03324809914").exists())
        self.assertTrue(Lead.objects.filter(phone="01147141414").exists())

        # Check skipped entries report
        invalid = result["invalid_entries"]
        self.assertEqual(len(invalid), 2)
        invalid_map = {item["original"]: item["reason"] for item in invalid}

        self.assertIn("0987654321", invalid_map)
        self.assertIn("leading 0", invalid_map["0987654321"].lower())

        self.assertIn("880123", invalid_map)
        self.assertIn("too short", invalid_map["880123"].lower())

    def test_8_csv_import_row_validation_and_landline_commit(self):
        # Valid Indian mobile row (including 8806856384)
        v1 = validate_row({"name": "Indian Student", "phone": "8806856384"}, 2)
        self.assertEqual(v1["errors"], [])
        self.assertEqual(v1["normalized_phone"], "8806856384")

        # Valid Bangladesh mobile row
        v2 = validate_row({"name": "BD Student", "phone": "01712345678"}, 3)
        self.assertEqual(v2["errors"], [])
        self.assertEqual(v2["normalized_phone"], "+8801712345678")

        # Valid Indian landline row (Excel-stripped leading 0)
        v_landline = validate_row({"name": "ASPAROT INTERNATIONAL", "phone": "3324809914"}, 4)
        self.assertEqual(v_landline["errors"], [])
        self.assertEqual(v_landline["normalized_phone"], "03324809914")
        self.assertEqual(v_landline["phone_type"], "indian_landline")

        # Invalid short 9-digit row
        v3 = validate_row({"name": "Short Phone", "phone": "638352222"}, 5)
        self.assertTrue(len(v3["errors"]) > 0)
        self.assertIn("too short", v3["errors"][0].lower())

        # Full CSV commit saves normalized dialable phone numbers for landlines & mobiles
        csv_bytes = (
            b"Name,Phone\n"
            b"ASPAROT INTERNATIONAL,3324809914\n"
            b"Global Opportunities,1147141414\n"
            b"Ambe Consultancy,2262946200\n"
            b"Amoza Travels,4424612898\n"
            b"Travel & Leisure,638352222\n"
            b"Blank Company,\n"
        )
        upload = SimpleUploadedFile("b2b_landlines.csv", csv_bytes, content_type="text/csv")
        commit_res = commit_import(
            upload,
            self.admin,
            preferred_course="OTHERS",
            preferred_course_custom="Apostille",
        )
        self.assertTrue(commit_res["success"])
        self.assertEqual(commit_res["created_count"], 4)
        self.assertEqual(commit_res["skipped_count"], 2)
        self.assertTrue(Lead.objects.filter(name="ASPAROT INTERNATIONAL", phone="03324809914").exists())
        self.assertTrue(Lead.objects.filter(name="Global Opportunities", phone="01147141414").exists())
        self.assertTrue(Lead.objects.filter(name="Ambe Consultancy", phone="02262946200").exists())
        self.assertTrue(Lead.objects.filter(name="Amoza Travels", phone="04424612898").exists())

    def test_8b_web_preview_and_import_landlines_with_submitted_action_fallback(self):
        self.client.force_login(self.admin)
        csv_bytes = (
            b"Name,Phone\n"
            b"ASPAROT INTERNATIONAL,3324809914\n"
            b"Global Opportunities,1147141414\n"
            b"Ambe Consultancy,2262946200\n"
            b"Travel & Leisure,638352222\n"
        )
        upload = SimpleUploadedFile("b2b_web.csv", csv_bytes, content_type="text/csv")
        preview_resp = self.client.post("/leads/import/", {
            "submitted_action": "preview",
            "import_method": "file",
            "preferred_course": "OTHERS",
            "preferred_course_custom": "Apostille",
            "file": upload,
        })
        self.assertEqual(preview_resp.status_code, 200)
        preview = preview_resp.context["preview"]
        self.assertEqual(preview["valid_count"], 3)
        self.assertEqual(preview["landline_count"], 3)
        self.assertEqual(preview["error_count"], 1)
        self.assertContains(preview_resp, "03324809914")
        self.assertContains(preview_resp, "01147141414")
        self.assertContains(preview_resp, "Landline")

        # Commit using submitted_action fallback (simulating button action fallback)
        import_resp = self.client.post("/leads/import/", {
            "submitted_action": "import",
            "import_method": "file",
            "preferred_course": "OTHERS",
            "preferred_course_custom": "Apostille",
            "import_token": preview["import_token"],
        })
        self.assertEqual(import_resp.status_code, 302)
        self.assertTrue(Lead.objects.filter(phone="03324809914").exists())
        self.assertTrue(Lead.objects.filter(phone="01147141414").exists())
        self.assertTrue(Lead.objects.filter(phone="02262946200").exists())

    def test_9_lead_form_validation(self):
        # Valid Indian mobile number
        f1 = LeadForm(data={"name": "Test User", "phone": "8806856384", "status": "PENDING"})
        self.assertTrue(f1.is_valid(), f"Errors: {f1.errors}")
        self.assertEqual(f1.cleaned_data["phone"], "8806856384")

        # Valid Bangladesh mobile number
        f2 = LeadForm(data={"name": "Test BD", "phone": "01712345678", "status": "PENDING"})
        self.assertTrue(f2.is_valid(), f"Errors: {f2.errors}")
        self.assertEqual(f2.cleaned_data["phone"], "+8801712345678")

        # Valid Indian landline number
        f_ll = LeadForm(data={"name": "Kolkata Office", "phone": "3324809914", "status": "PENDING"})
        self.assertTrue(f_ll.is_valid(), f"Errors: {f_ll.errors}")
        self.assertEqual(f_ll.cleaned_data["phone"], "03324809914")

        # Invalid number (too short)
        f3 = LeadForm(data={"name": "Invalid User", "phone": "638352222", "status": "PENDING"})
        self.assertFalse(f3.is_valid())
        self.assertIn("phone", f3.errors)
        self.assertIn("too short", f3.errors["phone"][0].lower())
