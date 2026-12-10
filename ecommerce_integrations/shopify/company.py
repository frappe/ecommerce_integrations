"""Shopify B2B orders.

A B2B order is placed by a buyer on behalf of a Shopify Company location. In ERPNext the
Company becomes the Customer, each location becomes its billing and shipping Address, and
the buyer becomes a Contact of that Customer.
"""

import json
from typing import Any

import frappe
import shopify
from frappe import _
from frappe.utils import cstr

from ecommerce_integrations.controllers.customer import EcommerceCustomer
from ecommerce_integrations.shopify.connection import shopify_session
from ecommerce_integrations.shopify.constants import (
	COMPANY_ID_FIELD,
	COMPANY_LOCATION_ID_FIELD,
	CONTACT_CUSTOMER_ID_FIELD,
	MODULE_NAME,
	TAX_REGISTRATION_ID_FIELD,
)
from ecommerce_integrations.shopify.customer import map_address_fields, map_contact_fields

# The order payload only has the company and location ids, the rest comes from GraphQL.
COMPANY_LOCATION_QUERY = """
query getCompanyLocation($id: ID!) {
	companyLocation(id: $id) {
		name
		taxSettings { taxRegistrationId }
		company { id name }
		billingAddress { address1 address2 city province zip country phone }
		shippingAddress { address1 address2 city province zip country phone }
	}
}
"""


class CompanyCustomerConflictError(frappe.ValidationError):
	"""Another order created the company's Customer at the same time; a new job will reuse it."""


def is_b2b_order(order: dict[str, Any]) -> bool:
	return bool((order.get("company") or {}).get("id"))


def get_company_ids(order: dict[str, Any]) -> tuple[str, str]:
	"""Shopify company id and company location id of a B2B order."""
	company_id = order["company"]["id"]
	location_id = order["company"].get("location_id")
	if not location_id:
		frappe.throw(
			_("Shopify order {0} has company {1} but no company location.").format(
				order.get("name"), company_id
			),
			title=_("Shopify B2B Location Missing"),
		)

	return str(company_id), str(location_id)


def sync_b2b_customer(order: dict[str, Any], setting) -> None:
	"""Create the Customer, Addresses and Contact needed for a B2B order."""
	company_id, location_id = get_company_ids(order)
	company = ShopifyCompany(company_id, setting)

	if not company.is_synced() or not get_location_address(location_id, "Billing"):
		location = fetch_company_location(location_id, company_id, setting)

		if not company.is_synced():
			company.create_customer(location)

		company.create_location_addresses(location_id, location)

	company.sync_order_shipping_address(order, location_id)
	company.sync_buyer_contact(order.get("customer") or {})


def get_b2b_party_details(order: dict[str, Any]) -> dict[str, str | None]:
	"""Sales Order customer, address and contact fields for a B2B order."""
	company_id, location_id = get_company_ids(order)

	customer = frappe.db.get_value("Customer", {COMPANY_ID_FIELD: company_id}, "name")
	if not customer:
		frappe.throw(
			_("No Customer found for Shopify company {0}.").format(company_id),
			title=_("Shopify B2B Customer Missing"),
		)

	contact = None
	buyer_id = (order.get("customer") or {}).get("id")
	if buyer_id:
		contact = frappe.db.get_value("Contact", {CONTACT_CUSTOMER_ID_FIELD: str(buyer_id)}, "name")

	return {
		"customer": customer,
		"customer_address": get_location_address(location_id, "Billing"),
		"shipping_address_name": get_order_shipping_address(order, customer, location_id),
		"contact_person": contact,
	}


def fetch_company_location(location_id: str, company_id: str, setting) -> dict[str, Any]:
	"""Fetch a company location, with its company, from the Shopify GraphQL API."""
	with shopify_session(setting):
		response = shopify.GraphQL().execute(
			COMPANY_LOCATION_QUERY, {"id": f"gid://shopify/CompanyLocation/{location_id}"}
		)

	response = json.loads(response)
	location = (response.get("data") or {}).get("companyLocation")

	# GraphQL reports errors such as a missing access scope in the body, not as an HTTP error
	if response.get("errors") or not location:
		frappe.throw(
			_("Could not fetch Shopify company location {0}: {1}").format(
				location_id, response.get("errors") or _("not found")
			),
			title=_("Shopify B2B Company Lookup Failed"),
		)

	if location["company"]["id"] != f"gid://shopify/Company/{company_id}":
		frappe.throw(
			_("Shopify company location {0} belongs to {1}, not to company {2}.").format(
				location_id, location["company"]["id"], company_id
			),
			title=_("Shopify B2B Company Mismatch"),
		)

	return location


