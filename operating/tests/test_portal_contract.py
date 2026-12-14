"""Portal TASK-5405 reviewed body subset. Pure request construction, no transport."""

from __future__ import annotations

import json
import unittest
from decimal import Decimal

from operating.autopilot_write_adapters import (
    AdapterRefused, PORTAL_ROUTES_ENV, PortalAdapter, portal_routes,
)


class PortalContractTest(unittest.TestCase):
    def setUp(self):
        self.default = PortalAdapter(environ={})
        self.contacts = PortalAdapter(environ={PORTAL_ROUTES_ENV: ",".join((
            "customer-contact.create", "customer-contact.update",
            "customer-location.create", "customer-location.update"))})

    @staticmethod
    def edit(operation, target, payload):
        return {"operation": operation, "target": target, "payload": payload,
                "precondition": {"updated_at": "2026-12-12T12:00:00+00:00",
                                 "prior": dict.fromkeys(payload)}}

    def test_version_and_before_values_stay_local_without_an_automatic_inverse(self):
        for operation, target, payload in (
            ("sales-order.update", {"id": "so1"}, {"notes": "Revised", "requiredDate": None}),
            ("purchase-order.update", {"id": "po1"}, {"expectedDate": "2026-12-20"}),
            ("customer-contact.update", {"customer_id": "c1", "contact_id": "ct1"},
             {"phone": "555-0100"}),
            ("customer-location.update", {"customer_id": "c1", "location_id": "l1"},
             {"city": "Example"}),
        ):
            with self.subTest(operation=operation):
                action = self.edit(operation, target, payload)
                prepared = json.loads(json.dumps(action))
                request = self.contacts.request(action)
                self.assertEqual(request["body"], payload)
                self.assertEqual(json.loads(request["body_json"]), payload)
                self.assertEqual(action, prepared)
                self.assertIsNone(self.contacts.undo_request(action, request))
                for key in ("prior", "updated_at"):
                    broken = dict(action["precondition"])
                    del broken[key]
                    with self.assertRaises(AdapterRefused):
                        self.contacts.request({**action, "precondition": broken})

    def test_status_cannot_bypass_before_values(self):
        action = self.edit("sales-order.update", {"id": "so1"},
                           {"status": "CONFIRMED", "notes": "Revised"})
        action["precondition"]["prior"] = {"status": "DRAFT"}
        with self.assertRaises(AdapterRefused):
            self.default.request(action)
        action["precondition"]["prior"]["notes"] = None
        self.assertEqual(self.default.request(action)["body"], action["payload"])

    def test_rejects_closed_header_fields_and_session_only_paths(self):
        for operation, fields in (
            ("sales-order.update", {"warehouseId": "wh1", "releaseRequired": False}),
            ("purchase-order.update", {"warehouseId": "wh1", "trackingNumber": "t1",
                                       "shippingMethod": "truck", "shippedAt": None}),
        ):
            for key, value in fields.items():
                with self.subTest(operation=operation, field=key), self.assertRaises(AdapterRefused):
                    self.default.request(self.edit(operation, {"id": "id1"}, {key: value}))
        for record in ("line-items", "FM-po", "fm-order", "a/b"):
            with self.subTest(record=record), self.assertRaises(AdapterRefused):
                self.default.request(self.edit("purchase-order.update", {"id": record},
                                               {"notes": "Updated"}))

    def test_release_requires_an_explicit_decision_and_non_mirror_ids(self):
        line = {"orderLineRef": "ol1", "productId": "p1", "qtyAuthorized": "1.25", "uom": "kg"}
        body = {"customerLocationId": "l1", "lines": [line]}
        action = {"operation": "ship-release.create", "target": {"order_id": "o1"}}
        for choice in (False, True):
            request = self.default.request({**action, "payload": {**body, "releaseImmediately": choice}})
            decoded = json.loads(request["body_json"], parse_float=Decimal)
            self.assertIs(decoded["releaseImmediately"], choice)
            self.assertEqual(decoded["lines"][0]["qtyAuthorized"], Decimal("1.25"))
        draft = {**body, "releaseImmediately": False}
        for payload in (body, {**body, "releaseImmediately": 1},
                        {**draft, "customerLocationId": "Fm-l1"},
                        {**draft, "lines": [{**line, "orderLineRef": "fm-ol1"}]},
                        {**draft, "lines": [{**line, "productId": "FM-p1"}]},
                        {**draft, "lines": [{**line, "qtyAuthorized": 1.25}]}):
            with self.subTest(payload=payload), self.assertRaises(AdapterRefused):
                self.default.request({**action, "payload": payload})

    def test_contacts_require_opt_in_name_and_email(self):
        self.assertEqual(set(portal_routes({})), {
            "sales-order.update", "purchase-order.update", "ship-release.create",
            "ship-release.update", "activity.note"})
        action = {"operation": "customer-contact.create", "target": {"customer_id": "c1"}}
        valid = {"name": "Sample", "email": "sample@example.invalid", "isPrimary": False}
        with self.assertRaises(AdapterRefused):
            self.default.request({**action, "payload": valid})
        self.assertEqual(self.contacts.request({**action, "payload": valid})["body"], valid)
        for payload in ({"name": "Sample"}, {"name": "Sample", "email": valid["email"]},
                        {**valid, "email": "sample@local"},
                        {**valid, "isActive": False}, {**valid, "isPrimary": True}):
            with self.subTest(payload=payload), self.assertRaises(AdapterRefused):
                self.contacts.request({**action, "payload": payload})

    def test_location_requires_complete_address_and_no_unreviewed_changes(self):
        action = {"operation": "customer-location.create", "target": {"customer_id": "c1"}}
        address = {"locationType": "SHIPPING", "addressLine1": "1 Example", "city": "Sample",
                   "stateProvince": "ON", "postalCode": "A1A 1A1", "country": "CA"}
        self.assertEqual(self.contacts.request({**action, "payload": address})["body"], address)
        for field in address:
            with self.subTest(field=field), self.assertRaises(AdapterRefused):
                self.contacts.request({**action, "payload": {k: v for k, v in address.items()
                                                             if k != field}})
        with self.assertRaises(AdapterRefused):
            self.contacts.request({**action, "payload": {**address, "label": "Desk"}})
        for payload in ({"country": "X"}, {"isDefault": True}, {"locationType": "BOTH"},
                        {"label": "Desk"}, {"locationType": "SHIPPING", "label": "Desk"}):
            with self.subTest(payload=payload), self.assertRaises(AdapterRefused):
                self.contacts.request(self.edit("customer-location.update",
                                                {"customer_id": "c1", "location_id": "l1"},
                                                payload))
