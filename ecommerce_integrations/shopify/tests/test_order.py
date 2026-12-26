# Copyright (c) 2021, Frappe and Contributors
# See LICENSE

import unittest
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import nowdate

from ecommerce_integrations.shopify.order import get_order_items, update_taxes_with_shipping_lines
from ecommerce_integrations.utils.price_list import get_dummy_price_list
from ecommerce_integrations.utils.taxation import (
	ITEM_WISE_TAX_KEY,
	copy_item_wise_tax_details,
	set_item_wise_tax_details,
)


class TestOrder(IntegrationTestCase):
	def test_sync_with_variants(self):
		pass

	@patch("ecommerce_integrations.shopify.order.get_item_code", return_value="_Test Item")
	def test_fully_discounted_line_is_marked_free(self, _):
		# 100% discount code allocated across the line -> nets to 0
		line_items = [
			{
				"name": "Free Tea",
				"quantity": 2,
				"price": "13.95",
				"product_exists": True,
				"discount_allocations": [{"amount": "27.90"}],
			},
			# partially discounted line must stay a normal, priced row
			{
				"name": "Discounted Tea",
				"quantity": 1,
				"price": "10.00",
				"product_exists": True,
				"discount_allocations": [{"amount": "1.00"}],
			},
		]

		items = get_order_items(
			line_items, frappe._dict(warehouse="_Test Warehouse"), delivery_date=None, taxes_inclusive=False
		)

		self.assertEqual(items[0]["rate"], 0)
		self.assertEqual(items[0]["is_free_item"], 1)
		# 100% discount forces the computed rate to 0 even if a price list rate is fetched
		self.assertEqual(items[0]["discount_percentage"], 100)
		self.assertEqual(items[1]["rate"], 9.0)
		self.assertEqual(items[1]["is_free_item"], 0)
		self.assertEqual(items[1]["discount_percentage"], 0)

	def test_free_lines_keep_zero_rate_on_sales_order(self):
		# ERPNext falls back to the default price list for items missing from the dummy one;
		# a free line must not pick up that price
		price_list = frappe.db.get_single_value("Selling Settings", "selling_price_list")
		for item_code in ("_Test Shopify Free Item", "_Test Shopify Shipping"):
			if not frappe.db.exists("Item", item_code):
				item = frappe.get_doc(
					doctype="Item",
					item_code=item_code,
					item_group="All Item Groups",
					stock_uom="Nos",
					is_stock_item=0,
				)
				# skip the upload to Shopify that other tests enable in Shopify Setting
				item.flags.from_integration = True
				item.insert()
			frappe.get_doc(
				doctype="Item Price", item_code=item_code, price_list=price_list, price_list_rate=15
			).insert()
		frappe.db.set_single_value("Selling Settings", "fallback_to_default_price_list", 1)
		if not frappe.db.exists("Customer", "_Test Shopify Customer"):
			frappe.get_doc(doctype="Customer", customer_name="_Test Shopify Customer").insert()

		setting = frappe._dict(add_shipping_as_item=1, shipping_item="_Test Shopify Shipping", warehouse=None)
		with patch(
			"ecommerce_integrations.shopify.order.get_item_code", return_value="_Test Shopify Free Item"
		):
			items = get_order_items(
				[
					{
						"name": "Free Tea",
						"quantity": 1,
						"price": "15.00",
						"product_exists": True,
						"discount_allocations": [{"amount": "15.00"}],
					}
				],
				setting,
				delivery_date=nowdate(),
				taxes_inclusive=False,
			)
		shipping_lines = [
			# free shipping rate: Shopify sends the price as the string "0.00"
			{"title": "Free Shipping", "price": "0.00", "tax_lines": []},
			# free shipping discount code allocated across a paid rate -> nets to 0
			{
				"title": "Standard",
				"price": "15.00",
				"discount_allocations": [{"amount": "15.00"}],
				"tax_lines": [],
			},
			# a paid rate must stay a normal, priced row
			{"title": "Express", "price": "25.00", "tax_lines": []},
		]
		update_taxes_with_shipping_lines([], shipping_lines, setting, items)

		so = frappe.get_doc(
			doctype="Sales Order",
			customer="_Test Shopify Customer",
			company=frappe.db.get_value("Company", {}, "name"),
			transaction_date=nowdate(),
			delivery_date=nowdate(),
			selling_price_list=get_dummy_price_list(),
			ignore_pricing_rule=1,
			items=items,
		)
		so.flags.ignore_mandatory = True
		so.save()

		self.assertEqual([item.rate for item in so.items], [0, 0, 0, 25])
		self.assertEqual(so.grand_total, 25)

	def test_set_item_wise_tax_details_builds_item_wise_details(self):
		# dont_recompute rows must seed the item-wise breakup, else IC rejects the order.
		if not frappe.get_meta("Sales Order").get_field("item_wise_tax_details"):
			self.skipTest("ERPNext without item_wise_tax_details table")

		so = frappe.new_doc("Sales Order")
		so.append("items", {"item_code": "SHOPIFY-A", "qty": 1, "rate": 100})
		so.append("items", {"item_code": "SHOPIFY-B", "qty": 2, "rate": 50})
		so.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "CGST",
				"tax_amount": 18,
				"dont_recompute_tax": 1,
				ITEM_WISE_TAX_KEY: {"SHOPIFY-A": [9, 9], "SHOPIFY-B": [9, 9]},
			},
		)

		set_item_wise_tax_details(so)

		rows = so.get("_item_wise_tax_details")
		self.assertEqual(len(rows), 2)
		by_item = {row.item.item_code: row for row in rows}
		self.assertEqual(by_item["SHOPIFY-A"].rate, 9)
		self.assertEqual(by_item["SHOPIFY-A"].amount, 9)
		self.assertEqual(by_item["SHOPIFY-A"].taxable_amount, 100)
		self.assertEqual(by_item["SHOPIFY-B"].taxable_amount, 100)

	def test_set_item_wise_tax_details_skips_rows_without_item_wise_tax(self):
		# Rows without per-item data (e.g. shipping without an item) produce no rows.
		if not frappe.get_meta("Sales Order").get_field("item_wise_tax_details"):
			self.skipTest("ERPNext without item_wise_tax_details table")

		so = frappe.new_doc("Sales Order")
		so.append("items", {"item_code": "SHOPIFY-A", "qty": 1, "rate": 100})
		so.append(
			"taxes",
			{"charge_type": "Actual", "account_head": "Shipping", "tax_amount": 50, "dont_recompute_tax": 1},
		)

		set_item_wise_tax_details(so)

		self.assertFalse(so.get("_item_wise_tax_details"))

	def test_untaxed_items_in_mixed_order_get_nil_rated(self):
		# Mixed order: items with no GST must be flagged Nil-Rated, else IC blocks the order.
		if not frappe.get_meta("Item Tax Template").has_field("gst_treatment"):
			self.skipTest("India Compliance not installed")
		template = frappe.db.get_value("Item Tax Template", {"gst_treatment": "Nil-Rated"}, "name")
		if not template:
			self.skipTest("India Compliance Nil-Rated template not available")

		so = frappe.new_doc("Sales Order")
		so.company = frappe.db.get_value("Item Tax Template", template, "company")
		so.append("items", {"item_code": "SHOPIFY-TAX", "qty": 1, "rate": 100})
		so.append("items", {"item_code": "SHOPIFY-ZERO", "qty": 1, "rate": 100})
		so.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "CGST",
				"tax_amount": 9,
				"dont_recompute_tax": 1,
				# SHOPIFY-ZERO carries an explicit [0, 0] row: still untaxed.
				ITEM_WISE_TAX_KEY: {"SHOPIFY-TAX": [9, 9], "SHOPIFY-ZERO": [0, 0]},
			},
		)

		set_item_wise_tax_details(so)

		by_item = {item.item_code: item for item in so.items}
		self.assertFalse(by_item["SHOPIFY-TAX"].item_tax_template)
		self.assertEqual(by_item["SHOPIFY-ZERO"].item_tax_template, template)


