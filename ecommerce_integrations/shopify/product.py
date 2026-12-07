from typing import Optional

import frappe
from erpnext.stock.utils import get_default_stock_uom
from frappe import _, msgprint
from frappe.utils import cint, cstr, now
from frappe.utils.nestedset import get_root_of
from shopify.resources import Product, Variant

from ecommerce_integrations.ecommerce_integrations.doctype.ecommerce_item import ecommerce_item
from ecommerce_integrations.shopify.connection import shopify_session
from ecommerce_integrations.shopify.constants import (
	ACCOUNT_DOCTYPE,
	ITEM_SELLING_RATE_FIELD,
	MODULE_NAME,
	SHOPIFY_VARIANTS_ATTR_LIST,
	SUPPLIER_ID_FIELD,
	WEIGHT_TO_ERPNEXT_UOM_MAP,
)
from ecommerce_integrations.shopify.utils import (
	create_shopify_log,
	get_account_name,
	get_default_account,
	get_enabled_accounts,
	get_shopify_account,
)


class ShopifyProduct:
	def __init__(
		self,
		product_id: str,
		variant_id: str | None = None,
		sku: str | None = None,
		has_variants: int | None = 0,
		shopify_account=None,
	):
		self.product_id = str(product_id)
		self.variant_id = str(variant_id) if variant_id else None
		self.sku = str(sku) if sku else None
		self.has_variants = has_variants
		self.setting = get_shopify_account(shopify_account) if shopify_account else get_default_account()

		if not self.setting.is_enabled():
			frappe.throw(_("Can not create Shopify product when integration is disabled."))

	@property
	def account_filters(self) -> dict:
		return {"shopify_account": self.setting.name}

	def is_synced(self) -> bool:
		return ecommerce_item.is_synced(
			MODULE_NAME,
			integration_item_code=self.product_id,
			variant_id=self.variant_id,
			sku=self.sku,
			filters=self.account_filters,
		)

	def get_erpnext_item(self):
		return ecommerce_item.get_erpnext_item(
			MODULE_NAME,
			integration_item_code=self.product_id,
			variant_id=self.variant_id,
			sku=self.sku,
			has_variants=self.has_variants,
			filters=self.account_filters,
		)

	def sync_product(self):
		if not self.is_synced():
			with shopify_session(self.setting):
				shopify_product = Product.find(self.product_id)
				product_dict = shopify_product.to_dict()
				self._make_item(product_dict)

	def _make_item(self, product_dict):
		_add_weight_details(product_dict)

		warehouse = self.setting.warehouse

		if _has_variants(product_dict):
			self.has_variants = 1
			self._link_existing_template(product_dict)
			attributes = self._create_attribute(product_dict)
			self._create_item(product_dict, warehouse, 1, attributes)
			self._create_item_variants(product_dict, warehouse, attributes)

		else:
			product_dict["variant_id"] = product_dict["variants"][0]["id"]
			self._create_item(product_dict, warehouse)

	def _link_existing_template(self, product_dict) -> None:
		"""Link a product with variants to the ERPNext template another store already sells.

		Variants whose SKU is already known are linked to their existing items, provided they
		all belong to one template whose attributes match the product's options, and the
		product has no other template in this store; the regular sync then finds them linked and creates only
		the remaining variants under that template. Existing links are kept, so a re-sync
		after Shopify added a variant only adds what is missing.
		"""
		known = []
		for variant in product_dict.get("variants") or []:
			sku = cstr(variant.get("sku"))
			item_code = sku and frappe.db.get_value(
				"Ecommerce Item", {"integration": MODULE_NAME, "sku": sku}, "erpnext_item_code"
			)
			if item_code:
				known.append((variant, sku, item_code))

		if not known:
			return

		templates = {frappe.db.get_value("Item", item_code, "variant_of") for _, _, item_code in known}
		if len(templates) != 1 or not next(iter(templates)):
			return
		template = templates.pop()

		# new variants are created with this product's option names as attributes, which
		# must be the template's attributes; otherwise the product keeps its own template
		# (in any order: variant attributes are matched by name)
		option_names = {cstr(option.get("name")).lower() for option in product_dict.get("options") or []}
		template_attributes = frappe.get_all(
			"Item Variant Attribute",
			filters={"parenttype": "Item", "parent": template},
			pluck="attribute",
		)
		if option_names != {cstr(attribute).lower() for attribute in template_attributes}:
			return

		product_id = cstr(product_dict["id"])
		# a product keeps the template it already has in this store; linking another
		# one would leave it with two templates and new variants under either
		current_template = frappe.db.get_value(
			"Ecommerce Item",
			{
				"integration": MODULE_NAME,
				"integration_item_code": product_id,
				"has_variants": 1,
				**self.account_filters,
			},
			"erpnext_item_code",
		)
		if current_template and current_template != template:
			return

		links = [{"erpnext_item_code": template, "has_variants": 1}]
		links += [
			{
				"erpnext_item_code": item_code,
				"variant_id": cstr(variant["id"]),
				"sku": sku,
				"variant_of": template,
			}
			for variant, sku, item_code in known
		]
		for link in links:
			link_filters = {
				"integration": MODULE_NAME,
				"integration_item_code": product_id,
				"erpnext_item_code": link["erpnext_item_code"],
				**self.account_filters,
			}
			if frappe.db.exists("Ecommerce Item", link_filters):
				continue

			frappe.get_doc(
				{"doctype": "Ecommerce Item", "item_synced_on": now(), **link_filters, **link}
			).insert()

	def _create_attribute(self, product_dict):
		attribute = []
		for attr in product_dict.get("options"):
			if not frappe.db.get_value("Item Attribute", attr.get("name"), "name"):
				frappe.get_doc(
					{
						"doctype": "Item Attribute",
						"attribute_name": attr.get("name"),
						"item_attribute_values": [
							{"attribute_value": attr_value, "abbr": attr_value}
							for attr_value in attr.get("values")
						],
					}
				).insert()
				attribute.append({"attribute": attr.get("name")})

			else:
				# check for attribute values
				item_attr = frappe.get_doc("Item Attribute", attr.get("name"))
				if not item_attr.numeric_values:
					self._set_new_attribute_values(item_attr, attr.get("values"))
					item_attr.save()
					attribute.append({"attribute": attr.get("name")})

				else:
					attribute.append(
						{
							"attribute": attr.get("name"),
							"from_range": item_attr.get("from_range"),
							"to_range": item_attr.get("to_range"),
							"increment": item_attr.get("increment"),
							"numeric_values": item_attr.get("numeric_values"),
						}
					)

		return attribute

	def _set_new_attribute_values(self, item_attr, values):
		for attr_value in values:
			if not any(
				(d.abbr.lower() == attr_value.lower() or d.attribute_value.lower() == attr_value.lower())
				for d in item_attr.item_attribute_values
			):
				item_attr.append("item_attribute_values", {"attribute_value": attr_value, "abbr": attr_value})

	def _create_item(self, product_dict, warehouse, has_variant=0, attributes=None, variant_of=None):
		item_dict = {
			"variant_of": variant_of,
			"is_stock_item": 1,
			"item_code": cstr(product_dict.get("item_code")) or cstr(product_dict.get("id")),
			"item_name": product_dict.get("title", "").strip(),
			"description": product_dict.get("body_html") or product_dict.get("title"),
			"item_group": self._get_item_group(product_dict.get("product_type")),
			"has_variants": has_variant,
			"attributes": attributes or [],
			"stock_uom": product_dict.get("uom") or get_default_stock_uom(),
			"sku": product_dict.get("sku") or _get_sku(product_dict),
			"default_warehouse": warehouse,
			"image": _get_item_image(product_dict),
			"weight_uom": WEIGHT_TO_ERPNEXT_UOM_MAP[product_dict.get("weight_unit")],
			"weight_per_unit": product_dict.get("weight"),
			"default_supplier": self._get_supplier(product_dict),
		}

		integration_item_code = product_dict["id"]  # shopify product_id
		variant_id = product_dict.get("variant_id", "")  # shopify variant_id if has variants
		sku = item_dict["sku"]

		if not _match_sku_and_link_item(
			item_dict,
			integration_item_code,
			variant_id,
			self.setting.name,
			variant_of=variant_of,
			has_variant=has_variant,
		):
			ecommerce_item.create_ecommerce_item(
				MODULE_NAME,
				integration_item_code,
				item_dict,
				variant_id=variant_id,
				sku=sku,
				variant_of=variant_of,
				has_variants=has_variant,
				ecommerce_item_fields=self.account_filters,
			)

	def _create_item_variants(self, product_dict, warehouse, attributes):
		template_item = ecommerce_item.get_erpnext_item(
			MODULE_NAME,
			integration_item_code=product_dict.get("id"),
			has_variants=1,
			filters=self.account_filters,
		)

		if template_item:
			for variant in product_dict.get("variants"):
				shopify_item_variant = {
					"id": product_dict.get("id"),
					"variant_id": variant.get("id"),
					"item_code": variant.get("id"),
					"title": product_dict.get("title", "").strip() + "-" + variant.get("title"),
					"product_type": product_dict.get("product_type"),
					"sku": variant.get("sku"),
					"uom": template_item.stock_uom or get_default_stock_uom(),
					"item_price": variant.get("price"),
					"weight_unit": variant.get("weight_unit"),
					"weight": variant.get("weight"),
				}

				for i, variant_attr in enumerate(SHOPIFY_VARIANTS_ATTR_LIST):
					if variant.get(variant_attr):
						attributes[i].update(
							{
								"attribute_value": self._get_attribute_value(
									variant.get(variant_attr), attributes[i]
								)
							}
						)
				self._create_item(shopify_item_variant, warehouse, 0, attributes, template_item.name)

	def _get_attribute_value(self, variant_attr_val, attribute):
		attribute_value = frappe.db.sql(
			"""select attribute_value from `tabItem Attribute Value`
			where parent = %s and (abbr = %s or attribute_value = %s)""",
			(attribute["attribute"], variant_attr_val, variant_attr_val),
			as_list=1,
		)
		return attribute_value[0][0] if len(attribute_value) > 0 else cint(variant_attr_val)

	def _get_item_group(self, product_type=None):
		parent_item_group = get_root_of("Item Group")

		if not product_type:
			return parent_item_group

		if frappe.db.get_value("Item Group", product_type, "name"):
			return product_type
		item_group = frappe.get_doc(
			{
				"doctype": "Item Group",
				"item_group_name": product_type,
				"parent_item_group": parent_item_group,
				"is_group": "No",
			}
		).insert()
		return item_group.name

	def _get_supplier(self, product_dict):
		if product_dict.get("vendor"):
			supplier = frappe.db.sql(
				f"""select name from tabSupplier
				where name = %s or {SUPPLIER_ID_FIELD} = %s """,
				(product_dict.get("vendor"), product_dict.get("vendor").lower()),
				as_list=1,
			)

			if supplier:
				return product_dict.get("vendor")
			supplier = frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": product_dict.get("vendor"),
					SUPPLIER_ID_FIELD: product_dict.get("vendor").lower(),
					"supplier_group": self._get_supplier_group(),
				}
			).insert()
			return supplier.name
		else:
			return ""

	def _get_supplier_group(self):
		supplier_group = frappe.db.get_value("Supplier Group", _("Shopify Supplier"))
		if not supplier_group:
			supplier_group = frappe.get_doc(
				{"doctype": "Supplier Group", "supplier_group_name": _("Shopify Supplier")}
			).insert()
			return supplier_group.name
		return supplier_group


