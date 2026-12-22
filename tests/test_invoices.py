import unittest
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from ecopark_sync.invoices import (
    INVOICE_BUYERS,
    amount_in_words,
    format_invoice_money,
    invoice_filename,
    render_invoice_docx,
)
from ecopark_sync.models import Accrual, Base, Invoice, OwnerPlot
from ecopark_sync.web import create_app


class InvoiceFormattingTest(unittest.TestCase):
    def test_formats_amount_in_words_like_paper_invoice(self):
        self.assertEqual(
            amount_in_words(Decimal("1881")),
            "Одна тысяча восемьсот восемьдесят один руб. 00 коп.",
        )
        self.assertEqual(amount_in_words(Decimal("2002.5")), "Две тысячи два руб. 50 коп.")
        self.assertEqual(
            amount_in_words(Decimal("1211011")),
            "Один миллион двести одиннадцать тысяч одиннадцать руб. 00 коп.",
        )
        self.assertEqual(format_invoice_money(Decimal("1881")), "1 881,00")

    def test_renders_docx_with_footer_and_values(self):
        invoice = SimpleNamespace(
            number=10,
            plot_number="12",
            period=date(2026, 6, 1),
            invoice_date=date(2026, 7, 1),
            buyer='ООО "Ромашка" & Ко',
            basis="Членские взносы за июнь 2026 участок 12",
            item_name="Членские взносы",
            amount=Decimal("1881"),
        )
        with ZipFile(render_invoice_docx(invoice)) as package:
            document = package.read("word/document.xml").decode("utf-8")
            self.assertTrue(package.read("word/media/invoice_footer.jpg").startswith(b"\xff\xd8"))

        self.assertIn("Счёт на оплату №10 от 01.07.2026", document)
        self.assertIn('ООО "Ромашка" &amp; Ко', document)
        self.assertIn("Одна тысяча восемьсот восемьдесят один руб. 00 коп.", document)
        self.assertEqual(invoice_filename(invoice), "Счет уч 12 июнь26 №10.pdf")


class InvoiceRouteTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite+pysqlite:///:memory:", future=True)
        Base.metadata.create_all(engine)
        self.Session = sessionmaker(bind=engine, expire_on_commit=False, future=True)
        synced_at = datetime(2026, 7, 1, 12, 0)
        with self.Session() as session:
            session.add(OwnerPlot(
                id="owner-plot-12",
                owner_id="owner-12",
                owner='ООО "РУССТРОЙГРУПП"',
                phone="",
                plot_id="plot-12",
                plot_number="12",
                account="000012",
                presentation="участок 12",
                organization_id="org-1",
                sync_run_id=1,
                synced_at=synced_at,
            ))
            for index, (accrual_date, amount) in enumerate((
                (datetime(2026, 6, 30), Decimal("1500")),
                (datetime(2026, 6, 30), Decimal("381")),
                (datetime(2026, 7, 31), Decimal("9999")),
            )):
                session.add(Accrual(
                    id=f"accrual-{index}",
                    document_id=f"doc-{index}",
                    document="Начисление",
                    date=accrual_date,
                    number=str(index),
                    owner_plot_id="owner-plot-12",
                    contribution_id="c-1",
                    contribution="Членский взнос",
                    amount=amount,
                    quantity=Decimal("1"),
                    source="test",
                    sync_run_id=1,
                    synced_at=synced_at,
                ))
            session.commit()
        self.rendered = []

    def fake_convert(self, document, converter=None, timeout=120):
        document.seek(0)
        self.rendered.append(document.read())
        return BytesIO(b"%PDF-1.7\n%%EOF\n")

    def client(self):
        return create_app().test_client()

    def post_invoice(self, client, **data):
        form = {
            "period": "2026-06",
            "number": "10",
            "invoice_date": "2026-07-01",
            "item_name": "Членские взносы",
            "buyer": INVOICE_BUYERS["12"],
        }
        form.update(data)
        return client.post("/admin/plots/owner-plot-12/invoices", data=form)

    def test_creates_invoice_from_monthly_accruals_and_downloads_pdf(self):
        with patch("ecopark_sync.web.make_session_factory", return_value=self.Session), patch(
            "ecopark_sync.invoices.convert_docx_to_pdf", side_effect=self.fake_convert
        ):
            client = self.client()
            response = self.post_invoice(client)
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response.headers["Location"].endswith("/admin/invoices/10.pdf"))

            pdf = client.get(response.headers["Location"])

        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf.mimetype, "application/pdf")
        with self.Session() as session:
            invoice = session.scalar(select(Invoice))
        self.assertEqual(invoice.amount, Decimal("1881.00"))
        self.assertEqual(invoice.period, date(2026, 6, 1))
        self.assertEqual(invoice.basis, "Членские взносы за июнь 2026 участок 12")
        with ZipFile(BytesIO(self.rendered[0])) as package:
            document = package.read("word/document.xml").decode("utf-8")
        self.assertIn("РУССТРОЙГРУПП", document)

    def test_refuses_second_invoice_for_same_month(self):
        with patch("ecopark_sync.web.make_session_factory", return_value=self.Session):
            client = self.client()
            self.post_invoice(client)
            response = self.post_invoice(client, number="11", amount="100")

        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/plots/owner-plot-12", response.headers["Location"])
        with self.Session() as session:
            self.assertEqual([invoice.number for invoice in session.scalars(select(Invoice))], [10])

    def test_requires_manual_amount_when_month_has_no_accruals(self):
        with patch("ecopark_sync.web.make_session_factory", return_value=self.Session):
            response = self.post_invoice(self.client(), period="2026-05")
            manual = self.post_invoice(self.client(), period="2026-05", amount="1 881,50")

        self.assertIn("/admin/plots/owner-plot-12", response.headers["Location"])
        self.assertTrue(manual.headers["Location"].endswith("/admin/invoices/10.pdf"))
        with self.Session() as session:
            self.assertEqual(session.scalar(select(Invoice)).amount, Decimal("1881.50"))

    def test_deleted_invoice_can_be_issued_again_with_another_number(self):
        with patch("ecopark_sync.web.make_session_factory", return_value=self.Session):
            client = self.client()
            self.post_invoice(client, number="100")
            deleted = client.post("/admin/invoices/100/delete")
            reissued = self.post_invoice(client, number="10")

        self.assertIn("/admin/plots/owner-plot-12", deleted.headers["Location"])
        self.assertTrue(reissued.headers["Location"].endswith("/admin/invoices/10.pdf"))
        with self.Session() as session:
            self.assertEqual([invoice.number for invoice in session.scalars(select(Invoice))], [10])

    def test_plot_page_shows_invoice_form_for_legal_entity_plot(self):
        with patch("ecopark_sync.web.make_session_factory", return_value=self.Session):
            page = self.client().get("/admin/plots/owner-plot-12")

        html = page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Счёт на оплату (юрлицо)", html)
        self.assertIn('name="number" min="1" value="1"', html)


if __name__ == "__main__":
    unittest.main()
