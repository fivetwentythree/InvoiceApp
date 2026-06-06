from __future__ import annotations

import tempfile
import unittest
from datetime import date, timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path

from clean_ledger.database import connect, reset_database
from clean_ledger.excel_import import import_excel_paste_jobs, parse_excel_paste, rate_ex_gst_from_inc_gst
from clean_ledger.excel_invoice import invoice_excel_workbook_bytes
from clean_ledger.pdf import invoice_pdf_bytes, invoice_pdf_payload, store_invoice_pdf
from clean_ledger.services import (
    calculate_totals,
    cents,
    create_draft_invoices,
    create_job,
    create_payment_allocation,
    delete_invoice,
    find_property_by_label,
    find_or_create_owner,
    find_or_create_property,
    get_invoice,
    get_invoice_lines,
    group_unbilled_jobs,
    import_bank_csv,
    import_jobs_csv,
    invoice_email_body,
    list_reconciliation_transactions,
    purge_inactive_uninvoiced_properties,
    remove_property,
    resolve_import_owner_property,
    send_invoice,
    update_owner_details,
    update_property_details,
)


class CleanLedgerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = connect(":memory:")
        reset_database(self.conn)

    def tearDown(self) -> None:
        self.conn.close()

    def owner_property(
        self,
        *,
        owner_name: str = "Harbour Property Group",
        email: str = "ap@example.com",
        invoice_number_seed: str | None = None,
    ):
        owner_id = find_or_create_owner(
            self.conn,
            owner_name,
            billing_email=email,
            default_rate_ex_gst_cents=cents("72.50"),
        )
        property_id = find_or_create_property(
            self.conn,
            owner_id,
            "12 Salamanca Place, Hobart TAS",
            nickname="Salamanca 12",
            invoice_number_seed=invoice_number_seed,
        )
        self.conn.commit()
        return owner_id, property_id

    def draft_invoice(self):
        owner_id, property_id = self.owner_property(invoice_number_seed="HPG001")
        create_job(
            self.conn,
            owner_id=owner_id,
            property_id=property_id,
            service_date="2026-05-03",
            description="Standard turnover clean",
            hours="2.5",
            rate_ex_gst_cents=cents("72.50"),
        )
        create_job(
            self.conn,
            owner_id=owner_id,
            property_id=property_id,
            service_date="2026-05-12",
            description="Deep clean",
            hours="4",
            rate_ex_gst_cents=cents("72.50"),
        )
        created = create_draft_invoices(self.conn, "2026-05")
        self.assertEqual(len(created), 1)
        return created[0]