def _add_weight_details(product_dict):
	variants = product_dict.get("variants")
	if variants:
		product_dict["weight"] = variants[0]["weight"]
		product_dict["weight_unit"] = variants[0]["weight_unit"]


def _has_variants(product_dict) -> bool:
	options = product_dict.get("options")
	return bool(options and "Default Title" not in options[0]["values"])


def _get_sku(product_dict):
	if product_dict.get("variants"):
		return product_dict.get("variants")[0].get("sku")
	return ""


def _get_item_image(product_dict):
	if product_dict.get("image"):
		return product_dict.get("image").get("src")
	return None


def _match_sku_and_link_item(
	item_dict, product_id, variant_id, shopify_account, variant_of=None, has_variant=False
) -> bool:
	"""Tries to match new item with existing item using Shopify SKU == item_code.

	An item another store already sells under the same SKU matches as well, so a product
	offered in two stores maps to one ERPNext item.

	Returns true if matched and linked.
	"""
	sku = item_dict["sku"]
	if not sku or variant_of or has_variant:
		return False

	item_name = frappe.db.get_value("Item", {"item_code": sku}) or frappe.db.get_value(
		"Ecommerce Item", {"integration": MODULE_NAME, "sku": sku}, "erpnext_item_code"
	)
	if item_name:
		try:
			ecommerce_item = frappe.get_doc(
				{
					"doctype": "Ecommerce Item",
					"integration": MODULE_NAME,
					"shopify_account": shopify_account,
					"erpnext_item_code": item_name,
					"integration_item_code": product_id,
					"has_variants": 0,
					"variant_id": cstr(variant_id),
					"sku": sku,
				}
			)

			ecommerce_item.insert()
			return True
		except Exception:
			return False


