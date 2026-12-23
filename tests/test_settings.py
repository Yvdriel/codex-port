"""Model and effort settings."""
import unittest

from portkit.worker import choose, job

CATALOG = [dict(model=name, defaultReasoningEffort="low", supportedReasoningEfforts=[
    dict(reasoningEffort=e) for e in ("low", "medium", "high", "xhigh")])
    for name in ("gpt-6-luna", "gpt-6.2-sol", "gpt-6.3-astra")]


class SettingsTests(unittest.TestCase):
    def test_defaults_stay(self):
        self.assertEqual(choose(CATALOG, {}, "build", False, "native"), ("gpt-6.2-sol", "medium"))
        self.assertEqual(choose(CATALOG, {}, "focus", False), ("gpt-6-luna", "low"))
        self.assertEqual(choose(CATALOG, {}, "lead", True, "plan"), ("gpt-6.3-astra", "xhigh"))

    def test_job_wins_over_role_until_escalation(self):
        config = dict(models=dict(native="gpt-6.3-astra", plan="gpt-6-luna"),
                      efforts=dict(native="high", lead="low", build="nonsense"))
        self.assertEqual(choose(CATALOG, config, "build", False, "native"), ("gpt-6.3-astra", "high"))
        self.assertEqual(choose(CATALOG, config, "build", False), ("gpt-6.2-sol", "medium"))
        self.assertEqual(choose(CATALOG, config, "lead", False, "review"), ("gpt-6.3-astra", "low"))
        self.assertEqual(choose(CATALOG, config, "lead", True, "plan"), ("gpt-6.3-astra", "xhigh"))

    def test_job_names_the_kind_of_turn(self):
        native = dict(comparison=dict(kind="native"))
        self.assertEqual([job(native), job(dict(native, assignment="diff")), job(dict(comparison=None)), job({})],
                         ["native", "diff", None, None])


if __name__ == "__main__":
    unittest.main()