class MoneyTests(CleanLedgerTestCase):
    def test_gst_rounding_uses_integer_cents(self) -> None:
        totals = calculate_totals("2.5", cents("72.50"))
        self.assertEqual(totals["amount_ex_gst_cents"], 18125)
        self.assertEqual(totals["gst_amount_cents"], 1813)
        self.assertEqual(totals["amount_inc_gst_cents"], 19938)

    def test_duplicate_job_is_skipped_deterministically(self) -> None:
        owner_id, property_id = self.owner_property()
        first_id, first_status = create_job(
            self.conn,
            owner_id=owner_id,
            property_id=property_id,
            service_date="2026-05-03",
            description="Standard turnover clean",
            hours="2.5",
            rate_ex_gst_cents=cents("72.50"),
        )
        second_id, second_status = create_job(
            self.conn,
            owner_id=owner_id,
            property_id=property_id,
            service_date="2026-05-03",
            description="Standard turnover clean",
            hours="2.5",
            rate_ex_gst_cents=cents("72.50"),
        )
        self.assertIsNotNone(first_id)
        self.assertEqual(first_status, "created")
        self.assertIsNone(second_id)
        self.assertEqual(second_status, "duplicate")

    def test_existing_owner_details_are_updated_from_manual_entry(self) -> None:
        owner_id = find_or_create_owner(
            self.conn,
            "Whiskey Owner",
            billing_email="old@example.com",
            default_rate_ex_gst_cents=cents("40.00"),
        )
        updated_id = find_or_create_owner(
            self.conn,
            "Whiskey Owner",
            billing_email="accounts@example.com",
            phone="0400 000 000",
            abn="12 345 678 901",
            billing_address_line_1="1 Billing Street, Hobart TAS",
            default_payment_terms_days=21,
            default_rate_ex_gst_cents=cents("45.00"),
        )
        owner = self.conn.execute("SELECT * FROM owners WHERE id = ?", (owner_id,)).fetchone()

        self.assertEqual(updated_id, owner_id)
        self.assertEqual(owner["billing_email"], "accounts@example.com")
        self.assertEqual(owner["phone"], "0400 000 000")
        self.assertEqual(owner["abn"], "12 345 678 901")
        self.assertEqual(owner["billing_address_line_1"], "1 Billing Street, Hobart TAS")
        self.assertEqual(owner["default_payment_terms_days"], 21)
        self.assertEqual(owner["default_rate_ex_gst_cents"], cents("45.00"))

    def test_manual_property_owner_details_match_imported_placeholder_property(self) -> None:
        owner_id = find_or_create_owner(self.conn, "Warwick Owner")
        property_id = find_or_create_property(self.conn, owner_id, "Warwick", nickname="Warwick")
        create_job(
            self.conn,
            owner_id=owner_id,
            property_id=property_id,
            service_date="2026-05-31",
            description="Airbnb Cleaning",
            hours="3",
            rate_ex_gst_cents=cents("45.00"),
        )

        matched_property = find_property_by_label(self.conn, "Warwick")
        self.assertEqual(matched_property["id"], property_id)
        update_owner_details(
            self.conn,
            int(matched_property["owner_id"]),
            name="Stuart Thissen",
            billing_email="stuart@gmail.com",
        )
        update_property_details(
            self.conn,
            int(matched_property["id"]),
            address_line_1="1/34, Warwick Street, Hobart TAS 7000",
            nickname="Warwick",
        )
        job = self.conn.execute(
            """
            SELECT o.name AS owner_name, p.address_line_1
            FROM cleaning_jobs j
            JOIN owners o ON o.id = j.owner_id
            JOIN properties p ON p.id = j.property_id
            WHERE j.id = 1
            """
        ).fetchone()

        self.assertEqual(job["owner_name"], "Stuart Thissen")
        self.assertEqual(job["address_line_1"], "1/34, Warwick Street, Hobart TAS 7000")

    def test_import_reuses_corrected_property_owner_by_label(self) -> None:
        owner_id = find_or_create_owner(self.conn, "Warwick Owner")
        property_id = find_or_create_property(self.conn, owner_id, "Warwick", nickname="Warwick")
        update_owner_details(
            self.conn,
            owner_id,
            name="Stuart Thiessen",
            billing_email="stuart@example.com",
        )
        update_property_details(
            self.conn,
            property_id,
            address_line_1="214 Warwick Street, West Hobart TAS 7000",
            nickname="Warwick",
        )

        result = import_jobs_csv(
            self.conn,
            "\n".join(
                [
                    "service_date,property_nickname,property_address,owner_name,owner_email,hours,rate_ex_gst,description",
                    "2026-05-31,Warwick,,Warwick Owner,,3,45,Airbnb Cleaning",
                ]
            ),
        )
        job = self.conn.execute("SELECT * FROM cleaning_jobs").fetchone()
        property_count = self.conn.execute("SELECT COUNT(*) AS count FROM properties").fetchone()
        owner_count = self.conn.execute("SELECT COUNT(*) AS count FROM owners").fetchone()

        self.assertEqual(result["imported"], 1)
        self.assertEqual(job["property_id"], property_id)
        self.assertEqual(job["owner_id"], owner_id)
        self.assertEqual(property_count["count"], 1)
        self.assertEqual(owner_count["count"], 1)

    def test_import_resolver_does_not_use_conflicting_owner_for_existing_property(self) -> None:
        owner_id = find_or_create_owner(self.conn, "Stuart Thiessen")
        property_id = find_or_create_property(self.conn, owner_id, "Warwick", nickname="Warwick")

        resolved_owner_id, resolved_property_id = resolve_import_owner_property(
            self.conn,
            property_label="Warwick",
            owner_name="Warwick Owner",
            property_nickname="Warwick",
            default_rate_ex_gst_cents=cents("45.00"),
        )

        self.assertEqual(resolved_owner_id, owner_id)
        self.assertEqual(resolved_property_id, property_id)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS count FROM owners").fetchone()["count"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS count FROM properties").fetchone()["count"], 1)

    def test_removed_property_is_soft_deleted_and_not_import_matched(self) -> None:
        owner_id = find_or_create_owner(self.conn, "Warwick Owner")
        property_id = find_or_create_property(self.conn, owner_id, "Warwick", nickname="Warwick")

        self.assertIsNotNone(find_property_by_label(self.conn, "Warwick"))
        remove_property(self.conn, property_id)
        property_row = self.conn.execute(
            "SELECT active FROM properties WHERE id = ?",
            (property_id,),
        ).fetchone()

        self.assertEqual(property_row["active"], 0)
        self.assertIsNone(find_property_by_label(self.conn, "Warwick"))

    def test_cleanup_purges_inactive_uninvoiced_properties(self) -> None:
        owner_id = find_or_create_owner(self.conn, "Removed Owner")
        property_id = find_or_create_property(self.conn, owner_id, "Removed Property", nickname="Removed")
        create_job(
            self.conn,
            owner_id=owner_id,
            property_id=property_id,
            service_date="2026-05-31",
            description="Airbnb Cleaning",
            hours="3",
            rate_ex_gst_cents=cents("45.00"),
        )
        remove_property(self.conn, property_id)

        result = purge_inactive_uninvoiced_properties(self.conn)
        property_count = self.conn.execute("SELECT COUNT(*) AS count FROM properties").fetchone()
        job_count = self.conn.execute("SELECT COUNT(*) AS count FROM cleaning_jobs").fetchone()
        owner = self.conn.execute("SELECT active FROM owners WHERE id = ?", (owner_id,)).fetchone()

        self.assertEqual(result, {"properties": 1, "jobs": 1, "owners_deactivated": 1})
        self.assertEqual(property_count["count"], 0)
        self.assertEqual(job_count["count"], 0)
        self.assertEqual(owner["active"], 0)

    def test_cleanup_keeps_inactive_properties_with_invoice_history(self) -> None:
        invoice_id = self.draft_invoice()
        prop = self.conn.execute("SELECT property_id FROM cleaning_jobs LIMIT 1").fetchone()
        remove_property(self.conn, int(prop["property_id"]))

        result = purge_inactive_uninvoiced_properties(self.conn)
        invoice = get_invoice(self.conn, invoice_id)
        property_count = self.conn.execute("SELECT COUNT(*) AS count FROM properties").fetchone()
        job_count = self.conn.execute("SELECT COUNT(*) AS count FROM cleaning_jobs").fetchone()

        self.assertEqual(result, {"properties": 0, "jobs": 0, "owners_deactivated": 0})
        self.assertIsNotNone(invoice)
        self.assertEqual(property_count["count"], 1)
        self.assertEqual(job_count["count"], 2)

    def test_excel_paste_parser_ignores_extras_and_total_rows(self) -> None:
        text = "\n".join(
            [
                "Date\tproperty\tHr\tRate incl.GST\tIncome",
                "46164\t680 sb\t4\t49.5\t198",
                "\textras\t\t\t235",
                "Total\t\t\t\t5531.5",
            ]
        )
        rows, errors = parse_excel_paste(text)

        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].service_date, "2026-05-22")
        self.assertEqual(rows[0].property_label, "680 sb")
        self.assertEqual(rate_ex_gst_from_inc_gst(rows[0].rate_inc_gst_cents), cents("45.00"))

    def test_excel_paste_import_creates_jobs_from_may_sheet_shape(self) -> None:
        text = "\n".join(
            [
                "Date\tproperty\tHr\tRate incl.GST\tIncome",
                "46164\t680 sb\t4\t49.5\t198",
                "46167\t680 sb\t4\t49.5\t198",
                "\textras\t\t\t235",
            ]
        )
        result = import_excel_paste_jobs(self.conn, text)
        jobs = self.conn.execute("SELECT * FROM cleaning_jobs ORDER BY service_date").fetchall()

        self.assertEqual(result["imported"], 2)
        self.assertEqual(result["errors"], 0)
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0]["rate_ex_gst_cents"], cents("45.00"))
        self.assertEqual(jobs[0]["amount_inc_gst_cents"], cents("198.00"))