def create_items_if_not_exist(order, shopify_account):
	"""Using shopify order, sync all items that are not already synced."""
	for item in order.get("line_items", []):
		product_id = item["product_id"]
		variant_id = item.get("variant_id")
		sku = item.get("sku")
		product = ShopifyProduct(product_id, variant_id=variant_id, sku=sku, shopify_account=shopify_account)

		if not product.is_synced():
			product.sync_product()


def get_item_code(shopify_item, shopify_account=None):
	"""Get item code using shopify_item dict.

	Item should contain both product_id and variant_id.
	With shopify_account, only items linked to that store are considered."""

	account = get_account_name(shopify_account)
	item = ecommerce_item.get_erpnext_item(
		integration=MODULE_NAME,
		integration_item_code=shopify_item.get("product_id"),
		variant_id=shopify_item.get("variant_id"),
		sku=shopify_item.get("sku"),
		filters={"shopify_account": account} if account else None,
	)
	if item:
		return item.item_code


def upload_erpnext_item(doc, method=None):
	"""This hook is called when inserting new or updating existing `Item`.

	New items are pushed to every enabled Shopify Account that uploads ERPNext items, and
	changes to existing items are updated depending on what each account configures.
	"""
	item = doc
	# a new item recieved from ecommerce_integrations is being inserted
	if item.flags.from_integration:
		return

	if frappe.flags.in_import:
		return

	if item.has_variants:
		return

	for account in get_enabled_accounts():
		setting = frappe.get_doc(ACCOUNT_DOCTYPE, account)
		if not setting.upload_erpnext_items:
			continue

		# A store that cannot take the item must neither block saving the Item nor the
		# upload to the other stores; undo only this store's partial links.
		savepoint = "shopify_upload_erpnext_item"
		frappe.db.savepoint(savepoint)
		try:
			with shopify_session(setting):
				_upload_erpnext_item(item, setting)
		except Exception as e:
			frappe.db.rollback(save_point=savepoint)
			# not create_shopify_log: it commits, and a failure must not commit the Item's
			# transaction (the success path does commit, through write_upload_log)
			frappe.log_error(
				title=_("Shopify: uploading {0} to {1} failed").format(item.name, account),
				reference_doctype=ACCOUNT_DOCTYPE,
				reference_name=account,
			)
			msgprint(
				_("Could not upload {0} to Shopify Account {1}: {2}").format(item.name, account, str(e)),
				indicator="orange",
			)


