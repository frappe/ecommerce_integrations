import json
from unittest.mock import patch

import frappe
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

from ecommerce_integrations.shopify.company import (
	CompanyCustomerConflictError,
	ShopifyCompany,
	get_b2b_party_details,
	is_b2b_order,
	sync_b2b_customer,
)
from ecommerce_integrations.shopify.constants import (
	ACCOUNT_DOCTYPE,
	COMPANY_ID_FIELD,
	COMPANY_LOCATION_ID_FIELD,
	CONTACT_CUSTOMER_ID_FIELD,
	CUSTOMER_ID_FIELD,
	FULLFILLMENT_ID_FIELD,
	ORDER_ID_FIELD,
	TAX_REGISTRATION_ID_FIELD,
)
from ecommerce_integrations.shopify.order import create_order, create_sales_order, sync_sales_order

from .utils import TestCase

GRAPHQL = "ecommerce_integrations.shopify.company.shopify.GraphQL"
TEST_ITEM = "_Test Item"


def _b2b_order(company_id, location_id, buyer_id=3000, first_name="Karine"):
	return {
		"id": company_id * 10,
		"name": "#1646",
		"company": {"id": company_id, "location_id": location_id},
		"customer": {
			"id": buyer_id,
			"first_name": first_name,
			"last_name": "Ruby",
			"email": f"{first_name.lower()}@example.com",
		},
	}


def _location_response(
	company_id, company_name="_Test Shopify B2B Co", location_name="Ottawa Office", tax_id="CA123456789"
):
	return {
		"data": {
			"companyLocation": {
				"name": location_name,
				"taxSettings": {"taxRegistrationId": tax_id},
				"company": {"id": f"gid://shopify/Company/{company_id}", "name": company_name},
				"billingAddress": None,
				"shippingAddress": {
					"address1": "151 O'Connor St",
					"address2": None,
					"city": "Ottawa",
					"province": "Ontario",
					"zip": "K2P2L8",
					"country": "Canada",
					"phone": None,
				},
			}
		}
	}


def _shipping_address(address1="151 O'Connor St", zip_code="K2P 2L8"):
	return {
		"address1": address1,
		"address2": None,
		"city": "Ottawa",
		"province": "Ontario",
		"zip": zip_code,
		"country": "Canada",
		"phone": None,
	}