class TestCopyItemWiseTaxDetails(unittest.TestCase):
	"""A doc mapped from another transaction keeps each tax row's own breakup."""

	@staticmethod
	def _source():
		"""One tax row per line item, all on the same account (Shopify without tax consolidation)."""
		return frappe._dict(
			taxes=[
				frappe._dict(name="T1", account_head="GST - TC"),
				frappe._dict(name="T2", account_head="GST - TC"),
			],
			item_wise_tax_details=[
				frappe._dict(tax_row="T1", item_row="SOI-A", rate=18.0, amount=18.0, taxable_amount=100.0),
				frappe._dict(tax_row="T2", item_row="SOI-B", rate=18.0, amount=36.0, taxable_amount=200.0),
			],
		)

	@staticmethod
	def _target(items):
		tax_rows = [
			frappe._dict(name="DT1", account_head="GST - TC"),
			frappe._dict(name="DT2", account_head="GST - TC"),
		]
		target = MagicMock()
		target.get.side_effect = {"items": items, "taxes": tax_rows}.get
		return target, tax_rows

	def test_copies_each_rows_breakup_to_its_own_tax_row(self):
		target, (tax_a, tax_b) = self._target(
			[frappe._dict(so_detail="SOI-A"), frappe._dict(so_detail="SOI-B")]
		)

		with patch("frappe.get_doc", return_value=self._source()):
			copy_item_wise_tax_details(target, "SO-1")

		rows = target._item_wise_tax_details
		self.assertEqual([row.tax for row in rows], [tax_a, tax_b])
		self.assertAlmostEqual(rows[0].amount, 18.0)
		self.assertAlmostEqual(rows[1].amount, 36.0)

	def test_row_of_an_absent_item_keeps_its_queue_slot(self):
		"""Shipping only item B must not move B's breakup onto item A's tax row."""
		target, (tax_a, tax_b) = self._target([frappe._dict(so_detail="SOI-B")])

		with patch("frappe.get_doc", return_value=self._source()):
			copy_item_wise_tax_details(target, "SO-1")

		rows = target._item_wise_tax_details
		self.assertEqual(len(rows), 1)
		self.assertIs(rows[0].tax, tax_b)
		self.assertAlmostEqual(rows[0].amount, 36.0)

	def test_partially_shipped_row_scales_tax_and_taxable_amount(self):
		"""A partly fulfilled row records only its own units' tax and taxable value.

		Regression test: the source row's full tax and taxable amount were copied
		even when fewer units were shipped, so the breakup overstated both and
		broke rate x taxable_amount = amount.
		"""
		source = frappe._dict(
			taxes=[frappe._dict(name="T1", account_head="GST - TC")],
			items=[frappe._dict(name="SOI-A", qty=2)],
			item_wise_tax_details=[
				frappe._dict(tax_row="T1", item_row="SOI-A", rate=18.0, amount=36.0, taxable_amount=200.0)
			],
		)
		target, (tax_a, _) = self._target([frappe._dict(so_detail="SOI-A", qty=1)])

		with patch("frappe.get_doc", return_value=source):
			copy_item_wise_tax_details(target, "SO-1")

		row = target._item_wise_tax_details[0]
		self.assertIs(row.tax, tax_a)
		self.assertAlmostEqual(row.taxable_amount, 100.0)
		self.assertAlmostEqual(row.amount, 18.0)

	def test_returned_row_negates_tax_and_taxable_amount(self):
		"""A return maps negative quantities: both breakup values carry the sign.

		Regression test: the taxable value turned negative on credit notes while
		the tax amount stayed positive, misstating the return's tax breakup.
		"""
		source = frappe._dict(
			taxes=[frappe._dict(name="T1", account_head="GST - TC")],
			items=[frappe._dict(name="SOI-A", qty=1)],
			item_wise_tax_details=[
				frappe._dict(tax_row="T1", item_row="SOI-A", rate=18.0, amount=18.0, taxable_amount=100.0)
			],
		)
		target, (tax_a, _) = self._target([frappe._dict(so_detail="SOI-A", qty=-1)])

		with patch("frappe.get_doc", return_value=source):
			copy_item_wise_tax_details(target, "SO-1")

		row = target._item_wise_tax_details[0]
		self.assertIs(row.tax, tax_a)
		self.assertAlmostEqual(row.taxable_amount, -100.0)
		self.assertAlmostEqual(row.amount, -18.0)
