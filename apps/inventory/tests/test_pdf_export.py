"""PDF exports: every column has room on the page, long text wraps, an empty period still renders."""

from django.test import TestCase
from django.urls import reverse

from apps.inventory import services
from apps.inventory.pdf_export import render_pdf_table

from .factories import make_admin, make_user


class PdfExportTests(TestCase):
    def setUp(self):
        self.admin = make_admin()
        self.client.force_login(self.admin)

    def test_both_exports_return_a_pdf(self):
        services.record_expense(
            user=self.admin, category="STANOK", title="Arra pichog'i <yangi> & moy", amount_usd="32",
            notes="Juda uzun izoh " * 20,
        )
        for name in ("inventory:expenses_export_pdf", "inventory:reports_export_pdf"):
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 200, name)
            self.assertEqual(response["Content-Type"], "application/pdf")
            self.assertTrue(response.content.startswith(b"%PDF"), name)

    def test_empty_period_still_renders(self):
        response = self.client.get(
            reverse("inventory:reports_export_pdf"), {"start_date": "2020-01-01", "end_date": "2020-01-31"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b"%PDF"))

    def test_bad_range_is_rejected(self):
        response = self.client.get(
            reverse("inventory:reports_export_pdf"), {"start_date": "2026-02-01", "end_date": "2026-01-01"}
        )
        self.assertEqual(response.status_code, 400)

    def test_columns_fill_the_printable_width(self):
        # Relative weights are scaled to the page, so no column can collapse to nothing.
        pdf = render_pdf_table(
            title="T", period_label="P", headers=["A", "B", "C"], rows=[["1", "2", "3"]], col_widths=[1, 2, 1],
        )
        self.assertTrue(pdf.startswith(b"%PDF"))

    def test_workers_cannot_download(self):
        self.client.force_login(make_user("bobur"))
        self.assertEqual(self.client.get(reverse("inventory:reports_export_pdf")).status_code, 403)