class InvoiceTests(CleanLedgerTestCase):
    def test_month_end_generates_one_invoice_per_property(self) -> None:
        invoice_id = self.draft_invoice()
        invoice = get_invoice(self.conn, invoice_id)
        lines = get_invoice_lines(self.conn, invoice_id)
        jobs = self.conn.execute("SELECT status, invoice_id FROM cleaning_jobs").fetchall()

        self.assertEqual(invoice["status"], "draft")
        self.assertEqual(invoice["issue_date"], "2026-05-31")
        self.assertEqual(invoice["amount_outstanding_cents"], invoice["total_inc_gst_cents"])
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(job["status"] == "draft_invoice" for job in jobs))
        self.assertTrue(all(job["invoice_id"] == invoice_id for job in jobs))

    def test_property_invoice_number_sequence_is_used_and_incremented(self) -> None:
        owner_id, property_id = self.owner_property(invoice_number_seed="STSB070")
        create_job(
            self.conn,
            owner_id=owner_id,
            property_id=property_id,
            service_date="2026-05-03",
            description="Standard turnover clean",
            hours="2.5",
            rate_ex_gst_cents=cents("72.50"),
        )
        first_created = create_draft_invoices(self.conn, "2026-05")
        first_invoice = get_invoice(self.conn, first_created[0])
        create_job(
            self.conn,
            owner_id=owner_id,
            property_id=property_id,
            service_date="2026-06-03",
            description="Standard turnover clean",
            hours="2.5",
            rate_ex_gst_cents=cents("72.50"),
        )
        second_created = create_draft_invoices(self.conn, "2026-06")
        second_invoice = get_invoice(self.conn, second_created[0])
        prop = self.conn.execute("SELECT * FROM properties WHERE id = ?", (property_id,)).fetchone()

        self.assertEqual(first_invoice["invoice_number"], "STSB070")
        self.assertEqual(second_invoice["invoice_number"], "STSB071")
        self.assertEqual(prop["next_invoice_number"], 72)
        self.assertEqual(prop["invoice_number_padding"], 3)

    def test_saving_property_invoice_number_renumbers_existing_invoice(self) -> None:
        owner_id, property_id = self.owner_property(invoice_number_seed="HPG001")
        create_job(
            self.conn,
            owner_id=owner_id,
            property_id=property_id,
            service_date="2026-05-03",
            description="Standard turnover clean",
            hours="2.5",
            rate_ex_gst_cents=cents("72.50"),
        )
        created = create_draft_invoices(self.conn, "2026-05")
        before = get_invoice(self.conn, created[0])
        self.conn.execute("UPDATE invoices SET status = 'sent' WHERE id = ?", (created[0],))

        update_property_details(self.conn, property_id, invoice_number_seed="STSB070")
        after = get_invoice(self.conn, created[0])
        prop = self.conn.execute("SELECT * FROM properties WHERE id = ?", (property_id,)).fetchone()

        self.assertEqual(before["invoice_number"], "HPG001")
        self.assertEqual(after["invoice_number"], "STSB070")
        self.assertEqual(prop["next_invoice_number"], 71)

    def test_missing_owner_email_does_not_block_draft_generation(self) -> None:
        owner_id, property_id = self.owner_property(email="", invoice_number_seed="HPG001")
        create_job(
            self.conn,
            owner_id=owner_id,
            property_id=property_id,
            service_date="2026-05-03",
            description="Standard turnover clean",
            hours="2.5",
            rate_ex_gst_cents=cents("72.50"),
        )
        groups = group_unbilled_jobs(self.conn, "2026-05")
        created = create_draft_invoices(self.conn, "2026-05")

        self.assertEqual(groups[0].issues, [])
        self.assertEqual(len(created), 1)

    def test_missing_property_invoice_number_blocks_draft_generation(self) -> None:
        owner_id, property_id = self.owner_property()
        create_job(
            self.conn,
            owner_id=owner_id,
            property_id=property_id,
            service_date="2026-05-03",
            description="Standard turnover clean",
            hours="2.5",
            rate_ex_gst_cents=cents("72.50"),
        )
        groups = group_unbilled_jobs(self.conn, "2026-05")
        created = create_draft_invoices(self.conn, "2026-05")

        self.assertEqual(groups[0].issues, ["Missing property invoice number"])
        self.assertEqual(created, [])

    def test_delete_invoice_removes_invoice_and_source_jobs(self) -> None:
        invoice_id = self.draft_invoice()

        result = delete_invoice(self.conn, invoice_id)
        invoice = get_invoice(self.conn, invoice_id)
        lines = get_invoice_lines(self.conn, invoice_id)
        jobs = self.conn.execute(
            "SELECT status, invoice_id FROM cleaning_jobs ORDER BY id"
        ).fetchall()
        month_end_groups = group_unbilled_jobs(self.conn, "2026-05")

        self.assertEqual(result["invoice_number"], "HPG001")
        self.assertEqual(result["jobs_deleted"], 2)
        self.assertIsNone(invoice)
        self.assertEqual(lines, [])
        self.assertEqual(jobs, [])
        self.assertEqual(month_end_groups, [])

    def test_delete_invoice_clears_reconciliation_suggestions(self) -> None:
        invoice_id = self.draft_invoice()
        self.conn.execute(
            """
            INSERT INTO bank_transactions (
                transaction_date, description, credit_cents, amount_cents, unique_hash,
                status, suggested_invoice_id, match_reason
            )
            VALUES ('2026-06-04', 'Possible payment HPG001', 1000, 1000, 'suggested-hash',
                    'suggested', ?, 'candidate')
            """,
            (invoice_id,),
        )

        delete_invoice(self.conn, invoice_id)
        tx = self.conn.execute("SELECT * FROM bank_transactions WHERE unique_hash = 'suggested-hash'").fetchone()

        self.assertEqual(tx["status"], "unreconciled")
        self.assertIsNone(tx["suggested_invoice_id"])
        self.assertIsNone(tx["match_reason"])

    def test_delete_invoice_with_payment_history_is_blocked(self) -> None:
        invoice_id = self.draft_invoice()
        create_payment_allocation(
            self.conn,
            bank_transaction_id=None,
            invoice_id=invoice_id,
            amount_cents=cents("10.00"),
            received_date="2026-06-04",
            payer_description="Part payment",
            allocation_type="manual",
        )

        with self.assertRaisesRegex(ValueError, "payment history"):
            delete_invoice(self.conn, invoice_id)

        self.assertIsNotNone(get_invoice(self.conn, invoice_id))

    def test_delete_middle_invoice_shifts_property_sequence(self) -> None:
        owner_id, property_id = self.owner_property(invoice_number_seed="STSB070")
        for service_date in ("2026-05-03", "2026-06-03", "2026-07-03"):
            create_job(
                self.conn,
                owner_id=owner_id,
                property_id=property_id,
                service_date=service_date,
                description="Standard turnover clean",
                hours="2.5",
                rate_ex_gst_cents=cents("72.50"),
            )
        may_id = create_draft_invoices(self.conn, "2026-05")[0]
        june_id = create_draft_invoices(self.conn, "2026-06")[0]
        july_id = create_draft_invoices(self.conn, "2026-07")[0]

        result = delete_invoice(self.conn, june_id)
        may_invoice = get_invoice(self.conn, may_id)
        june_invoice = get_invoice(self.conn, june_id)
        july_invoice = get_invoice(self.conn, july_id)
        prop = self.conn.execute("SELECT * FROM properties WHERE id = ?", (property_id,)).fetchone()
        deleted_jobs = self.conn.execute(
            "SELECT status, invoice_id FROM cleaning_jobs WHERE service_date = '2026-06-03'"
        ).fetchall()
        month_end_groups = group_unbilled_jobs(self.conn, "2026-06")

        self.assertEqual(result["invoice_number"], "STSB071")
        self.assertEqual(result["jobs_deleted"], 1)
        self.assertEqual(result["renumbered_invoices"], [{"invoice_id": july_id, "old": "STSB072", "new": "STSB071"}])
        self.assertEqual(may_invoice["invoice_number"], "STSB070")
        self.assertIsNone(june_invoice)
        self.assertEqual(july_invoice["invoice_number"], "STSB071")
        self.assertEqual(prop["next_invoice_number"], 72)
        self.assertEqual(deleted_jobs, [])
        self.assertEqual(month_end_groups, [])

    def test_delete_latest_invoice_rolls_back_next_number(self) -> None:
        owner_id, property_id = self.owner_property(invoice_number_seed="STSB070")
        for service_date in ("2026-05-03", "2026-06-03"):
            create_job(
                self.conn,
                owner_id=owner_id,
                property_id=property_id,
                service_date=service_date,
                description="Standard turnover clean",
                hours="2.5",
                rate_ex_gst_cents=cents("72.50"),
            )
        create_draft_invoices(self.conn, "2026-05")
        june_id = create_draft_invoices(self.conn, "2026-06")[0]

        result = delete_invoice(self.conn, june_id)
        prop = self.conn.execute("SELECT * FROM properties WHERE id = ?", (property_id,)).fetchone()

        self.assertEqual(result["invoice_number"], "STSB071")
        self.assertEqual(result["jobs_deleted"], 1)
        self.assertEqual(result["renumbered_invoices"], [])
        self.assertEqual(prop["next_invoice_number"], 71)

    def test_delete_blocks_when_later_invoice_has_payment_history(self) -> None:
        owner_id, property_id = self.owner_property(invoice_number_seed="STSB070")
        for service_date in ("2026-05-03", "2026-06-03"):
            create_job(
                self.conn,
                owner_id=owner_id,
                property_id=property_id,
                service_date=service_date,
                description="Standard turnover clean",
                hours="2.5",
                rate_ex_gst_cents=cents("72.50"),
            )
        may_id = create_draft_invoices(self.conn, "2026-05")[0]
        june_id = create_draft_invoices(self.conn, "2026-06")[0]
        create_payment_allocation(
            self.conn,
            bank_transaction_id=None,
            invoice_id=june_id,
            amount_cents=cents("10.00"),
            received_date="2026-06-04",
            payer_description="Part payment",
            allocation_type="manual",
        )

        with self.assertRaisesRegex(ValueError, "payment history"):
            delete_invoice(self.conn, may_id)

        self.assertEqual(get_invoice(self.conn, may_id)["invoice_number"], "STSB070")
        self.assertEqual(get_invoice(self.conn, june_id)["invoice_number"], "STSB071")

    def test_send_invoice_locks_jobs_and_stores_pdf_snapshot(self) -> None:
        invoice_id = self.draft_invoice()
        with tempfile.TemporaryDirectory() as pdf_dir, tempfile.TemporaryDirectory() as email_dir:
            pdf_file_id = store_invoice_pdf(self.conn, invoice_id, Path(pdf_dir))
            send_invoice(
                self.conn,
                invoice_id,
                pdf_file_id=pdf_file_id,
                email_body="Please pay this invoice.",
                email_dir=Path(email_dir),
            )
            invoice = get_invoice(self.conn, invoice_id)
            jobs = self.conn.execute("SELECT status FROM cleaning_jobs").fetchall()
            emails = list(Path(email_dir).glob("*.eml"))
            message = BytesParser(policy=policy.default).parsebytes(emails[0].read_bytes())
            attachments = list(message.iter_attachments())

        self.assertEqual(invoice["status"], "sent")
        self.assertIsNotNone(invoice["sent_at"])
        self.assertEqual(invoice["pdf_file_id"], pdf_file_id)
        self.assertTrue(all(job["status"] == "invoiced" for job in jobs))
        self.assertEqual(len(emails), 1)
        self.assertEqual(message["To"], "ap@example.com")
        self.assertIn("Tax Invoice HPG001", message["Subject"])
        self.assertIn("Please pay this invoice.", message.get_body(preferencelist=("plain",)).get_content())
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0].get_content_type(), "application/pdf")
        self.assertEqual(attachments[0].get_filename(), "HPG001.pdf")
        self.assertEqual(list(message.iter_parts())[-1].get_filename(), "HPG001.pdf")

    def test_invoice_email_body_uses_requested_client_copy(self) -> None:
        invoice_id = self.draft_invoice()
        body = invoice_email_body(self.conn, invoice_id)

        self.assertIn("Hi Harbour,", body)
        self.assertIn("Hope this email finds you well.", body)
        self.assertIn("Please find attached the Invoice for May 2026", body)
        self.assertIn("The Total Amount Due is to be paid within the next 7 days", body)
        self.assertNotIn("The Total Amount Due of", body)
        self.assertIn(
            "Thank You & Kind Regards,\n\nAccount Name: Clean Ledger Demo Co\nBSB: 123-456\nAccount Number: 12345678",
            body,
        )
        self.assertTrue(body.endswith("Payment Reference: HPG001"))

    def test_owner_terms_update_recalculates_open_invoice_due_date(self) -> None:
        invoice_id = self.draft_invoice()
        invoice = get_invoice(self.conn, invoice_id)

        update_owner_details(
            self.conn,
            int(invoice["owner_id"]),
            default_payment_terms_days=7,
        )
        updated = get_invoice(self.conn, invoice_id)
        expected_due_date = (
            date.fromisoformat(invoice["issue_date"]) + timedelta(days=7)
        ).isoformat()

        self.assertEqual(updated["due_date"], expected_due_date)

    def test_invoice_pdf_is_rendered_from_invoice_payload(self) -> None:
        invoice_id = self.draft_invoice()
        payload = invoice_pdf_payload(self.conn, invoice_id)
        pdf = invoice_pdf_bytes(self.conn, invoice_id)

        self.assertEqual(payload["invoice"]["invoice_number"], "HPG001")
        self.assertEqual(len(payload["lines"]), 2)
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertGreater(len(pdf), 3000)

    def test_invoice_excel_export_is_xlsx_package(self) -> None:
        invoice_id = self.draft_invoice()
        data = invoice_excel_workbook_bytes(self.conn, invoice_id)

        self.assertTrue(data.startswith(b"PK"))
        self.assertIn(b"xl/workbook.xml", data)