def _upload_erpnext_item(item, setting):
	template_item = item

	if len(item.attributes) > 3:
		msgprint(_("Template items/Items with 4 or more attributes can not be uploaded to Shopify."))
		return

	if item.variant_of and not setting.upload_variants_as_items:
		msgprint(_("Enable variant sync in setting to upload item to Shopify."))
		return

	if item.variant_of:
		template_item = frappe.get_doc("Item", item.variant_of)

	product_id = frappe.db.get_value(
		"Ecommerce Item",
		{
			"erpnext_item_code": template_item.name,
			"integration": MODULE_NAME,
			"shopify_account": setting.name,
		},
		"integration_item_code",
	)
	is_new_product = not bool(product_id)

	if is_new_product:
		product = Product()
		product.published = False
		product.status = "active" if setting.sync_new_item_as_active else "draft"

		map_erpnext_item_to_shopify(shopify_product=product, erpnext_item=template_item)
		is_successful = product.save()

		if is_successful:
			update_default_variant_properties(
				product,
				sku=template_item.item_code,
				price=template_item.get(ITEM_SELLING_RATE_FIELD),
				is_stock_item=template_item.is_stock_item,
			)
			if item.variant_of:
				product.options = []
				product.variants = []
				variant_attributes = {
					"title": template_item.item_name,
					"sku": item.item_code,
					"price": item.get(ITEM_SELLING_RATE_FIELD),
				}
				max_index_range = min(3, len(template_item.attributes))
				for i in range(0, max_index_range):
					attr = template_item.attributes[i]
					product.options.append(
						{
							"name": attr.attribute,
							"values": frappe.db.get_all(
								"Item Attribute Value", {"parent": attr.attribute}, pluck="attribute_value"
							),
						}
					)
					try:
						variant_attributes[f"option{i+1}"] = item.attributes[i].attribute_value
					except IndexError:
						frappe.throw(
							_("Shopify Error: Missing value for attribute {}").format(attr.attribute)
						)
				product.variants.append(Variant(variant_attributes))

			product.save()  # push variant

			ecom_items = list(set([item, template_item]))
			for d in ecom_items:
				ecom_item = frappe.get_doc(
					{
						"doctype": "Ecommerce Item",
						"erpnext_item_code": d.name,
						"integration": MODULE_NAME,
						"shopify_account": setting.name,
						"integration_item_code": str(product.id),
						"variant_id": "" if d.has_variants else str(product.variants[0].id),
						"sku": "" if d.has_variants else str(product.variants[0].sku),
						"has_variants": d.has_variants,
						"variant_of": d.variant_of,
					}
				)
				ecom_item.insert()

		write_upload_log(status=is_successful, product=product, item=item, shopify_account=setting)
	elif setting.update_shopify_item_on_update:
		product = Product.find(product_id)
		if product:
			map_erpnext_item_to_shopify(shopify_product=product, erpnext_item=template_item)
			if not item.variant_of:
				update_default_variant_properties(
					product,
					is_stock_item=template_item.is_stock_item,
					price=item.get(ITEM_SELLING_RATE_FIELD),
				)
			else:
				variant_attributes = {"sku": item.item_code, "price": item.get(ITEM_SELLING_RATE_FIELD)}
				product.options = []
				max_index_range = min(3, len(template_item.attributes))
				for i in range(0, max_index_range):
					attr = template_item.attributes[i]
					product.options.append(
						{
							"name": attr.attribute,
							"values": frappe.db.get_all(
								"Item Attribute Value", {"parent": attr.attribute}, pluck="attribute_value"
							),
						}
					)
					try:
						variant_attributes[f"option{i+1}"] = item.attributes[i].attribute_value
					except IndexError:
						frappe.throw(
							_("Shopify Error: Missing value for attribute {}").format(attr.attribute)
						)
				product.variants.append(Variant(variant_attributes))

			is_successful = product.save()
			if is_successful and item.variant_of:
				map_erpnext_variant_to_shopify_variant(product, item, variant_attributes, setting.name)

			write_upload_log(
				status=is_successful, product=product, item=item, action="Updated", shopify_account=setting
			)


