"""Every customer endpoint must filter by the machine picked on the dashboard."""

import inspect
import unittest

from server import customer_routes


class CustomerScopeTests(unittest.TestCase):
    def test_scoped_endpoints_pass_their_machine_to_the_filter(self):
        scoped = [r.endpoint for r in customer_routes.router.routes if hasattr(r.endpoint, "__wrapped__")]
        self.assertTrue(scoped)
        for endpoint in scoped:
            with self.subTest(endpoint=endpoint.__name__):
                self.assertIn("customer_device_id", inspect.signature(endpoint).parameters)