class ReconciliationTests(CleanLedgerTestCase):
    def sent_invoice(self):
        invoice_id = self.draft_invoice()
        self.conn.execute("UPDATE invoices SET status = 'sent' WHERE id = ?", (invoice_id,))
        self.conn.execute("UPDATE cleaning_jobs SET status = 'invoiced' WHERE invoice_id = ?", (invoice_id,))
        self.conn.commit()
        return get_invoice(self.conn, invoice_id)

    def test_exact_reference_auto_matches_and_duplicate_import_is_skipped(self) -> None:
        invoice = self.sent_invoice()
        csv_text = "\n".join(
            [
                "date,description,credit,debit,balance,account",
                f"2026-06-04,Payment {invoice['invoice_number']},{invoice['amount_outstanding_cents'] / 100:.2f},,1000.00,main",
            ]
        )
        result = import_bank_csv(self.conn, csv_text)
        duplicate_result = import_bank_csv(self.conn, csv_text)
        paid_invoice = get_invoice(self.conn, invoice["id"])
        tx = list_reconciliation_transactions(self.conn)[0]

        self.assertEqual(result["imported"], 1)
        self.assertEqual(duplicate_result["duplicates"], 1)
        self.assertEqual(paid_invoice["status"], "paid")
        self.assertEqual(paid_invoice["amount_outstanding_cents"], 0)
        self.assertEqual(tx["status"], "matched")

    def test_no_reference_exact_amount_with_strong_owner_hint_auto_matches(self) -> None:
        invoice = self.sent_invoice()
        csv_text = "\n".join(
            [
                "date,description,credit,debit,balance,account",
                f"2026-06-04,Harbour Property Group payment,{invoice['amount_outstanding_cents'] / 100:.2f},,1000.00,main",
            ]
        )
        import_bank_csv(self.conn, csv_text)
        tx = list_reconciliation_transactions(self.conn)[0]
        invoice_after = get_invoice(self.conn, invoice["id"])

        self.assertEqual(tx["status"], "matched")
        self.assertEqual(invoice_after["status"], "paid")

    def test_commonwealth_style_csv_without_iso_dates_is_imported(self) -> None:
        invoice = self.sent_invoice()
        csv_text = "\n".join(
            [
                "Date,Amount,Description,Balance",
                f"04/06/2026,{invoice['amount_outstanding_cents'] / 100:.2f} CR,Payment {invoice['invoice_number']},1000.00",
            ]
        )
        result = import_bank_csv(self.conn, csv_text, filename="cba.csv")
        tx = list_reconciliation_transactions(self.conn)[0]

        self.assertEqual(result["imported"], 1)
        self.assertEqual(tx["transaction_date"], "2026-06-04")
        self.assertEqual(tx["status"], "matched")

    def test_no_reference_ambiguous_exact_amount_is_exception(self) -> None:
        first = self.sent_invoice()
        owner_id = find_or_create_owner(
            self.conn,
            "Salamanca Holdings",
            billing_email="sal@example.com",
            default_rate_ex_gst_cents=cents("72.50"),
        )
        property_id = find_or_create_property(
            self.conn,
            owner_id,
            "44 Battery Point Road, Hobart TAS",
            nickname="Battery Point 44",
            invoice_number_seed="BPT001",
        )
        create_job(
            self.conn,
            owner_id=owner_id,
            property_id=property_id,
            service_date="2026-05-03",
            description="Standard turnover clean",
            hours="6.5",
            rate_ex_gst_cents=cents("72.50"),
        )
        second_id = create_draft_invoices(self.conn, "2026-05")[0]
        self.conn.execute("UPDATE invoices SET status = 'sent' WHERE id = ?", (second_id,))
        self.conn.execute("UPDATE cleaning_jobs SET status = 'invoiced' WHERE invoice_id = ?", (second_id,))
        self.conn.commit()

        csv_text = "\n".join(
            [
                "date,description,credit,debit,balance,account",
                f"2026-06-04,Invoice payment,{first['amount_outstanding_cents'] / 100:.2f},,1000.00,main",
            ]
        )
        import_bank_csv(self.conn, csv_text)
        tx = list_reconciliation_transactions(self.conn)[0]

        self.assertEqual(tx["status"], "exception")
        self.assertIn("Ambiguous", tx["match_reason"])


if __name__ == "__main__":
    unittest.main()