class TestShopifyCompany(TestCase):
	# Data is rolled back only after the whole class, so every test uses its own company ids.

	def setUp(self):
		super().setUp()
		self.setting = frappe.get_doc(ACCOUNT_DOCTYPE, self.shopify_account)

	def _sync(self, order, response):
		with patch(GRAPHQL) as graphql:
			graphql.return_value.execute.return_value = json.dumps(response)
			sync_b2b_customer(order, self.setting)
		return graphql

	def test_b2b_order_is_mapped_to_company_not_buyer(self):
		order = _b2b_order(company_id=1001, location_id=2001)
		self._sync(order, _location_response(1001, "_Test B2B Mapping Co"))

		details = get_b2b_party_details(order)
		customer = frappe.get_doc("Customer", details["customer"])
		self.assertEqual(customer.customer_name, "_Test B2B Mapping Co")
		self.assertEqual(customer.customer_type, "Company")
		self.assertEqual(customer.tax_id, "CA123456789")
		self.assertFalse(frappe.db.exists("Customer", {CUSTOMER_ID_FIELD: "3000"}))

		# billing falls back to the shipping address when Shopify leaves it empty
		for field, address_type in (("customer_address", "Billing"), ("shipping_address_name", "Shipping")):
			address = frappe.get_doc("Address", details[field])
			self.assertEqual(address.address_type, address_type)
			self.assertEqual(address.get(COMPANY_LOCATION_ID_FIELD), "2001")
			self.assertTrue(address.has_link("Customer", customer.name))

		contact = frappe.get_doc("Contact", details["contact_person"])
		self.assertEqual(contact.first_name, "Karine")
		self.assertTrue(contact.has_link("Customer", customer.name))

	def test_second_buyer_of_known_company_reuses_customer(self):
		response = _location_response(1002, "_Test B2B Second Buyer Co")
		first = self._sync(_b2b_order(1002, 2002, buyer_id=3001, first_name="Karine"), response)
		second = self._sync(_b2b_order(1002, 2002, buyer_id=3002, first_name="Ayumu"), response)

		first.return_value.execute.assert_called_once()
		second.assert_not_called()
		self.assertEqual(frappe.db.count("Customer", {COMPANY_ID_FIELD: "1002"}), 1)

		customer = frappe.db.get_value("Customer", {COMPANY_ID_FIELD: "1002"})
		for buyer_id in ("3001", "3002"):
			contact = frappe.get_doc("Contact", {CONTACT_CUSTOMER_ID_FIELD: buyer_id})
			self.assertTrue(contact.has_link("Customer", customer))

	def test_failed_company_lookup_stops_the_sync(self):
		response = {"errors": [{"message": "Access denied for companyLocation field."}]}
		with self.assertRaises(frappe.ValidationError):
			self._sync(_b2b_order(1003, 2003), response)

		self.assertFalse(frappe.db.exists("Customer", {COMPANY_ID_FIELD: "1003"}))

	def test_location_of_another_company_is_rejected(self):
		with self.assertRaises(frappe.ValidationError):
			self._sync(_b2b_order(1004, 2004), _location_response(company_id=9999))

		self.assertFalse(frappe.db.exists("Customer", {COMPANY_ID_FIELD: "1004"}))

	def test_d2c_order_is_not_b2b(self):
		self.assertFalse(is_b2b_order({"company": None, "customer": {"id": 1}}))
		self.assertFalse(is_b2b_order({"customer": {"id": 1}}))
		self.assertTrue(is_b2b_order(_b2b_order(1005, 2005)))

	@patch("ecommerce_integrations.shopify.order.get_item_code", return_value=TEST_ITEM)
	def test_sales_order_of_b2b_order_is_booked_to_company(self, _):
		order = _b2b_order(1006, 2006)
		order.update(
			{
				"created_at": frappe.utils.nowdate(),
				"taxes_included": False,
				"tax_lines": [],
				"shipping_lines": [],
				"line_items": [
					{
						"name": "Tea",
						"quantity": 1,
						"price": "100",
						"product_exists": True,
						"tax_lines": [],
						"discount_allocations": [],
					}
				],
			}
		)
		self._sync(order, _location_response(1006, "_Test B2B Sales Order Co"))
		details = get_b2b_party_details(order)

		so = create_sales_order(order, self.setting)

		self.assertEqual(so.customer, details["customer"])
		self.assertEqual(so.customer_address, details["customer_address"])
		self.assertEqual(so.shipping_address_name, details["shipping_address_name"])
		self.assertEqual(so.contact_person, details["contact_person"])

	def test_order_without_location_is_reported_with_its_name(self):
		order = _b2b_order(1007, None)

		with self.assertRaisesRegex(frappe.ValidationError, "#1646"):
			self._sync(order, _location_response(1007))

	def test_buyer_without_default_address_gets_a_contact(self):
		order = _b2b_order(1008, 2008, buyer_id=3008)
		order["customer"].update({"phone": None, "default_address": None})

		self._sync(order, _location_response(1008, "_Test B2B No Address Co"))

		self.assertTrue(frappe.db.exists("Contact", {CONTACT_CUSTOMER_ID_FIELD: "3008"}))

	def test_order_to_its_location_uses_the_location_address(self):
		order = _b2b_order(1009, 2009)
		order["shipping_address"] = _shipping_address(zip_code="K2P 2L8")

		self._sync(order, _location_response(1009, "_Test B2B Location Shipping Co"))

		shipping_address = get_b2b_party_details(order)["shipping_address_name"]
		self.assertEqual(frappe.db.get_value("Address", shipping_address, COMPANY_LOCATION_ID_FIELD), "2009")

	def test_one_time_destination_gets_its_own_shipping_address(self):
		response = _location_response(1010, "_Test B2B One Time Destination Co")
		order = _b2b_order(1010, 2010)
		order["shipping_address"] = _shipping_address(address1="Client Site, 1 Test Road")

		self._sync(order, response)
		self._sync(order, response)

		details = get_b2b_party_details(order)
		shipping_address = frappe.get_doc("Address", details["shipping_address_name"])
		self.assertEqual(shipping_address.address_line1, "Client Site, 1 Test Road")
		self.assertTrue(shipping_address.has_link("Customer", details["customer"]))
		customer_addresses = frappe.get_all(
			"Address",
			filters=[
				["Dynamic Link", "link_name", "=", details["customer"]],
				["address_line1", "=", "Client Site, 1 Test Road"],
			],
		)
		self.assertEqual(len(customer_addresses), 1)
		self.assertEqual(
			frappe.db.get_value("Address", details["customer_address"], COMPANY_LOCATION_ID_FIELD), "2010"
		)

	def test_each_location_keeps_its_tax_registration(self):
		self._sync(
			_b2b_order(1011, 2011), _location_response(1011, "_Test B2B Tax Co", "Ottawa", "TAX-OTTAWA")
		)
		self._sync(
			_b2b_order(1011, 2012), _location_response(1011, "_Test B2B Tax Co", "Toronto", "TAX-TORONTO")
		)

		for location_id, tax_id in (("2011", "TAX-OTTAWA"), ("2012", "TAX-TORONTO")):
			billing_address = frappe.db.get_value(
				"Address", {COMPANY_LOCATION_ID_FIELD: location_id, "address_type": "Billing"}, "name"
			)
			self.assertEqual(
				frappe.db.get_value("Address", billing_address, TAX_REGISTRATION_ID_FIELD), tax_id
			)

	def test_customer_created_by_another_order_is_reported_as_a_conflict(self):
		response = _location_response(1012, "_Test B2B Concurrent Co")
		self._sync(_b2b_order(1012, 2013), response)

		# the second order checked before the first one committed, so it inserts again
		with self.assertRaises(CompanyCustomerConflictError):
			ShopifyCompany("1012", self.setting).create_customer(response["data"]["companyLocation"])

		self.assertEqual(frappe.db.count("Customer", {COMPANY_ID_FIELD: "1012"}), 1)

	def test_conflicting_order_is_queued_again(self):
		order = _b2b_order(1013, 2014)

		with (
			patch("ecommerce_integrations.shopify.order.resolve_account", return_value=self.setting),
			patch(
				"ecommerce_integrations.shopify.order.sync_b2b_customer",
				side_effect=CompanyCustomerConflictError,
			),
			patch("ecommerce_integrations.shopify.order.create_shopify_log") as log,
			patch("ecommerce_integrations.shopify.order.frappe.enqueue") as enqueue,
		):
			sync_sales_order(order, request_id="log-1", shopify_account=self.shopify_account)

		self.assertEqual(log.call_args.kwargs["status"], "Queued")
		enqueue.assert_called_once()
		self.assertEqual(enqueue.call_args.kwargs["payload"], order)
		self.assertEqual(enqueue.call_args.kwargs["request_id"], "log-1")

	@patch("ecommerce_integrations.shopify.product.get_item_code", return_value=TEST_ITEM)
	@patch("ecommerce_integrations.shopify.order.get_item_code", return_value=TEST_ITEM)
	def test_paid_and_fulfilled_b2b_order_is_billed_and_delivered_to_company(self, *_):
		order = json.loads(self.load_fixture("b2b_order"))
		order["created_at"] = frappe.utils.nowdate()
		order["shipping_address"]["address1"] = "Client Site, 1 Test Road"
		order["fulfillments"] = [
			{
				"id": 8100,
				"order_id": order["id"],
				"created_at": order["created_at"],
				"location_id": None,
				"line_items": order["line_items"],
			}
		]
		make_stock_entry(item_code=TEST_ITEM, target=self.setting.warehouse, qty=5, basic_rate=100)

		self._sync(order, _location_response(1100, "_Test B2B End To End Co"))
		create_order(order, self.setting)

		customer = frappe.db.get_value("Customer", {COMPANY_ID_FIELD: "1100"})
		contact = frappe.db.get_value("Contact", {CONTACT_CUSTOMER_ID_FIELD: "3100"})
		billing_address = frappe.db.get_value(
			"Address", {COMPANY_LOCATION_ID_FIELD: "2100", "address_type": "Billing"}
		)

		invoice = frappe.get_doc("Sales Invoice", {ORDER_ID_FIELD: str(order["id"])})
		self.assertEqual(invoice.docstatus, 1)
		self.assertEqual(invoice.customer, customer)
		self.assertEqual(invoice.customer_address, billing_address)
		self.assertEqual(invoice.contact_person, contact)

		payment = frappe.get_all(
			"Payment Entry Reference", {"reference_name": invoice.name, "docstatus": 1}, pluck="parent"
		)
		self.assertEqual(frappe.db.get_value("Payment Entry", payment[0], "party"), customer)

		delivery_note = frappe.get_doc("Delivery Note", {FULLFILLMENT_ID_FIELD: "8100"})
		self.assertEqual(delivery_note.docstatus, 1)
		self.assertEqual(delivery_note.customer, customer)
		self.assertEqual(
			frappe.db.get_value("Address", delivery_note.shipping_address_name, "address_line1"),
			"Client Site, 1 Test Road",
		)