def get_location_address(location_id: str, address_type: str) -> str | None:
	return frappe.db.get_value(
		"Address", {COMPANY_LOCATION_ID_FIELD: location_id, "address_type": address_type}, "name"
	)


def get_order_shipping_address(order: dict[str, Any], customer: str, location_id: str) -> str | None:
	"""The Customer's Shipping Address matching where the order ships to.

	Buyers can ship to a one-time destination instead of their location, so the order's own
	shipping address wins. The location's address is checked first, then the Customer's others.
	"""
	location_address = get_location_address(location_id, "Shipping")
	order_address = order.get("shipping_address")
	if not order_address:
		return location_address

	addresses = frappe.get_all(
		"Address",
		filters=[
			["Dynamic Link", "link_doctype", "=", "Customer"],
			["Dynamic Link", "link_name", "=", customer],
			["address_type", "=", "Shipping"],
		],
		fields=["name", "address_line1", "city", "pincode", "country"],
	)
	addresses.sort(key=lambda address: address.name != location_address)

	order_key = _address_key(
		order_address.get("address1"),
		order_address.get("city"),
		order_address.get("zip"),
		order_address.get("country"),
	)
	for address in addresses:
		if _address_key(address.address_line1, address.city, address.pincode, address.country) == order_key:
			return address.name

	return None


def _address_key(*parts) -> tuple[str, ...]:
	"""Address parts compared without case or spaces, as Shopify and users format them differently."""
	return tuple("".join(cstr(part).lower().split()) for part in parts)


class ShopifyCompany(EcommerceCustomer):
	def __init__(self, company_id: str, setting):
		self.setting = setting
		super().__init__(company_id, COMPANY_ID_FIELD, MODULE_NAME)

	def create_customer(self, location: dict[str, Any]) -> None:
		try:
			self.sync_customer(
				location["company"]["name"],
				self.setting.customer_group,
				customer_type="Company",
				tax_id=_get_tax_registration_id(location),
			)
		except frappe.UniqueValidationError as e:
			raise CompanyCustomerConflictError(
				_("Customer for Shopify company {0} was created by another order at the same time.").format(
					self.customer_id
				)
			) from e

	def create_location_addresses(self, location_id: str, location: dict[str, Any]) -> None:
		# Shopify leaves the billing address empty when it is the same as the shipping address
		billing_address = location.get("billingAddress") or location.get("shippingAddress")
		shipping_address = location.get("shippingAddress") or location.get("billingAddress")
		address_title = f"{location['company']['name']} - {location['name']}"

		for address_type, address in (("Billing", billing_address), ("Shipping", shipping_address)):
			if not address or get_location_address(location_id, address_type):
				continue

			address_fields = map_address_fields(address, address_title, address_type, email=None)
			address_fields[COMPANY_LOCATION_ID_FIELD] = location_id
			if address_type == "Billing":
				address_fields[TAX_REGISTRATION_ID_FIELD] = _get_tax_registration_id(location)

			self.create_customer_address(address_fields)

	def sync_order_shipping_address(self, order: dict[str, Any], location_id: str) -> None:
		"""Create a Shipping Address for a one-time destination the buyer entered on the order."""
		order_address = order.get("shipping_address")
		if not order_address:
			return

		customer = frappe.db.get_value("Customer", {COMPANY_ID_FIELD: self.customer_id}, "name")
		if get_order_shipping_address(order, customer, location_id):
			return

		address_title = f"{customer} - {order_address.get('address1')}"
		self.create_customer_address(map_address_fields(order_address, address_title, "Shipping", email=None))

	def sync_buyer_contact(self, buyer: dict[str, Any]) -> None:
		"""Create the buyer's Contact on their first order, or link it to this company."""
		if not buyer.get("id"):
			return

		buyer_id = str(buyer["id"])
		customer = frappe.db.get_value("Customer", {COMPANY_ID_FIELD: self.customer_id}, "name")
		contact_name = frappe.db.get_value("Contact", {CONTACT_CUSTOMER_ID_FIELD: buyer_id}, "name")

		if not contact_name:
			contact_fields = map_contact_fields(buyer)
			contact_fields["first_name"] = contact_fields["first_name"] or buyer.get("email") or buyer_id
			contact_fields[CONTACT_CUSTOMER_ID_FIELD] = buyer_id
			self.create_customer_contact(contact_fields)
			return

		# the same buyer can order for more than one company
		contact = frappe.get_doc("Contact", contact_name)
		if not contact.has_link("Customer", customer):
			contact.append("links", {"link_doctype": "Customer", "link_name": customer})
			contact.save()


def _get_tax_registration_id(location: dict[str, Any]) -> str | None:
	return (location.get("taxSettings") or {}).get("taxRegistrationId")