def map_erpnext_variant_to_shopify_variant(
	shopify_product: Product, erpnext_item, variant_attributes, shopify_account
):
	variant_product_id = frappe.db.get_value(
		"Ecommerce Item",
		{
			"erpnext_item_code": erpnext_item.name,
			"integration": MODULE_NAME,
			"shopify_account": shopify_account,
		},
		"integration_item_code",
	)
	if not variant_product_id:
		for variant in shopify_product.variants:
			if (
				variant.option1 == variant_attributes.get("option1")
				and variant.option2 == variant_attributes.get("option2")
				and variant.option3 == variant_attributes.get("option3")
			):
				variant_product_id = str(variant.id)
				if not frappe.flags.in_test:
					frappe.get_doc(
						{
							"doctype": "Ecommerce Item",
							"erpnext_item_code": erpnext_item.name,
							"integration": MODULE_NAME,
							"shopify_account": shopify_account,
							"integration_item_code": str(shopify_product.id),
							"variant_id": variant_product_id,
							"sku": str(variant.sku),
							"variant_of": erpnext_item.variant_of,
						}
					).insert()
				break
		if not variant_product_id:
			msgprint(_("Shopify: Couldn't sync item variant."))
	return variant_product_id


def map_erpnext_item_to_shopify(shopify_product: Product, erpnext_item):
	"""Map erpnext fields to shopify, called both when updating and creating new products."""

	shopify_product.title = erpnext_item.item_name
	shopify_product.body_html = erpnext_item.description
	shopify_product.product_type = erpnext_item.item_group

	if erpnext_item.weight_uom in WEIGHT_TO_ERPNEXT_UOM_MAP.values():
		# reverse lookup for key
		uom = get_shopify_weight_uom(erpnext_weight_uom=erpnext_item.weight_uom)
		shopify_product.weight = erpnext_item.weight_per_unit
		shopify_product.weight_unit = uom

	if erpnext_item.disabled:
		shopify_product.status = "draft"
		shopify_product.published = False
		msgprint(_("Status of linked Shopify product is changed to Draft."))


