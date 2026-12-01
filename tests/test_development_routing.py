import json

from scripts import dev_spec_flow as flow
from tests.test_dev_spec_flow import FlowTestCase


class DevelopmentRoutingTests(FlowTestCase):
    def route(self, *extra):
        args = flow.build_parser().parse_args(
            ["route", "--intent", "repair", "--complexity", "small", "--risk-level", "low", *extra]
        )
        return flow.run_route(self.root, args)[0]

    def test_development_and_documentation_policies_are_independent(self):
        for docs in ("strict", "scoped"):
            self.write(".docs-architect.json", json.dumps({"change_policy": docs}))
            for routing, expected in (("managed", "managed"), ("risk-based", "direct")):
                with self.subTest(docs=docs, routing=routing):
                    self.write(".dev-spec-flow.json", json.dumps({"routing": routing}))
                    result = self.route()
                    self.assertEqual((result["route"], result["policy"]), (expected, docs))
                    self.assertEqual(self.route("--risk-driver", "security-privacy")["route"], "managed")
                    self.assertEqual(self.route("--intent", "contract")["route"], "managed")
                    self.assertEqual(result["writes"], [])

    def test_handoff_and_active_change(self):
        change = self.create_change()
        self.assertEqual(self.route("--handoff")["route"], "handoff")
        self.assertEqual(self.route("--complexity", "medium", "--no-handoff")["route"], "direct")
        self.assertEqual(self.route("--change", change.metadata["id"], "--no-handoff")["route"], "managed")
        with self.assertRaisesRegex(flow.FlowError, "Active change not found"):
            self.route("--change", "unknown")

    def test_invalid_policy_cannot_select_a_lighter_route(self):
        for value in ('{"routng":"risk-based"}', '[]', 'false', '{"routing":"fast"}', '{'):
            with self.subTest(value=value), self.assertRaises(flow.FlowError):
                self.write(".dev-spec-flow.json", value)
                self.route()