def get_shopify_weight_uom(erpnext_weight_uom: str) -> str:
	for shopify_uom, erpnext_uom in WEIGHT_TO_ERPNEXT_UOM_MAP.items():
		if erpnext_uom == erpnext_weight_uom:
			return shopify_uom


def update_default_variant_properties(
	shopify_product: Product,
	is_stock_item: bool,
	sku: str | None = None,
	price: float | None = None,
):
	"""Shopify creates default variant upon saving the product.

	Some item properties are supposed to be updated on the default variant.
	Input: saved shopify_product, sku and price
	"""
	default_variant: Variant = shopify_product.variants[0]

	# this will create Inventory item and qty will be updated by scheduled job.
	if is_stock_item:
		default_variant.inventory_management = "shopify"

	if price is not None:
		default_variant.price = price
	if sku is not None:
		default_variant.sku = sku


def write_upload_log(status: bool, product: Product, item, action="Created", shopify_account=None) -> None:
	if not status:
		msg = _("Failed to upload item to Shopify") + "<br>"
		msg += _("Shopify reported errors:") + " " + ", ".join(product.errors.full_messages())
		msgprint(msg, title="Note", indicator="orange")

		create_shopify_log(
			status="Error",
			request_data=product.to_dict(),
			message=msg,
			method="upload_erpnext_item",
			shopify_account=shopify_account,
		)
	else:
		create_shopify_log(
			status="Success",
			request_data=product.to_dict(),
			message=f"{action} Item: {item.name}, shopify product: {product.id}",
			method="upload_erpnext_item",
			shopify_account=shopify_account,
		)
